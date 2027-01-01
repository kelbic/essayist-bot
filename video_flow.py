"""Диалоговый видео-пайплайн Canvas v2 в `essayist-bot` (`ADMIN_USER_ID` + допущенные тестеры, private chat).

Реализует развилку без лишней траты токенов на лонгрид:
- Вход (`$0.00`): текст / ссылка / forward / фото / альбом (`media_group_id` debounce 1.5с)
  -> `🎬 Видеоролик` | `📝 Разбор-эссе` | `✖ Отмена` (плюс префиксы `/v` и `/e`).
- Шаг 1 (`script_edit`): разговорный RU-сценарий (45–62 слова) + 5–6 битов Canvas;
  правка ответом или дословная замена `Текст: ...`.
- Шаг 2 (`preview_ready`, `~$0.04`): `clone_clean` (`eleven_multilingual_v2`, `pitch=1.0`,
  пад `-18.5 dB`) + `world.js` (Opus) + авто-префлайт (1 self-repair) -> превью MP3 +
  контакт-лист 12 кадров. Быстрый фикс ударения в 1 слово (`винЯт` / `Аркхем -> А́ркхем`)
  обновляет YAML (кроме омографов — они остаются в `job_overrides`) и пересобирает
  ТОЛЬКО звук с `time-warp` (без повторного ожидания Opus!).
- Шаг 3 (`rendering -> done`, `$0.00`): изолированный рендер MP4 `1080×1920 @ 30fps`.

Изоляция:
- Все вызовы воркера идут через `systemd-run --collect` (БЕЗ `--wait`, один путь опроса
  `result.json` и для живого запуска, и для восстановления после рестарта бота!).
- Сетевые шаги (`script`, `preview-gen`, `repair-scene`, `revoice`): отдельный юнит
  с `EnvironmentFile=/etc/essayist-video.env`, `MemoryMax=768M`, `OOMScoreAdjust=200`.
- Chromium-шаги (`preflight-sheet`, `render`): отдельный юнит с **`PrivateNetwork=yes`**,
  без секретов, `MemoryMax=1024M`, `MemorySwapMax=256M`, `OOMScoreAdjust=200`.
- В SQLite `essayist.db` пишет ТОЛЬКО бот; воркер отдаёт атомарный `result.json`.
"""

from __future__ import annotations

import asyncio
import hashlib
import html
import json
import logging
import os
import random
import re
import shutil
import sys
import time
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Awaitable, Callable

from aiogram import Bot, F, Router
from aiogram.exceptions import TelegramBadRequest
from aiogram.filters import Command
from aiogram.types import (
    CallbackQuery,
    FSInputFile,
    InlineKeyboardButton,
    InlineKeyboardMarkup,
    Message,
)

import store
import youtube_upload

log = logging.getLogger("essayist-video-flow")

TWIDGEST_ROOT = Path(os.environ.get("TWIDGEST_ROOT", "/root/twidgest-bot"))
WORKER_PYTHON = Path(os.environ.get("VIDEO_WORKER_PYTHON", "/root/twidgest-bot/venv/bin/python"))
WORKER_SCRIPT = Path(os.environ.get("VIDEO_WORKER_SCRIPT", str(TWIDGEST_ROOT / "scripts" / "essayist_video_worker.py")))
# Мягкий запасной подклад, когда в `twidgest-bot/data/music/` нет треков (дБ относительно голоса)
PAD_REL_DB = -20.0
VIDEO_ENV_FILE = Path(os.environ.get("VIDEO_ENV_FILE", "/etc/essayist-video.env"))
VIDEO_JOBS_DIR = Path(os.environ.get("ESSBOT_VIDEO_JOBS_DIR", "/root/essayist-bot/video_jobs"))

ACTIVE_EDIT_WINDOW_MIN = 30
MEDIA_GROUP_DEBOUNCE_S = 1.5
MAX_ASSETS_PER_JOB = 4
SHORT_SOURCE_ENRICH_MAX_WORDS = 50
DEFAULT_TTS_MODEL = "eleven_multilingual_v2"
FALLBACK_TTS_MODEL = "eleven_v4"
DEFAULT_VIDEO_TESTER_USERNAMES: tuple[str, ...] = ("pavelmosk", "gi14n")
# Шаблоны, у которых кадры рисует Nano Banana: значок, полное название, глагол и название кадров (2–4 / 5+)
_NB_THEME_TEXT: dict[str, tuple[str, str, str, str, str]] = {
    "cinema": ("🎬", "Кино · 35mm", "снимаю", "кино-кадра", "кино-кадров"),
    "cartoon": ("🎨", "Мульт · бумага", "рисую", "кадра", "кадров"),
    "true_crime": ("🕵️", "True Crime · архивный нуар", "снимаю", "нуар-кадра", "нуар-кадров"),
    "cartoon_35mm": ("🎞", "Мульт 35мм · рисунок с киношным светом", "рисую", "кадра", "кадров"),
    "apocalypse": ("🌋", "Апокалипсис · антиутопия 35mm", "снимаю", "мрачного кадра", "мрачных кадров"),
}
_ACTIVE_NB_THEMES: tuple[str, ...] = tuple(_NB_THEME_TEXT)
_THEME_NAMES: dict[str, str] = {
    "three3d": "🧊 3D Док",
    "paper": "📄 Бумага",
    "cinema": "🎬 Кино",
    "true_crime": "🕵️ True Crime",
    "story": "🎭 Сюжет",
    "cartoon": "🎨 Мульт",
    "cartoon_35mm": "🎞 Мульт 35мм",
    "apocalypse": "🌋 Апокалипсис",
    "dark": "🌌 Тёмный",
}
_NB_THEME_LIST = ", ".join(_THEME_NAMES[t] for t in _ACTIVE_NB_THEMES)
DEFAULT_TESTER_DAILY_VIDEO_CAP = 10
DEFAULT_TESTER_DAILY_NANOBANANA_CAP = 40
DEFAULT_TESTER_DAILY_I2V_RENDERS_CAP = 20
DEFAULT_TESTER_DAILY_I2V_SEC_CAP = 100
MAX_TESTER_VOICE_REROLLS_PER_JOB = 3


def _active_scene_model(theme: str = "dark") -> str:
    """Возвращает фактическую модель сборки сцен (`VIDEO_SCENE_LLM_MODEL` для 2.5D, `VIDEO_FREEFORM_LLM_MODEL` для story)."""
    t = str(theme or "dark").strip().lower()
    if t == "story":
        return (os.environ.get("VIDEO_FREEFORM_LLM_MODEL") or "opus").strip() or "opus"
    return (os.environ.get("VIDEO_SCENE_LLM_MODEL") or "sonnet").strip() or "sonnet"


def _active_captions_mode() -> str:
    m = (os.environ.get("VIDEO_CAPTIONS_MODE", "karaoke") or "karaoke").strip().lower()
    return m if m in ("karaoke", "beat") else "karaoke"


def _active_clean_hud() -> bool:
    return (os.environ.get("VIDEO_CLEAN_HUD", "1") or "1").strip().lower() not in ("0", "false", "no", "off")


def _resolve_scene_timeouts(*, is_story: bool = False) -> tuple[int, int]:
    """Читает согласованные `(timeout_s, retry_timeout_s)` из env `VIDEO_SCENE_TIMEOUT_S` / `VIDEO_SCENE_RETRY_TIMEOUT_S`."""
    raw_t = os.environ.get("VIDEO_SCENE_TIMEOUT_S", "").strip()
    raw_r = os.environ.get("VIDEO_SCENE_RETRY_TIMEOUT_S", "").strip()
    tout = int(raw_t) if raw_t.isdigit() else (300 if is_story else 240)
    rtout = int(raw_r) if raw_r.isdigit() else (210 if is_story else 180)
    return max(60, tout), max(60, rtout)


def _compute_scene_unit_runtime_max(
    step: str,
    *,
    is_story: bool = False,
    timeout_s: int | None = None,
    retry_timeout_s: int | None = None,
) -> int:
    """WP0: выводит `RuntimeMaxSec` юнита из бюджета TTS + таймаута + retry + запаса (`>= timeout + retry + 120`)."""
    def_t, def_r = _resolve_scene_timeouts(is_story=is_story)
    eff_t = max(60, int(timeout_s if timeout_s is not None else def_t))
    eff_r = max(60, int(retry_timeout_s if retry_timeout_s is not None else def_r))
    tts_budget = 90 if step == "preview-gen" else 0
    return max(500, tts_budget + eff_t + eff_r + 120)


def _parse_video_allowed_env(raw: str = "") -> tuple[set[int], set[str]]:
    """Разбирает `VIDEO_ALLOWED_USERS` (через запятую/пробел: `@username` или числовые `user_id`)."""
    ids: set[int] = set()
    names: set[str] = set()
    for tok in re.split(r"[,;\s]+", (raw or "").strip()):
        tok = tok.strip()
        if not tok:
            continue
        if tok.lstrip("-").isdigit():
            ids.add(int(tok))
        else:
            u = tok.lstrip("@").strip().lower()
            if u:
                names.add(u)
    return ids, names

_URL_STRIP_RE = re.compile(r"https?://\S+", re.I)
_BRACKET_HDR_RE = re.compile(r"\[[^\]]{2,80}\]")
_WORD_TOK_RE = re.compile(r"[A-Za-zА-Яа-яЁё0-9]{2,}|\d+")


def _count_content_words(text: str) -> int:
    """Считает содержательные слова исходника (без URL и служебных `[ЗАГОЛОВКОВ]`)."""
    cleaned = _URL_STRIP_RE.sub(" ", text or "")
    cleaned = _BRACKET_HDR_RE.sub(" ", cleaned)
    return len(_WORD_TOK_RE.findall(cleaned))


# Явные новостные / фактологические якоря для умного гейта авто-OSINT (без URL, `$0.00`).
# Исключаем бытовые зарисовки, шутки, мемы и абстрактные рассуждения («100 лет назад», «про ИИ»).
_OSINT_TICKER_RE = re.compile(r"(?<![A-Za-z0-9])\$[A-Z]{2,8}\b")
_OSINT_HANDLE_RE = re.compile(r"(?<!\S)@[A-Za-z0-9_]{3,32}\b")
_OSINT_MONEY_RE = re.compile(
    r"(?:\$\s*\d|\d[\d\s.,]*\s*(?:млрд|млн|трлн|тыс\.?\s*(?:долл\w*|руб\w*|евро|btc|eth|монет\w*)|"
    r"доллар\w*|евро|billion|million|trillion|usd|usdt|usdc|btc|eth|sol|€|₽|£)\b|"
    r"\$\d[\d.,]*[bmkBMK]\b)",
    re.I,
)
_OSINT_VERSION_OR_BILL_RE = re.compile(
    r"\b(?:gpt[-\s]?\d|claude\s+\d|claude\s+(?:opus|sonnet|haiku)|gemini\s+\d|llama\s*\d|"
    r"qwen\s*\d|deepseek[-\s]?[rv]\d|grok[-\s]?\d|sora\s*\d|o[134][-\s]?(?:mini|pro|high)?|"
    r"v\d+\.\d+(?:\.\d+)?|sb[-\s]?\d{2,4}|hr[-\s]?\d{2,4}|ab[-\s]?\d{2,4}|"
    r"eip[-\s]?\d{2,5}|bip[-\s]?\d{2,4}|cve-\d{4}-\d+|raise\s+act|ai\s+act|"
    r"starship|falcon\s*9|voyager[-\s]?[12]|artemis\s*[iv\d]+|jwst|chandra)\b",
    re.I,
)
_OSINT_DATE_RE = re.compile(
    r"(?:\b(?:19[5-9]\d|20[12]\d)\b|"
    r"\b\d{1,2}\s+(?:январ|феврал|март|апрел|ма[яй]|июн|июл|август|сентябр|октябр|ноябр|декабр|"
    r"jan(?:uary)?|feb(?:ruary)?|mar(?:ch)?|apr(?:il)?|may|jun(?:e)?|jul(?:y)?|aug(?:ust)?|"
    r"sep(?:tember)?|oct(?:ober)?|nov(?:ember)?|dec(?:ember)?)\w*|"
    r"\bq[1-4]\s*20\d{2}\b|\b20\d{2}-\d{2}-\d{2}\b)",
    re.I,
)
_OSINT_ENTITY_RE = re.compile(
    r"\b(?:anthropic|openai|deepmind|google|alphabet|meta|apple|microsoft|nvidia|tesla|spacex|"
    r"amazon|aws|oracle|intel|amd|tsmc|asml|xai|mistral|perplexity|cursor|hugging\s*face|"
    r"binance|coinbase|kraken|bybit|okx|polymarket|kalshi|blackrock|fidelity|tether|circle|"
    r"ripple|solana|ethereum|bitcoin|arbitrum|optimism|uniswap|aave|chainlink|hyperliquid|"
    r"segwit|galaxy\s+research|arkham|nasa|esa|cern|darpa|pentagon|fed|sec|cftc|doj|fbi|"
    r"suzuki|toyota|honda|nissan|mazda|subaru|porsche|ferrari|bmw|mercedes|volkswagen|byd|xiaomi|huawei|samsung|sony|boeing|airbus|waymo|starlink|"
    r"антропик\w*|оупен\s*эй\s*ай|дипмайнд\w*|гугл\w*|эппл|майкрософт\w*|нвиди[аия]|"
    r"тесл[аеуы]|спейс\s*икс|амазон\w*|бинанс\w*|коинбейс\w*|полимаркет\w*|блэкрок\w*|"
    r"тезер\w*|солан[аеуы]|эфир(?:иум\w*)?|биткоин\w*|биткойн\w*|сегвит\w*|наса|цб\s+рф|"
    r"фрс|минфин\w*|пентагон\w*|кремл\w*|вояджер\w*|роскосмос\w*|яндекс\w*|сбер\w*|телеграм\w*|"
    r"маск\w*|альтман\w*|амоде[йи]\w*|дуров\w*|бутерин\w*|трамп\w*|пауэлл\w*|цукерберг\w*|хуанг\w*)\b",
    re.I,
)
_OSINT_LATIN_BRAND_PAIR_RE = re.compile(
    r"(?<![A-Za-z0-9])[a-z]{3,}(?:\s+[a-z0-9-]{2,}){1,2}(?![A-Za-z0-9])",
    re.I,
)
_OSINT_EN_STOPWORDS = frozenset({
    "the", "and", "for", "that", "this", "with", "from", "have", "just", "very", "more", "some",
    "what", "when", "why", "how", "about", "into", "over", "after", "only", "also", "like", "make",
    "good", "best", "lol", "omg", "wtf", "bro", "hey", "hello", "yes", "not", "are", "was", "were",
    "open", "source", "deep", "learning", "machine", "prompt", "social", "media", "real", "time",
    "high", "level", "full", "stack", "short", "form", "video", "content", "post", "story", "news",
    "work", "life", "home", "world", "people", "code", "data", "free", "fast", "new", "old",
})
_OSINT_ACRONYM_RE = re.compile(
    r"\b(?:NASA|ESA|CERN|DARPA|MIT|SEC|CFTC|FTC|FDA|FBI|DOJ|IPO|ETF|FOMC|ECB|IMF|WHO|NATO|UN|"
    r"BTC|ETH|SOL|XRP|BNB|DOGE|TON|USDT|USDC|GDP|CPI|PPI|AGI|ASI|GPU|TPU|API|SDK|"
    r"НАСА|МКС|РАН|ФРС|ЕЦБ|МВФ|ВТО|ФАС|ФБР|ЦРУ|ВОЗ|ВВП|ИПЦ)\b"
)
_OSINT_NEWS_VERB_RE = re.compile(
    r"\b(?:just\s+in|breaking|молния|срочно|официально|законопроект\w*|приговорил\w*|"
    r"оштрафовал\w*|запустил\w*|выпустил\w*|анонсировал\w*|представил\w*|поглотил\w*|"
    r"привл[её]к\w*\s+\d|инвестировал\w*|уволил\w*|уш[её]л\s+в\s+отставку|подал\w*\s+(?:в\s+суд|иск)|"
    r"взломал\w*|похитил\w*|вывел\w*\s+\d|пожертвова\w*|опубликовал\w*\s+(?:отч[её]т|исследовани\w*)|"
    r"pledges?|announced?|launched?|acquired?|raised\s+\$|sued|indicted|fined|hacked|"
    r"released?|resigned|filed\s+(?:a\s+)?lawsuit|donat(?:e|ed|ing))\b",
    re.I,
)
_OSINT_FACT_QUERY_RE = re.compile(
    r"\b(?:проверь|найди\s+факт\w*|что\s+известно|правда\s+ли|фактчек\w*|fact[\s-]?check|"
    r"кто\s+такой|сколько\s+стоит|когда\s+вышел|найди\s+источник)\b",
    re.I,
)
_OSINT_TWO_PROPER_RE = re.compile(
    r"(?:(?<=[,;:\s(«\"])|^)[A-ZА-ЯЁ][a-zа-яё]{2,}\s+[A-ZА-ЯЁ][a-zа-яё]{2,}\b"
)
_OSINT_COMMON_FIRST_WORDS = frozenset({
    "сто", "мой", "моя", "моё", "мои", "наш", "наша", "ваш", "это", "эти", "этот", "эта",
    "вот", "как", "что", "кто", "где", "когда", "почему", "если", "хотя", "потом", "теперь",
    "раньше", "сегодня", "вчера", "завтра", "кажется", "вообще", "просто", "реально", "кстати",
    "люди", "человек", "каждый", "всегда", "никогда", "иногда", "обычно", "конечно",
    "the", "this", "that", "these", "those", "when", "what", "why", "how", "just", "every",
    "some", "many", "most", "people", "today", "maybe", "never", "always",
})


def should_auto_enrich_short_source(text: str, *, has_url: bool = False) -> tuple[bool, str]:
    """Умный `$0.00` гейт авто-OSINT для коротких постов (`3..49` слов).

    Возвращает `(нужен_ли_поиск, причина)`.
    - Посты с распакованным URL, оставшиеся короткими, получают `url_context`.
    - Посты БЕЗ URL допускаются в веб-поиск ТОЛЬКО при наличии реального новостного/фактологического
      якоря (тикер `$BTC`, `@handle`, сумма/валюта, версия модели/законопроект/миссия, дата/год,
      имя компании/протокола/персоны, явный новостной глагол или запрос фактов).
    - Самодостаточные шутки, мемы, ирония и бытовые наблюдения (даже с «100 лет» или «ИИ») пропускаются (`$0.00`).
    """
    clean = _BRACKET_HDR_RE.sub(" ", _URL_STRIP_RE.sub(" ", text or "")).strip()
    wc = _count_content_words(clean)
    if wc < 3 or wc >= SHORT_SOURCE_ENRICH_MAX_WORDS:
        return False, "word_count"
    if has_url:
        return True, "url_context"
    if _OSINT_FACT_QUERY_RE.search(clean):
        return True, "fact_query"
    if _OSINT_TICKER_RE.search(clean):
        return True, "ticker"
    if _OSINT_HANDLE_RE.search(clean):
        return True, "handle"
    if _OSINT_MONEY_RE.search(clean):
        return True, "money_or_crypto_amount"
    if _OSINT_VERSION_OR_BILL_RE.search(clean):
        return True, "version_or_bill"
    if _OSINT_ENTITY_RE.search(clean):
        return True, "known_entity"
    if _OSINT_ACRONYM_RE.search(clean):
        return True, "institutional_acronym"
    if _OSINT_DATE_RE.search(clean):
        return True, "explicit_date_or_year"
    if _OSINT_NEWS_VERB_RE.search(clean):
        return True, "news_event_verb"
    for m in _OSINT_TWO_PROPER_RE.finditer(clean):
        first_tok = m.group(0).split()[0].lower()
        if first_tok not in _OSINT_COMMON_FIRST_WORDS:
            return True, "proper_name_pair"
    # WP3b: Бренд/модель латиницей строчными внутри русскоязычного запроса (напр. «suzuki jimni sierra»)
    if re.search(r"[А-Яа-яЁё]", clean):
        for m in _OSINT_LATIN_BRAND_PAIR_RE.finditer(clean):
            toks = [t.lower() for t in m.group(0).split()]
            if len(toks) >= 2 and all(t not in _OSINT_EN_STOPWORDS for t in toks[:2]):
                return True, "latin_brand_or_model"
    return False, "no_news_anchor"

# Глобальный семафор поверх атомарной SQLite-блокировки (`BEGIN IMMEDIATE`).
GLOBAL_WORKER_SEM = asyncio.Semaphore(1)

_ACK_NOISE_RE = re.compile(
    r"^(?:ок|окей|ok|okay|да|ага|угу|ясно|понял|понятно|спс|спасибо|норм|супер|класс|топ|готово|👍|👌|🔥|✅)+[.!?]*$",
    re.I,
)
_PREFIX_CMD_RE = re.compile(r"^/(v|e)(?:@\w+)?(?:\s+(.*))?$", re.S | re.I)
_LITERAL_TEXT_RE = re.compile(
    r"^(?:(?:нет[,.!\s]+)?(?:возьми\s+(?:мой\s+)?текст\s+дословно|дословно)|текст|text)\s*[:\-—Ж;]\s*(.+)$",
    re.S | re.I,
)

# Список фоновых asyncio.Task (чтобы GC не собирал незавершённые задачи)
_BG_TASKS: set[asyncio.Task] = set()


def _track_task(coro: Awaitable[Any]) -> asyncio.Task:
    task = asyncio.create_task(coro)
    _BG_TASKS.add(task)
    task.add_done_callback(_BG_TASKS.discard)
    return task


def _is_live_tts_enabled() -> bool:
    if os.environ.get("PYTEST_CURRENT_TEST"):
        return False
    return os.environ.get("VIDEO_LIVE_TTS", "1").strip().lower() not in ("0", "false", "no", "off")


def _is_live_flux_enabled() -> bool:
    """Flux (`fal-ai/flux/schnell`) отключён по умолчанию; включается только явным opt-in `VIDEO_LIVE_FLUX=1`."""
    if os.environ.get("PYTEST_CURRENT_TEST"):
        return False
    return os.environ.get("VIDEO_LIVE_FLUX", "0").strip().lower() in ("1", "true", "yes", "on")


def _is_live_cartoon_fal_enabled() -> bool:
    """Живые вызовы fal.ai (Google Nano Banana keyframes + Veo 3.1 Lite I2V) в явно выбранном режиме `🎨 Мульт`."""
    if os.environ.get("PYTEST_CURRENT_TEST"):
        return False
    return os.environ.get("VIDEO_LIVE_CARTOON_FAL", "1").strip().lower() not in ("0", "false", "no", "off")


def _norm_theme(theme: Any) -> str:
    t = str(theme or "dark").strip().lower()
    return t if t in _THEME_NAMES else "dark"


def _theme_badge(theme: Any) -> str:
    return _THEME_NAMES[_norm_theme(theme)]


def _ensure_twidgest_on_sys_path() -> None:
    root_s = str(TWIDGEST_ROOT)
    if root_s not in sys.path:
        sys.path.append(root_s)


def _source_gate() -> Any:
    _ensure_twidgest_on_sys_path()
    from core import source_gate  # type: ignore[import-not-found]
    return source_gate


def _apply_script_variant(script: dict[str, Any], variant_index: int) -> dict[str, Any]:
    """Мгновенно (`$0.00`, без вызова Opus) переключает активный вариант хука/ракурса в `script_json`."""
    _ensure_twidgest_on_sys_path()
    from core.canvas_story_engine import apply_script_variant  # type: ignore[import-not-found]
    res = apply_script_variant(script, variant_index)
    if isinstance(script, dict) and isinstance(script.get("__pitch_auto"), dict) and isinstance(res, dict):
        res.setdefault("__pitch_auto", dict(script["__pitch_auto"]))
    return res


def _manual_edits() -> Any:
    _ensure_twidgest_on_sys_path()
    from core import manual_edits  # type: ignore[import-not-found]
    return manual_edits


def _scene_nums(nums: list[int]) -> str:
    return ", ".join(f"#{n}" for n in nums)


def _edit_result_note(changes: dict[str, Any]) -> str:
    """Что на самом деле изменила правка; пустая правка называется пустой (#133)."""
    parts = [f"{label} {_scene_nums(changes[key])}" for key, label in (("text", "текст сцен"), ("frames", "описание кадров")) if changes.get(key)]
    if parts:
        return f"✅ Изменил: <b>{' · '.join(parts)}</b>"
    other = "; ".join(changes.get("other") or [])
    return (
        "⚠️ <b>Изменения не применились (текст и кадры остались прежними)</b>"
        + (f"\nПоменялось только: {html.escape(other)}." if other else "")
        + "\n<i>Точно сработает так: <code>Сцена 6: новый текст</code> или <code>Кадр 2: что в кадре</code>. "
        "Можно прислать блок «План кадров» или «Посценовая озвучка» из карточки со своими правками.</i>"
    )


def _parse_scene_media_commands(raw_text: str) -> list[tuple[int, str]]:
    """Распознаёт `Медиа N` (карточка реального медиа источника) и `ИИ N` (вернуть кадр Nano Banana)."""
    _ensure_twidgest_on_sys_path()
    from core.canvas_story_engine import parse_scene_media_commands  # type: ignore[import-not-found]
    return parse_scene_media_commands(raw_text)


def _apply_scene_media_modes(script: dict[str, Any], commands: list[tuple[int, str]]) -> tuple[dict[str, Any], list[int]]:
    """Переключает режим сцен в `script_json` за `$0.00`, не меняя текст озвучки и описания кадров."""
    _ensure_twidgest_on_sys_path()
    from core.canvas_story_engine import apply_scene_media_modes  # type: ignore[import-not-found]
    res_sc, changed = apply_scene_media_modes(script, commands)
    if isinstance(script, dict) and isinstance(script.get("__pitch_auto"), dict) and isinstance(res_sc, dict):
        res_sc.setdefault("__pitch_auto", dict(script["__pitch_auto"]))
    return res_sc, changed


def _media_scene_numbers(script: dict[str, Any] | None) -> list[int]:
    beats = (script or {}).get("beats") or []
    return [i for i, b in enumerate(beats, 1) if isinstance(b, dict) and b.get("media_mode") == "source"]


def _load_evidence_media(job: store.VideoJob | None) -> dict[str, Any] | None:
    """Лучшее реальное медиа источника задачи (`evidence_media`) или `None`."""
    if job is None or not job.work_dir:
        return None
    try:
        _ensure_twidgest_on_sys_path()
        from core.canvas_story_engine import load_job_evidence_media  # type: ignore[import-not-found]
        return load_job_evidence_media(job.work_dir, user_images=job.media_paths())
    except Exception as exc:
        log.warning("evidence_media недоступно для #%s: %s", getattr(job, "id", "?"), exc)
        return None


def _format_evidence_label(evidence: dict[str, Any]) -> str:
    kind = "видео" if evidence.get("type") == "video" else "фото/скриншот"
    src = str(evidence.get("source_label") or "").strip()
    return f"{kind} {html.escape(src)}".strip()


def _media_entry_button_label(
    active_scenes: list[int] | None = None,
    evidence: dict[str, Any] | None = None,
) -> str:
    nums = [int(x) for x in (active_scenes or []) if int(x) > 0]
    if nums:
        if len(nums) == 1:
            return f"📎 Медиа: сцена #{nums[0]} (заменить / убрать)"
        joined = ", ".join(f"#{n}" for n in nums)
        return f"📎 Медиа: {joined} (заменить / убрать)"
    ev_type = str((evidence or {}).get("type") or "").strip().lower()
    kind_lbl = "видео" if ev_type == "video" else ("скрин/фото" if ev_type == "image" else "медиа")
    return f"📎 Вставить {kind_lbl} в сцену ($0)"


def _kb_media_scene_picker(
    job_id: int,
    *,
    n_scenes: int = 4,
    active_scenes: list[int] | None = None,
    origin: str = "prev",
) -> InlineKeyboardMarkup:
    orig = origin if origin in ("script", "prev", "fail", "done") else "prev"
    n_eff = max(1, min(10, int(n_scenes or 4)))
    active_set = {int(x) for x in (active_scenes or []) if int(x) > 0}
    per_row = 4 if n_eff <= 4 else 3
    rows: list[list[InlineKeyboardButton]] = []
    cur_row: list[InlineKeyboardButton] = []
    for idx in range(1, n_eff + 1):
        lbl = f"✅ Сц. {idx}" if idx in active_set else f"📎 Сц. {idx}"
        cur_row.append(InlineKeyboardButton(text=lbl, callback_data=f"vid:mset:{job_id}:{idx}:{orig}"))
        if len(cur_row) >= per_row:
            rows.append(cur_row)
            cur_row = []
    if cur_row:
        rows.append(cur_row)
    if active_set:
        rows.append(
            [InlineKeyboardButton(text="🗑 Убрать медиа (вернуть ИИ-кадр)", callback_data=f"vid:mclear:{job_id}:{orig}")]
        )
    rows.append([InlineKeyboardButton(text="⬅️ Назад", callback_data=f"vid:mback:{job_id}:{orig}")])
    return InlineKeyboardMarkup(inline_keyboard=rows)


def _ai_frame_ready(job: store.VideoJob, theme: str, scene_num: int) -> bool:
    _ensure_twidgest_on_sys_path()
    from core.cartoon_video_engine import ai_frame_ready  # type: ignore[import-not-found]
    return bool(job.work_dir) and bool(ai_frame_ready(job.work_dir, theme, scene_num))


def _job_cover_path(job: store.VideoJob | None) -> Path | None:
    """`cover.jpg`, который воркер кладёт рядом с готовым MP4."""
    if job is None or not job.work_dir:
        return None
    cover = Path(job.work_dir) / "cover.jpg"
    return cover if cover.is_file() else None


def _write_job_script(job: store.VideoJob, script: dict[str, Any]) -> None:
    wd = Path(job.work_dir) if job.work_dir else None
    if wd is None or not wd.is_dir():
        return
    try:
        tmp = wd / "script.json.tmp"
        tmp.write_text(json.dumps(script, ensure_ascii=False, indent=2), encoding="utf-8")
        os.replace(tmp, wd / "script.json")
    except OSError as exc:
        log.warning("script.json задачи #%s не обновлён: %s", job.id, exc)


def _parse_stress_fix(reply_text: str, voiceover_ru: str) -> tuple[str, str, str] | None:
    """Делегирует парсинг 1-словной правки ударения в `twidgest-bot/core/canvas_story_engine.py`."""
    _ensure_twidgest_on_sys_path()
    from core.canvas_story_engine import parse_stress_fix_reply  # type: ignore[import-not-found]
    return parse_stress_fix_reply(reply_text, voiceover_ru)


def build_systemd_run_cmd(
    *,
    unit_name: str,
    step: str,
    work_dir: Path,
    request_path: Path,
    result_path: Path,
    private_network: bool,
    live_tts: bool = False,
    live_flux: bool = False,
    live_veo: bool = False,
    memory_max: str = "1024M",
    memory_high: str | None = None,
    memory_swap_max: str = "256M",
    cpu_weight: int | None = None,
    oom_score_adjust: int = 200,
    runtime_max_sec: int = 480,
) -> list[str]:
    """Формирует команду `systemd-run --collect` (БЕЗ `--wait` и БЕЗ утечки секретов в `--setenv`)."""
    cmd = [
        "systemd-run",
        "--collect",
        f"--unit={unit_name}",
        "-p", f"WorkingDirectory={TWIDGEST_ROOT}",
        "-p", f"MemoryMax={memory_max}",
        "-p", f"MemorySwapMax={memory_swap_max}",
        "-p", f"OOMScoreAdjust={oom_score_adjust}",
        "-p", f"RuntimeMaxSec={runtime_max_sec}",
        "-p", f"PrivateNetwork={'yes' if private_network else 'no'}",
        "-p", "Environment=HOME=/root",
        "-p", "Environment=PATH=/root/.local/bin:/usr/local/bin:/usr/bin:/bin",
    ]
    if memory_high:
        cmd.extend(["-p", f"MemoryHigh={memory_high}"])
    if cpu_weight is not None:
        cmd.extend(["-p", f"CPUWeight={int(cpu_weight)}"])
    if private_network:
        # Изоляция ФС для Chromium с недоверенным JS: запрещаем запись везде, кроме work_dir,
        # и скрываем файлы с секретами/OAuth (`-` = безопасно, если путь отсутствует).
        cmd.extend([
            "-p", "ProtectSystem=strict",
            "-p", "NoNewPrivileges=yes",
            "-p", "PrivateTmp=yes",
            "-p", "ReadOnlyPaths=/root",
            "-p", f"ReadWritePaths={work_dir}",
            "-p", "InaccessiblePaths=-/etc/essayist-video.env -/root/essayist-bot/.env -/root/twidgest-bot/.env -/root/.claude -/root/.gemini",
        ])
    elif step == "vlm-critique":
        # VLM-критик с `--restricted --tools Read`: БЕЗ EnvironmentFile, скрываем все `.env`
        # на уровне mount namespace + изолированный PrivateTmp (воркер создаст /tmp/essvid_vlm_* внутри).
        cmd.extend([
            "-p", "ProtectSystem=full",
            "-p", "NoNewPrivileges=yes",
            "-p", "PrivateTmp=yes",
            "-p", "InaccessiblePaths=-/etc/essayist-video.env -/root/essayist-bot/.env -/root/twidgest-bot/.env",
        ])
    elif VIDEO_ENV_FILE.is_file():
        cmd.extend(["-p", f"EnvironmentFile={VIDEO_ENV_FILE}"])
    cmd.extend([
        str(WORKER_PYTHON),
        str(WORKER_SCRIPT),
        step,
        "--work-dir", str(work_dir),
        "--request", str(request_path),
        "--result", str(result_path),
    ])
    if live_tts and step in ("preview-gen", "revoice", "dub-en") and not os.environ.get("PYTEST_CURRENT_TEST"):
        cmd.append("--live-tts")
    if live_flux and step in ("preview-gen", "rebuild-scene") and not os.environ.get("PYTEST_CURRENT_TEST"):
        cmd.append("--live-flux")
    if live_veo and step == "render" and not os.environ.get("PYTEST_CURRENT_TEST"):
        cmd.append("--live-veo")
    return cmd


class SystemdWorkerRunner:
    """Асинхронный запуск и опрос transient `systemd-run` юнитов (мокается в тестах)."""

    def __init__(self, *, poll_interval_s: float = 1.2) -> None:
        self.poll_interval_s = poll_interval_s

    async def launch(
        self,
        *,
        unit_name: str,
        step: str,
        work_dir: Path,
        request_payload: dict[str, Any],
        result_path: Path,
        private_network: bool,
        live_tts: bool = False,
        live_flux: bool = False,
        live_veo: bool = False,
        memory_max: str = "1024M",
        memory_high: str | None = None,
        memory_swap_max: str = "256M",
        cpu_weight: int | None = None,
        runtime_max_sec: int = 480,
    ) -> None:
        work_dir.mkdir(parents=True, exist_ok=True)
        req_path = work_dir / f"req_{unit_name}.json"
        tmp_req = req_path.with_suffix(".json.tmp")
        tmp_req.write_text(json.dumps(request_payload, ensure_ascii=False, indent=2), encoding="utf-8")
        os.replace(tmp_req, req_path)
        if result_path.exists():
            result_path.unlink(missing_ok=True)

        # Авто-бюджет памяти/CPU для Three.js WebGL (SwiftShader) на Chromium-шагах (`preflight-sheet`, `render`)
        eff_mem_max = memory_max
        eff_mem_high = memory_high
        eff_swap_max = memory_swap_max
        eff_cpu_weight = cpu_weight
        if private_network and step in ("preflight-sheet", "render"):
            sd_chk = _try_read_json(work_dir / "story_data.json") or {}
            if _norm_theme(sd_chk.get("theme")) == "three3d":
                eff_mem_high = eff_mem_high or "1350M"
                eff_mem_max = "1650M"
                eff_swap_max = "512M"
                eff_cpu_weight = 60 if eff_cpu_weight is None else eff_cpu_weight

        cmd = build_systemd_run_cmd(
            unit_name=unit_name,
            step=step,
            work_dir=work_dir,
            request_path=req_path,
            result_path=result_path,
            private_network=private_network,
            live_tts=live_tts,
            live_flux=live_flux,
            live_veo=live_veo,
            memory_max=eff_mem_max,
            memory_high=eff_mem_high,
            memory_swap_max=eff_swap_max,
            cpu_weight=eff_cpu_weight,
            runtime_max_sec=runtime_max_sec,
        )
        proc = await asyncio.create_subprocess_exec(
            *cmd,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
        )
        _, stderr = await proc.communicate()
        if proc.returncode != 0:
            err = (stderr or b"").decode("utf-8", errors="replace")[:350]
            raise RuntimeError(f"systemd-run failed for {unit_name} (rc={proc.returncode}): {err}")

    async def is_active(self, unit_name: str) -> bool:
        if not unit_name:
            return False
        proc = await asyncio.create_subprocess_exec(
            "systemctl", "is-active", unit_name,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.DEVNULL,
        )
        out, _ = await proc.communicate()
        state = (out or b"").decode("utf-8", errors="replace").strip().lower()
        return state in ("active", "activating", "reloading")

    async def stop(self, unit_name: str) -> None:
        if not unit_name:
            return
        try:
            proc = await asyncio.create_subprocess_exec(
                "systemctl", "stop", unit_name,
                stdout=asyncio.subprocess.DEVNULL,
                stderr=asyncio.subprocess.DEVNULL,
            )
            await asyncio.wait_for(proc.wait(), timeout=10.0)
        except Exception:
            pass

    async def wait_result(
        self,
        unit_name: str,
        result_path: Path,
        *,
        max_wait_s: float = 640.0,
    ) -> dict[str, Any]:
        deadline = time.monotonic() + max_wait_s
        while time.monotonic() < deadline:
            parsed = _try_read_json(result_path)
            if parsed is not None:
                return parsed
            active = await self.is_active(unit_name)
            if not active:
                await asyncio.sleep(0.35)
                parsed = _try_read_json(result_path)
                if parsed is not None:
                    return parsed
                return {
                    "ok": False,
                    "error": f"Воркер {unit_name} завершился без result.json (проверь OOM/journalctl).",
                }
            await asyncio.sleep(self.poll_interval_s)
        await self.stop(unit_name)
        return {"ok": False, "error": f"Таймаут ожидания воркера {unit_name} ({int(max_wait_s)}с)."}


def _try_read_json(path: Path) -> dict[str, Any] | None:
    if not path or not path.is_file():
        return None
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
        return data if isinstance(data, dict) else None
    except Exception:
        return None


def _kb_choose_format(job_id: int) -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(
        inline_keyboard=[
            [
                InlineKeyboardButton(text="🎬 Видеоролик", callback_data=f"vid:go:{job_id}"),
                InlineKeyboardButton(text="📝 Разбор-эссе", callback_data=f"vid:essay:{job_id}"),
            ],
            [InlineKeyboardButton(text="✖ Отмена", callback_data=f"vid:cancel:{job_id}")],
        ]
    )


_THEME_PALETTES: dict[str, dict[str, str]] = {
    "paper": {
        "bg0": "#f4efe4",
        "bg1": "#ebe4d5",
        "accent": "#c84b24",
        "accent2": "#2463a6",
        "warn": "#c46b1a",
        "danger": "#b83333",
        "ink": "#1e2026",
    },
    "cinema": {
        "bg0": "#0a0c10",
        "bg1": "#141820",
        "accent": "#f5ecd8",
        "accent2": "#e8b059",
        "warn": "#f4c87a",
        "danger": "#ff6b5a",
        "ink": "#f7f3e8",
    },
    "true_crime": {
        "bg0": "#0b0d12",
        "bg1": "#16171c",
        "accent": "#c96658",
        "accent2": "#d49b5e",
        "warn": "#d8a46f",
        "danger": "#c84b4b",
        "ink": "#ece7df",
    },
    "story": {
        "bg0": "#f8f2e4",
        "bg1": "#dbeeff",
        "accent": "#e07a3d",
        "accent2": "#2f7cb8",
        "warn": "#c84b24",
        "danger": "#c83e3e",
        "ink": "#1e2026",
    },
    "dark": {
        "bg0": "#07101c",
        "bg1": "#111f33",
        "accent": "#3ee6b0",
        "accent2": "#6ce5ff",
        "warn": "#ffd98a",
        "danger": "#ff6b5a",
        "ink": "#eef7ff",
    },
}
_THEME_PALETTES["cartoon_35mm"] = _THEME_PALETTES["cinema"]
_THEME_PALETTES["apocalypse"] = _THEME_PALETTES["true_crime"]


def _apply_theme_to_script(script: dict[str, Any] | None, new_theme: str) -> dict[str, Any]:
    """Обновляет `theme` и каноническую палитру сценария (включая `variants[]`) без переписывания озвучки."""
    t_norm = _norm_theme(new_theme)
    updated = json.loads(json.dumps(script or {}, ensure_ascii=False))
    updated["theme"] = t_norm
    pal = dict(_THEME_PALETTES.get(t_norm) or _THEME_PALETTES["dark"])
    updated["palette"] = pal
    if isinstance(updated.get("variants"), list):
        for v in updated["variants"]:
            if isinstance(v, dict):
                v["theme"] = t_norm
    return updated


def _norm_en_slot_tag(raw_theme: str) -> str:
    raw = str(raw_theme or "").strip().lower()
    for base_t in _ACTIVE_NB_THEMES:
        if raw in (f"{base_t}_noveo", f"{base_t}_anim14"):
            return raw
    return _norm_theme(raw)


def _swap_cached_en_mp4_for_theme(wd: Path, old_theme: str, new_theme: str) -> None:
    """Архивирует/восстанавливает `final_en.mp4` при смене шаблона, чтобы `🇬🇧 EN-дубль` рендерил актуальный шаблон."""
    old_t = _norm_en_slot_tag(old_theme)
    new_t = _norm_en_slot_tag(new_theme)
    if old_t == new_t or not wd.is_dir():
        return
    cur_en = wd / "final_en.mp4"
    old_slot = wd / f"final_en_{old_t}.mp4"
    new_slot = wd / f"final_en_{new_t}.mp4"
    try:
        if cur_en.is_file():
            os.replace(cur_en, old_slot)
        if new_slot.is_file():
            shutil.copy2(new_slot, cur_en)
    except OSError:
        pass


def _kb_choose_lang(job_id: int) -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(
        inline_keyboard=[
            [
                InlineKeyboardButton(text="🇷🇺 Русский", callback_data=f"vid:lang:{job_id}:ru"),
                InlineKeyboardButton(text="🇬🇧 English", callback_data=f"vid:lang:{job_id}:en"),
            ],
            [
                InlineKeyboardButton(text="⬅️ Назад", callback_data=f"vid:back_fmt:{job_id}"),
                InlineKeyboardButton(text="✖ Отмена", callback_data=f"vid:cancel:{job_id}"),
            ],
        ]
    )


_FORMAT_SCENES_4_ALIASES = frozenset({"4", "4s", "20", "20s", "22", "22s", "short", "blitz", "fast"})
_FORMAT_SCENES_5_ALIASES = frozenset({"5", "5s", "27", "27s", "mid", "medium"})
_FORMAT_SCENES_6_ALIASES = frozenset({"6", "6s", "33", "33s", "40", "40s", "long", "story", "story6"})


def _parse_format_scenes_token(raw: Any) -> int | None:
    """Резолвит токен формата длины из `callback_data`/настроек (`4`/`5`/`6`, а также старые алиасы `22s`/`40s`/`short`/`long`)."""
    tok = str(raw or "").strip().lower().rstrip("сc")
    if tok in _FORMAT_SCENES_4_ALIASES:
        return 4
    if tok in _FORMAT_SCENES_5_ALIASES:
        return 5
    if tok in _FORMAT_SCENES_6_ALIASES:
        return 6
    return None


def _kb_choose_length(job_id: int, *, preferred_scenes: int = 0) -> InlineKeyboardMarkup:
    m4 = "⭐ " if int(preferred_scenes or 0) == 4 else ""
    m5 = "⭐ " if int(preferred_scenes or 0) == 5 else ""
    m6 = "⭐ " if int(preferred_scenes or 0) == 6 else ""
    return InlineKeyboardMarkup(
        inline_keyboard=[
            [
                InlineKeyboardButton(text=f"{m4}⚡ ~20с (4 сцены)", callback_data=f"vid:len:{job_id}:4"),
                InlineKeyboardButton(text=f"{m5}📐 ~27с (5 сцен)", callback_data=f"vid:len:{job_id}:5"),
            ],
            [
                InlineKeyboardButton(text=f"{m6}📖 ~33с (6 сцен)", callback_data=f"vid:len:{job_id}:6"),
            ],
            [
                InlineKeyboardButton(text="⬅️ Назад", callback_data=f"vid:back_lang:{job_id}"),
                InlineKeyboardButton(text="✖ Отмена", callback_data=f"vid:cancel:{job_id}"),
            ],
        ]
    )


def _format_choose_lang_card(job_id: int, source_text: str) -> str:
    return (
        f"🎬 <b>Видео #{job_id} — выбери язык сценария</b> ($0.00)\n"
        f"<i>{html.escape(_safe_excerpt(source_text or '[фото]', 200))}</i>\n\n"
        f"Сначала выберем язык и длину ролика (<b>⚡ ~20с</b> или <b>📖 ~33с</b>), "
        f"а затем напишем сценарий. Визуальный шаблон "
        f"(<b>{_NB_THEME_LIST}</b>) "
        f"можно переключать прямо на карточке сценария."
    )


def _format_choose_length_card(
    job_id: int,
    *,
    lang: str,
    source_text: str,
    preferred_scenes: int = 0,
) -> str:
    lang_badge = "🇬🇧 EN" if str(lang or "ru").strip().lower() == "en" else "🇷🇺 RU"
    pref_note = (
        "\n\n<i>⭐ Отмечен твой последний выбранный формат.</i>"
        if int(preferred_scenes or 0) in (4, 5, 6)
        else ""
    )
    return (
        f"🎬 <b>Видео #{job_id} · {lang_badge} — выбери длину ролика</b> ($0.00)\n"
        f"<i>{html.escape(_safe_excerpt(source_text or '[фото]', 200))}</i>\n\n"
        f"• <b>⚡ ~20с (4 сцены)</b> — быстрый хук + плотный факт и развязка\n"
        f"• <b>📐 ~27с (5 сцен)</b> — завязка, поворот и финал без лишней воды\n"
        f"• <b>📖 ~33с (6 сцен)</b> — 6-актная мини-история с поворотом в середине"
        f"{pref_note}"
    )


_CACHED_IMAGE_BACKEND: Any = None


def _get_image_backend() -> Any:
    global _CACHED_IMAGE_BACKEND
    if _CACHED_IMAGE_BACKEND is not None:
        return _CACHED_IMAGE_BACKEND
    import importlib.util

    _ensure_twidgest_on_sys_path()
    mod_name = "twidgest_core_image_backend"
    existing = sys.modules.get(mod_name)
    if existing is not None:
        _CACHED_IMAGE_BACKEND = existing
        return existing
    ib_path = TWIDGEST_ROOT / "core" / "image_backend.py"
    spec = importlib.util.spec_from_file_location(mod_name, ib_path)
    if spec is None or spec.loader is None:
        raise ImportError(f"Cannot load image_backend from {ib_path}")
    mod = importlib.util.module_from_spec(spec)
    sys.modules[mod_name] = mod
    spec.loader.exec_module(mod)
    _CACHED_IMAGE_BACKEND = mod
    return mod


def _get_video_env() -> dict[str, str]:
    try:
        return dict(_get_image_backend().resolve_video_env(None))
    except Exception:
        return {k: str(v) for k, v in os.environ.items() if v is not None}


def _get_tester_daily_video_cap() -> int:
    raw = str(_get_video_env().get("TESTER_DAILY_VIDEO_CAP", DEFAULT_TESTER_DAILY_VIDEO_CAP)).strip()
    try:
        return int(raw)
    except ValueError:
        return DEFAULT_TESTER_DAILY_VIDEO_CAP


def _get_tester_daily_nanobanana_cap() -> int:
    raw = str(_get_video_env().get("TESTER_DAILY_NANOBANANA_CAP", DEFAULT_TESTER_DAILY_NANOBANANA_CAP)).strip()
    try:
        return int(raw)
    except ValueError:
        return DEFAULT_TESTER_DAILY_NANOBANANA_CAP


def _get_tester_daily_i2v_renders_cap() -> int:
    raw = str(_get_video_env().get("TESTER_DAILY_I2V_RENDERS_CAP", DEFAULT_TESTER_DAILY_I2V_RENDERS_CAP)).strip()
    try:
        return int(raw)
    except ValueError:
        return DEFAULT_TESTER_DAILY_I2V_RENDERS_CAP


def _get_tester_daily_i2v_sec_cap() -> int:
    raw = str(_get_video_env().get("TESTER_DAILY_I2V_SEC_CAP", DEFAULT_TESTER_DAILY_I2V_SEC_CAP)).strip()
    try:
        return int(raw)
    except ValueError:
        return DEFAULT_TESTER_DAILY_I2V_SEC_CAP


def _is_tester_paid_i2v_allowed() -> bool:
    val = _get_video_env().get("TESTER_ALLOW_PAID_I2V")
    raw = str("1" if val is None or not str(val).strip() else val).strip().lower()
    return raw in ("1", "true", "yes", "on")


def _default_i2v_rate_usd_per_sec() -> float:
    try:
        return float(_get_image_backend().get_i2v_rate_usd_per_sec())
    except Exception:
        return 0.08


def _default_anim14_est_cost_usd() -> float:
    return round(8.0 * _default_i2v_rate_usd_per_sec(), 2)


def _default_rhythm_est_cost_usd(n_shots: int = 4) -> float:
    n = max(1, int(n_shots or 4))
    k = n if n <= 2 else len({1, 2} | set(range(4, n + 1, 2)) | {n})
    return round(float(k * 4) * _default_i2v_rate_usd_per_sec(), 2)


def _default_full_i2v_est_cost_usd(n_shots: int = 4) -> float:
    n = max(1, int(n_shots or 4))
    return round(float(n * 4) * _default_i2v_rate_usd_per_sec(), 2)


def _compute_preset_indices_local(n_shots: int, preset: str) -> list[int]:
    try:
        _ensure_twidgest_on_sys_path()
        from core.cartoon_video_engine import compute_motion_preset_indices  # type: ignore[import-not-found]

        return list(compute_motion_preset_indices(n_shots, preset))
    except Exception:
        n = max(0, int(n_shots or 0))
        if n <= 0 or preset in ("static", "noveo"):
            return []
        if preset in ("full", "all", "veo"):
            return list(range(1, n + 1))
        if preset == "anim14":
            return sorted({1, n})
        return list(range(1, n + 1)) if n <= 2 else sorted({1, 2} | set(range(4, n + 1, 2)) | {n})


def _load_job_motion_plan_summary(
    job: store.VideoJob | None,
    *,
    already_animated: set[int] | list[int] | None = None,
) -> dict[str, Any]:
    """Читает реальные бакеты `cartoon_plan` текущего джоба и считает инкрементальную оценку `+$...` и секунды с учётом кэша."""
    n_default = 4
    if job is not None:
        sc_b = (job.script_dict() or {}).get("beats")
        if isinstance(sc_b, list) and len(sc_b) >= 3:
            n_default = len(sc_b)
    wd = Path(job.work_dir) if (job is not None and job.work_dir) else None
    sd = (_try_read_json(wd / "story_data.json") or {}) if (wd and (wd / "story_data.json").is_file()) else {}
    cp = sd.get("cartoon_plan") if isinstance(sd.get("cartoon_plan"), dict) else {}
    shots = [s for s in (cp.get("shots") or []) if isinstance(s, dict)]
    n_shots = len(shots) if shots else max(1, n_default)
    full_idxs = _compute_preset_indices_local(n_shots, "full")
    rhythm_idxs = _compute_preset_indices_local(n_shots, "rhythm")
    # Карточки реального медиа не оживляются через I2V и не входят ни в один платный пресет
    card_idxs = {int(x.get("index") or 0) for x in shots if x.get("media_mode") == "source"}
    full_idxs = [x for x in full_idxs if x not in card_idxs]
    rhythm_idxs = [x for x in rhythm_idxs if x not in card_idxs]
    done_set = {int(x) for x in (already_animated or ()) if int(x) > 0}
    if not done_set and cp:
        last_rm = str(cp.get("last_render_mode") or "").strip()
        if last_rm == "veo":
            done_set = set(full_idxs)
        elif last_rm.startswith("anim:"):
            done_set = {int(x) for x in last_rm.split(":", 1)[1].split(",") if x.strip().isdigit()}

    if shots:
        try:
            _ensure_twidgest_on_sys_path()
            from core.cartoon_video_engine import estimate_preset_upgrade_cost  # type: ignore[import-not-found]

            live_flag = _is_live_cartoon_fal_enabled()
            i2v_mod = str(cp.get("i2v_model") or "") or None
            gen_aud = bool(cp.get("generate_audio", False))
            est_full = estimate_preset_upgrade_cost(
                shots, wd, full_idxs, model_id=i2v_mod, generate_audio=gen_aud, already_animated=done_set, live_fal=live_flag
            )
            est_rhy = estimate_preset_upgrade_cost(
                shots, wd, rhythm_idxs, model_id=i2v_mod, generate_audio=gen_aud, already_animated=done_set, live_fal=live_flag
            )
            return {
                "n_shots": n_shots,
                "n_cards": len(card_idxs),
                "full_indices": full_idxs,
                "rhythm_indices": rhythm_idxs,
                "full_cost_usd": float(est_full["total_preset_cost_usd"]),
                "full_uncached_cost_usd": float(est_full["uncached_cost_usd"]),
                "full_uncached_sec": int(est_full["uncached_sec"]),
                "full_missing_indices": list(est_full["missing_indices"]),
                "rhythm_cost_usd": float(est_rhy["total_preset_cost_usd"]),
                "rhythm_uncached_cost_usd": float(est_rhy["uncached_cost_usd"]),
                "rhythm_uncached_sec": int(est_rhy["uncached_sec"]),
                "rhythm_missing_indices": list(est_rhy["missing_indices"]),
                "shots": shots,
                "cartoon_plan": cp,
            }
        except Exception:
            pass

    full_def = float(cp.get("veo_est_cost_usd") or _default_full_i2v_est_cost_usd(n_shots))
    rhy_def = float(cp.get("rhythm_est_cost_usd") or _default_rhythm_est_cost_usd(n_shots))
    miss_full = sorted(set(full_idxs) - done_set)
    miss_rhy = sorted(set(rhythm_idxs) - done_set)
    rate = _default_i2v_rate_usd_per_sec()
    return {
        "n_shots": n_shots,
        "n_cards": len(card_idxs),
        "full_indices": full_idxs,
        "rhythm_indices": rhythm_idxs,
        "full_cost_usd": full_def,
        "full_uncached_cost_usd": round(len(miss_full) * 4.0 * rate, 4) if done_set else full_def,
        "full_uncached_sec": len(miss_full) * 4,
        "full_missing_indices": miss_full,
        "rhythm_cost_usd": rhy_def,
        "rhythm_uncached_cost_usd": round(len(miss_rhy) * 4.0 * rate, 4) if done_set else rhy_def,
        "rhythm_uncached_sec": len(miss_rhy) * 4,
        "rhythm_missing_indices": miss_rhy,
        "shots": shots,
        "cartoon_plan": cp,
    }


def _resolve_job_voice_key(job: store.VideoJob, script: dict[str, Any] | None = None, *, theme: str | None = None) -> str:
    ov = job.job_overrides()
    sc = script if isinstance(script, dict) else (job.script_dict() or {})
    user_pinned = str(ov.get("voice_key") or sc.get("voice_key") or "").strip()
    if user_pinned:
        try:
            eff_t_pin = _norm_theme(theme or getattr(job, "theme", "") or sc.get("theme") or "cartoon")
            return str(_get_image_backend().get_voice_profile(user_pinned, theme=eff_t_pin)["key"])
        except Exception:
            return user_pinned
    eff_t = _norm_theme(theme or getattr(job, "theme", "") or sc.get("theme") or "cartoon")
    try:
        return str(_get_image_backend().resolve_default_voice_key_for_theme(eff_t))
    except Exception:
        return "author_male"


_FEMALE_VOICE_DEFAULT_USERNAMES: frozenset[str] = frozenset({"gi14n"})


def _resolve_job_target_scenes(job: store.VideoJob | None, script: dict[str, Any] | None = None) -> int:
    ov = job.job_overrides() if job is not None else {}
    if script is None:
        # До генерации или при переключении числа сцен (`4 -> 6` / `6 -> 5`) приоритет у явного выбора в `ov`!
        for raw_ov in (ov.get("pinned_scenes"), ov.get("target_scenes")):
            if str(raw_ov or "").isdigit() and int(raw_ov) in (4, 5, 6):
                return int(raw_ov)
    sc = script if isinstance(script, dict) else ((job.script_dict() or {}) if job is not None else {})
    beats = [b for b in (sc.get("beats") or []) if isinstance(b, dict)]
    if len(beats) in (4, 5, 6):
        return len(beats)
    for raw_v in (sc.get("target_scenes"), ov.get("pinned_scenes"), ov.get("target_scenes")):
        if str(raw_v or "").isdigit() and int(raw_v) in (4, 5, 6):
            return int(raw_v)
    return 6 if len(beats) >= 6 else (5 if len(beats) == 5 else 4)


def _revalidate_script_for_theme(script: dict[str, Any], theme: str) -> dict[str, Any]:
    """Мгновенно (`$0.00`) пересчитывает `pre_preview_warnings` и NSFW-санитизацию при смене шаблона на Шаге 1."""
    try:
        _ensure_twidgest_on_sys_path()
        from core.canvas_story_engine import validate_script_before_preview  # type: ignore[import-not-found]
        val = validate_script_before_preview(script, theme=theme)
        codes = list(val.get("codes") or [])
        script["pre_preview_warnings"] = list(val.get("warnings") or [])
        script["pre_preview_codes"] = codes
        script["pre_preview_warning_codes"] = codes
    except Exception:
        pass
    return script


def _get_card_rev(job: store.VideoJob | None) -> int:
    if job is None:
        return 0
    ov = job.job_overrides()
    raw = str(ov.get("__card_rev") or "0").strip()
    return int(raw) if raw.isdigit() else 0


def _bump_card_rev_overrides(
    job: store.VideoJob | None,
    *,
    script: dict[str, Any] | None = None,
) -> tuple[int, str]:
    ov = dict(job.job_overrides()) if job is not None else {}
    nxt = (int(str(ov.get("__card_rev") or "0")) if str(ov.get("__card_rev") or "0").isdigit() else 0) + 1
    ov["__card_rev"] = str(nxt)
    if job is not None and str(ov.get("__pitch_auto_mode") or "") == "rhythm_yt":
        cur_auto = str(ov.get("__pitch_auto_status") or "")
        if job.state == "script_edit" and cur_auto == "armed":
            _touch_pitch_auto_on_edit(ov, script)
        elif cur_auto in ("running_preview", "running_render"):
            ov["__pitch_auto_status"] = "manual_takeover"
            if isinstance(script, dict) and isinstance(script.get("__pitch_auto"), dict):
                script["__pitch_auto"]["status"] = "manual_takeover"
    return nxt, json.dumps(ov, ensure_ascii=False)


_VARIANT_NUM_EMOJI: tuple[str, ...] = ("1️⃣", "2️⃣", "3️⃣")

_TEMPLATE_BASE_ROWS: tuple[tuple[tuple[str, str], ...], ...] = (
    (
        ("cinema", "🎬 Кино"),
        ("cartoon", "🎨 Мульт"),
    ),
    (
        ("cartoon_35mm", "🎞 Мульт 35мм"),
        ("true_crime", "🕵️ True Crime"),
    ),
    (
        ("apocalypse", "🌋 Апокалипсис"),
    ),
)


def _estimate_template_cost_tails(script: dict[str, Any] | None = None) -> dict[str, tuple[str, str]]:
    """Динамически оценивает `(full_cost_tail, post_tts_rebuild_tail)` по длине озвучки и числу сцен (`4` или `6`)."""
    sc = script if isinstance(script, dict) else {}
    lang_s = str(sc.get("lang") or "ru").strip().lower()
    vo = str(sc.get("voiceover_en") if lang_s == "en" else (sc.get("voiceover_ru") or sc.get("voiceover_en") or "")).strip()
    beats = [b for b in (sc.get("beats") or []) if isinstance(b, dict)]
    def_scenes = 6 if (str(sc.get("target_scenes") or "") == "6" or len(beats) >= 5) else 4
    default_tts_usd = 0.06 if def_scenes == 6 else 0.04
    tts_usd = max(0.03, round((len(vo) / 1000.0) * 0.11, 2)) if vo else default_tts_usd
    n_frames = max(3, min(6, len(beats) or def_scenes))
    n_cards = len(_media_scene_numbers(script))
    kf_usd = max(0, n_frames - n_cards) * 0.0398
    nb_tails = (f" (~${tts_usd + kf_usd:.2f})", f" (~${kf_usd:.2f})")

    tts_lbl = f" (~${tts_usd:.2f})"
    return {
        "paper": (tts_lbl, " ($0)"),
        "dark": (tts_lbl, " ($0)"),
        "three3d": (tts_lbl, " ($0)"),
        "story": (tts_lbl, " ($0)"),
        **{t: nb_tails for t in _ACTIVE_NB_THEMES},
    }


def _build_theme_grid_rows(
    job_id: int,
    *,
    cur_theme: str,
    script: dict[str, Any] | None = None,
    show_rebuild_cost: bool = False,
) -> list[list[InlineKeyboardButton]]:
    t_cur = _norm_theme(cur_theme)
    costs = _estimate_template_cost_tails(script)
    grid_rows: list[list[InlineKeyboardButton]] = []
    for row_spec in _TEMPLATE_BASE_ROWS:
        btn_row: list[InlineKeyboardButton] = []
        for t_id, lbl in row_spec:
            full_cost, rebuild_cost = costs.get(t_id, (" (~$0.04)", " ($0)"))
            mark = "✅ " if t_id == t_cur else ""
            if show_rebuild_cost:
                cost_tail = "" if t_id == t_cur else rebuild_cost
            else:
                cost_tail = full_cost
            btn_row.append(
                InlineKeyboardButton(
                    text=f"{mark}{lbl}{cost_tail}",
                    callback_data=f"vid:theme:{job_id}:{t_id}",
                )
            )
        grid_rows.append(btn_row)
    return grid_rows


def _kb_theme_picker(
    job_id: int,
    *,
    cur_theme: str = "paper",
    origin: str = "prev",
    script: dict[str, Any] | None = None,
) -> InlineKeyboardMarkup:
    orig = origin if origin in ("prev", "done", "fail") else "prev"
    rows = _build_theme_grid_rows(job_id, cur_theme=cur_theme, script=script, show_rebuild_cost=True)
    rows.append([InlineKeyboardButton(text="⬅️ Назад", callback_data=f"vid:tback:{job_id}:{orig}")])
    return InlineKeyboardMarkup(inline_keyboard=rows)


def _refresh_frames_rows(job_id: int, stale: list[int] | None, *, drawn: bool) -> list[list[InlineKeyboardButton]]:
    """Кнопка есть, только пока есть кадры под прежний текст. До отрисовки она бесплатна, после превью рисует их заново."""
    if not stale:
        return []
    price = f"~${len(stale) * 0.04:.2f}" if drawn else "$0.00"
    label = f"🖼 Обновить старые кадры: {', '.join(map(str, stale))} ({price})"
    return [[InlineKeyboardButton(text=label, callback_data=f"vid:fresh:{job_id}")]]


def _kb_script_edit(
    job_id: int,
    script: dict[str, Any] | None = None,
    *,
    voice_key: str | None = None,
    target_scenes: int | None = None,
    evidence_media: dict[str, Any] | None = None,
    job_overrides: dict[str, Any] | None = None,
) -> InlineKeyboardMarkup:
    rows: list[list[InlineKeyboardButton]] = []
    cur_theme = _norm_theme((script or {}).get("theme") or "cartoon")
    if cur_theme not in _ACTIVE_NB_THEMES:
        cur_theme = "cartoon"
    beats_list = [b for b in ((script or {}).get("beats") or []) if isinstance(b, dict)]
    raw_tsc = target_scenes or (len(beats_list) if len(beats_list) in (4, 5, 6) else None) or (script or {}).get("target_scenes") or 4
    cur_scenes = int(raw_tsc) if int(raw_tsc) in (4, 5, 6) else (6 if int(raw_tsc) >= 6 else 4)
    sc_for_cost = dict(script or {})
    sc_for_cost.setdefault("target_scenes", cur_scenes)
    rows.extend(_build_theme_grid_rows(job_id, cur_theme=cur_theme, script=sc_for_cost, show_rebuild_cost=False))
    rows.append(
        [
            InlineKeyboardButton(
                text=("✅ " if cur_scenes == 4 else "") + "⚡ 4 сц.",
                callback_data=f"vid:scenes:{job_id}:4",
            ),
            InlineKeyboardButton(
                text=("✅ " if cur_scenes == 5 else "") + "📐 5 сц.",
                callback_data=f"vid:scenes:{job_id}:5",
            ),
            InlineKeyboardButton(
                text=("✅ " if cur_scenes == 6 else "") + "📖 6 сц.",
                callback_data=f"vid:scenes:{job_id}:6",
            ),
            InlineKeyboardButton(
                text="✨ Авто 4–6",
                callback_data=f"vid:scenes:{job_id}:auto",
            ),
        ]
    )
    try:
        ib = _get_image_backend()
        dual_voices_ok = bool(ib.has_dual_voices_configured())
    except Exception:
        ib = None
        dual_voices_ok = False
    if dual_voices_ok and ib is not None:
        cur_vk = ib.get_voice_profile(voice_key or (script or {}).get("voice_key"), theme=cur_theme)["key"]
        rows.append(
            [
                InlineKeyboardButton(
                    text=("✅ " if cur_vk == "author_male" else "") + "🎙 Автор (М)",
                    callback_data=f"vid:voice:{job_id}:author_male",
                ),
                InlineKeyboardButton(
                    text=("✅ " if cur_vk == "sister_female" else "") + "🎙 Сестра (Ж)",
                    callback_data=f"vid:voice:{job_id}:sister_female",
                ),
            ]
        )
    active_media_nums = _media_scene_numbers(script)
    if cur_theme in _ACTIVE_NB_THEMES and (evidence_media is not None or active_media_nums):
        rows.append(
            [
                InlineKeyboardButton(
                    text=_media_entry_button_label(active_media_nums, evidence_media),
                    callback_data=f"vid:mmenu:{job_id}:script",
                )
            ]
        )
    n_frames_btn = max(3, min(6, len(beats_list) or cur_scenes))
    n_cards_btn = len(active_media_nums)
    n_ai_btn = max(0, n_frames_btn - n_cards_btn)
    vo_s = str(
        (script or {}).get("voiceover_en")
        if str((script or {}).get("lang") or "ru").strip().lower() == "en"
        else ((script or {}).get("voiceover_ru") or (script or {}).get("voiceover_en") or "")
    ).strip()
    tts_est = max(0.03, round((len(vo_s) / 1000.0) * 0.11, 2)) if vo_s else (0.06 if cur_scenes == 6 else 0.04)
    icon, _name, _verb, few_w, many_w = _NB_THEME_TEXT[cur_theme]  # выше тема уже приведена к одной из активных
    if n_cards_btn > 0:
        prev_btn_txt = f"{icon} Озвучка + {n_ai_btn} ИИ + {n_cards_btn} медиа (~${tts_est + n_ai_btn * 0.0398:.2f})"
    else:
        prev_btn_txt = f"{icon} Озвучка + {n_frames_btn} {few_w if n_frames_btn in (3, 4) else many_w} (~${tts_est + n_frames_btn * 0.0398:.2f})"
    # Только слабый источник: на обычной карточке лишняя кнопка, а дословный авторский текст поиск переписал бы целиком
    needs_osint = (
        isinstance(script, dict)
        and script.get("source") != "literal"
        and (script.get("visual_fit") == "low" or bool(script.get("teaser_without_outcome")))
    )
    rows.extend(_refresh_frames_rows(job_id, _detect_stale_frames_safe(script), drawn=False))
    auto_info = _extract_pitch_auto_info(script, job_overrides)
    if auto_info["active"]:
        rows.extend(
            [
                [InlineKeyboardButton(text="🛑 Отмена (остановить автосборку)", callback_data=f"vid:cancel:{job_id}")],
                [InlineKeyboardButton(text=prev_btn_txt, callback_data=f"vid:prev:{job_id}")],
                *([[InlineKeyboardButton(text="🔎 Добрать OSINT (~$0.003)", callback_data=f"vid:osint:{job_id}")]] if needs_osint else []),
                [
                    InlineKeyboardButton(text="🔄 Другой угол", callback_data=f"vid:angle:{job_id}"),
                    InlineKeyboardButton(text="📝 Конвертировать в эссе", callback_data=f"vid:essay:{job_id}"),
                ],
            ]
        )
    else:
        rows.extend(
            [
                [InlineKeyboardButton(text=prev_btn_txt, callback_data=f"vid:prev:{job_id}")],
                *([[InlineKeyboardButton(text="🔎 Добрать OSINT (~$0.003)", callback_data=f"vid:osint:{job_id}")]] if needs_osint else []),
                [
                    InlineKeyboardButton(text="🔄 Другой угол", callback_data=f"vid:angle:{job_id}"),
                    InlineKeyboardButton(text="📝 Конвертировать в эссе", callback_data=f"vid:essay:{job_id}"),
                ],
                [InlineKeyboardButton(text="✖ Отмена", callback_data=f"vid:cancel:{job_id}")],
            ]
        )
    return InlineKeyboardMarkup(inline_keyboard=rows)


def _vlm_gate_state(job: store.VideoJob | None) -> tuple[bool, list[str]]:
    """WP1: Возвращает `(is_blocked, issues)` по `job_overrides_json` (`vlm_fail == '1'` и нет `vlm_override == '1'`)."""
    if job is None:
        return False, []
    ov = job.job_overrides()
    is_fail = str(ov.get("__vlm_fail") or ov.get("vlm_fail") or "").strip().lower() in ("1", "true", "yes")
    is_over = str(ov.get("__vlm_override") or ov.get("vlm_override") or "").strip().lower() in ("1", "true", "yes")
    raw_iss = str(ov.get("__vlm_issues") or ov.get("vlm_issues") or "").strip()
    issues: list[str] = []
    if raw_iss:
        try:
            parsed = json.loads(raw_iss)
            if isinstance(parsed, list):
                issues = [str(x).strip() for x in parsed if str(x).strip()]
        except Exception:
            issues = [raw_iss]
    return bool(is_fail and not is_over), issues


def _kb_preview_ready(
    job_id: int,
    *,
    theme: str = "cartoon",
    veo_est_cost_usd: float = 0.0,
    rhythm_est_cost_usd: float = 0.0,
    anim14_est_cost_usd: float = 0.0,
    anim14_partial: bool = False,
    n_shots: int = 4,
    rhythm_count: int = 0,
    vlm_fail: bool = False,
    rev: int = 0,
    allow_paid_i2v: bool = True,
    voice_key: str = "author_male",
    n_cards: int = 0,
    evidence_media: dict[str, Any] | None = None,
    media_scenes: list[int] | None = None,
    stale_scenes: list[int] | None = None,
) -> InlineKeyboardMarkup:
    cur_theme = _norm_theme(theme)
    rev_suf = f":{int(rev)}" if int(rev) > 0 else ""
    is_nb_theme = cur_theme in _ACTIVE_NB_THEMES
    active_m_prev = [int(x) for x in (media_scenes or []) if int(x) > 0]
    show_m_btn_prev = is_nb_theme and (evidence_media is not None or bool(active_m_prev))
    m_btn_row_prev = _refresh_frames_rows(job_id, stale_scenes, drawn=True)
    if show_m_btn_prev:
        m_btn_row_prev.append(
            [InlineKeyboardButton(text=_media_entry_button_label(active_m_prev, evidence_media), callback_data=f"vid:mmenu:{job_id}:prev")]
        )
    eff_n = max(1, int(n_shots or 4))
    n_live = max(0, eff_n - int(n_cards or 0))  # сцены с ИИ-кадрами; карточки медиа не оживляются и не перерисовываются
    eff_rhy_idxs = _compute_preset_indices_local(eff_n, "rhythm")
    eff_k = int(rhythm_count) if int(rhythm_count or 0) > 0 else len(eff_rhy_idxs)
    try:
        ib_pr = _get_image_backend()
        dual_voices_pr = bool(ib_pr.has_dual_voices_configured())
        cur_vk_pr = str(ib_pr.get_voice_profile(voice_key, theme=cur_theme)["key"]) if dual_voices_pr else "author_male"
    except Exception:
        dual_voices_pr = False
        cur_vk_pr = "author_male"
    other_vk_pr = "sister_female" if cur_vk_pr == "author_male" else "author_male"
    swap_lbl_pr = "🎙 Женский голос (~$0.04)" if other_vk_pr == "sister_female" else "🎙 Мужской голос (~$0.04)"
    eff_full = veo_est_cost_usd if veo_est_cost_usd > 0 else _default_full_i2v_est_cost_usd(eff_n)
    eff_rhythm = (
        rhythm_est_cost_usd
        if rhythm_est_cost_usd > 0
        else (
            round(eff_full * eff_k / max(1, eff_n), 2)
            if veo_est_cost_usd > 0
            else _default_rhythm_est_cost_usd(eff_n)
        )
    )
    if vlm_fail:
        if is_nb_theme:
            fail_rows: list[list[InlineKeyboardButton]] = []
            if allow_paid_i2v:
                fail_rows.append(
                    [
                        InlineKeyboardButton(
                            text=f"🔥 Живое видео: ВСЕ сцены ({n_live}/{eff_n} · +${eff_full:.2f})",
                            callback_data=f"vid:force_render_full:{job_id}{rev_suf}",
                        )
                    ]
                )
                if eff_k < eff_n:
                    fail_rows.append(
                        [
                            InlineKeyboardButton(
                                text=f"✨ Живой ритм: {eff_k}/{eff_n} сцен (+${eff_rhythm:.2f})",
                                callback_data=f"vid:force_render_rhythm:{job_id}{rev_suf}",
                            )
                        ]
                    )
            fail_rows.extend(
                [
                    [InlineKeyboardButton(text="⚠️ Черновик: статика ($0.00) несмотря на FAIL", callback_data=f"vid:force_render_noveo:{job_id}{rev_suf}")],
                    *m_btn_row_prev,
                    [InlineKeyboardButton(text=f"🔄 Кадры (${n_live * 0.04:.2f})", callback_data=f"vid:rscene:{job_id}{rev_suf}")],
                    [
                        InlineKeyboardButton(text="🎨 Стиль ($0)", callback_data=f"vid:tmenu:{job_id}:prev"),
                        InlineKeyboardButton(text="📝 Текст", callback_data=f"vid:edit:{job_id}"),
                    ],
                    [InlineKeyboardButton(text="✖ Отмена", callback_data=f"vid:cancel:{job_id}")],
                ]
            )
            return InlineKeyboardMarkup(inline_keyboard=fail_rows)
        return InlineKeyboardMarkup(
            inline_keyboard=[
                [InlineKeyboardButton(text="🔄 Пересобрать сцену ($0 TTS)", callback_data=f"vid:rscene:{job_id}{rev_suf}")],
                [InlineKeyboardButton(text="⚠️ Собрать несмотря на FAIL", callback_data=f"vid:force_render:{job_id}{rev_suf}")],
                [
                    InlineKeyboardButton(text="🎨 Стиль ($0)", callback_data=f"vid:tmenu:{job_id}:prev"),
                    InlineKeyboardButton(text="📝 Текст", callback_data=f"vid:edit:{job_id}"),
                ],
                [InlineKeyboardButton(text="✖ Отмена", callback_data=f"vid:cancel:{job_id}")],
            ]
        )
    if is_nb_theme:
        nb_rows: list[list[InlineKeyboardButton]] = []
        if allow_paid_i2v:
            nb_rows.append(
                [
                    InlineKeyboardButton(
                        text=f"🔥 Живое видео: ВСЕ сцены ({n_live}/{eff_n} · +${eff_full:.2f})",
                        callback_data=f"vid:render_full:{job_id}{rev_suf}",
                    )
                ]
            )
            if eff_k < eff_n:
                nb_rows.append(
                    [
                        InlineKeyboardButton(
                            text=f"✨ Живой ритм: {eff_k}/{eff_n} сцен (+${eff_rhythm:.2f})",
                            callback_data=f"vid:render_rhythm:{job_id}{rev_suf}",
                        )
                    ]
                )
        nb_rows.extend(
            [
                [InlineKeyboardButton(text="🖼 Черновик: статика ($0.00)", callback_data=f"vid:render_noveo:{job_id}{rev_suf}")],
                *m_btn_row_prev,
                [
                    InlineKeyboardButton(text="🎨 Стиль ($0)", callback_data=f"vid:tmenu:{job_id}:prev"),
                    InlineKeyboardButton(text=f"🔄 Кадры (${n_live * 0.04:.2f})", callback_data=f"vid:rscene:{job_id}{rev_suf}"),
                ],
                [
                    InlineKeyboardButton(text="🎲 Дубль ($0.03)", callback_data=f"vid:reroll:{job_id}{rev_suf}"),
                    InlineKeyboardButton(text="📝 Текст", callback_data=f"vid:edit:{job_id}"),
                ],
                *(
                    [[InlineKeyboardButton(text=swap_lbl_pr, callback_data=f"vid:swapvoice:{job_id}:{other_vk_pr}{rev_suf}")]]
                    if dual_voices_pr
                    else []
                ),
                [InlineKeyboardButton(text="✖ Отмена", callback_data=f"vid:cancel:{job_id}")],
            ]
        )
        return InlineKeyboardMarkup(inline_keyboard=nb_rows)
    return InlineKeyboardMarkup(
        inline_keyboard=[
            [InlineKeyboardButton(text="🚀 Собрать MP4 ($0.00, ~90с)", callback_data=f"vid:render:{job_id}{rev_suf}")],
            [
                InlineKeyboardButton(text="🎨 Стиль ($0)", callback_data=f"vid:tmenu:{job_id}:prev"),
                InlineKeyboardButton(text="🎲 Дубль ($0.03)", callback_data=f"vid:reroll:{job_id}{rev_suf}"),
            ],
            [
                InlineKeyboardButton(text="📝 Текст", callback_data=f"vid:edit:{job_id}"),
                InlineKeyboardButton(text="✖ Отмена", callback_data=f"vid:cancel:{job_id}"),
            ],
        ]
    )


def _kb_done(
    job_id: int,
    *,
    has_en: bool = False,
    lang: str = "ru",
    can_upgrade_full: bool = False,
    full_upgrade_cost_usd: float = 0.0,
    can_upgrade_rhythm: bool = False,
    rhythm_upgrade_cost_usd: float = 0.0,
    n_shots: int = 4,
    rhythm_count: int = 0,
    can_upgrade_anim14: bool = False,
    anim14_est_cost_usd: float = 0.0,
    can_upgrade_veo: bool = False,
    veo_est_cost_usd: float = 0.0,
    rev: int = 0,
    allow_paid_i2v: bool = True,
    voice_key: str = "author_male",
    n_cards: int = 0,
    has_cover: bool = False,
    allow_youtube_upload: bool = False,
    evidence_media: dict[str, Any] | None = None,
    media_scenes: list[int] | None = None,
) -> InlineKeyboardMarkup:
    rows: list[list[InlineKeyboardButton]] = []
    rev_suf = f":{int(rev)}" if int(rev) > 0 else ""
    eff_n = max(1, int(n_shots or 4))
    eff_k = int(rhythm_count) if int(rhythm_count or 0) > 0 else len(_compute_preset_indices_local(eff_n, "rhythm"))
    if allow_paid_i2v and (can_upgrade_full or can_upgrade_veo):
        fc = full_upgrade_cost_usd if full_upgrade_cost_usd > 0 else (
            veo_est_cost_usd if veo_est_cost_usd > 0 else _default_full_i2v_est_cost_usd(eff_n)
        )
        rows.append(
            [
                InlineKeyboardButton(
                    text=f"🔥 Живое видео: ВСЕ сцены ({max(0, eff_n - int(n_cards or 0))}/{eff_n} · +${fc:.2f})",
                    callback_data=f"vid:render_full:{job_id}{rev_suf}",
                )
            ]
        )
    if allow_paid_i2v and (can_upgrade_rhythm or (can_upgrade_anim14 and not can_upgrade_full)):
        rc = rhythm_upgrade_cost_usd if rhythm_upgrade_cost_usd > 0 else (
            anim14_est_cost_usd if anim14_est_cost_usd > 0 else _default_rhythm_est_cost_usd(eff_n)
        )
        if eff_k < eff_n or not (can_upgrade_full or can_upgrade_veo):
            rows.append(
                [
                    InlineKeyboardButton(
                        text=f"✨ Живой ритм: {eff_k}/{eff_n} сцен (+${rc:.2f})",
                        callback_data=f"vid:render_rhythm:{job_id}{rev_suf}",
                    )
                ]
            )
    try:
        ib_dn = _get_image_backend()
        dual_voices_dn = bool(ib_dn.has_dual_voices_configured())
        cur_vk_dn = str(ib_dn.get_voice_profile(voice_key)["key"]) if dual_voices_dn else "author_male"
    except Exception:
        dual_voices_dn = False
        cur_vk_dn = "author_male"
    if dual_voices_dn:
        other_vk_dn = "sister_female" if cur_vk_dn == "author_male" else "author_male"
        tts_swap_est = 0.06 if eff_n >= 6 else 0.04
        swap_done_lbl = (
            f"🎙 Озвучить женским (~${tts_swap_est:.2f} TTS, $0 кадры)"
            if other_vk_dn == "sister_female"
            else f"🎙 Озвучить мужским (~${tts_swap_est:.2f} TTS, $0 кадры)"
        )
        rows.append(
            [
                InlineKeyboardButton(
                    text=swap_done_lbl,
                    callback_data=f"vid:swapvoice:{job_id}:{other_vk_dn}{rev_suf}",
                )
            ]
        )
    if str(lang or "ru").strip().lower() != "en":
        label = "🇬🇧 Отправить EN-дубль ($0.00 кэш)" if has_en else "🇬🇧 EN-дубль (~$0.04 TTS, $0.00 кадры)"
        rows.append([InlineKeyboardButton(text=label, callback_data=f"vid:duben:{job_id}")])
    if allow_youtube_upload:
        rows.append([InlineKeyboardButton(text="📤 Залить в YouTube Shorts", callback_data=f"vid:ytmenu:{job_id}")])
    if has_cover:
        rows.append([InlineKeyboardButton(text="🖼 Обложка", callback_data=f"vid:cover:{job_id}")])
    active_m_done = [int(x) for x in (media_scenes or []) if int(x) > 0]
    if evidence_media is not None or active_m_done:
        rows.append(
            [
                InlineKeyboardButton(
                    text=_media_entry_button_label(active_m_done, evidence_media),
                    callback_data=f"vid:mmenu:{job_id}:done",
                )
            ]
        )
    rows.append([InlineKeyboardButton(text="🎨 Другой шаблон ($0 TTS)", callback_data=f"vid:tmenu:{job_id}:done")])
    return InlineKeyboardMarkup(inline_keyboard=rows)


_YT_UPLOADING_JOBS: set[int] = set()


async def _find_existing_yt_upload(st_obj: store.Store, job: store.VideoJob) -> dict[str, str] | None:
    """Возвращает `{video_id, url, studio_url}`, если ролик уже загружен в YouTube (защита от дублей)."""
    ov = job.job_overrides()
    vid = str(ov.get("__yt_video_id") or "").strip()
    url = ""
    if not vid:
        try:
            pub = await st_obj.get_video_publication_for_job(job.id, "shorts")
        except Exception:
            pub = None
        if isinstance(pub, dict):
            vid = str(pub.get("youtube_video_id") or "").strip()
            url = str(pub.get("url") or "").strip()
            if not vid and url:
                import youtube_rss as _ytrss

                vid = _ytrss.extract_youtube_video_id(url)
    if not vid:
        return None
    return {
        "video_id": vid,
        "url": url or f"https://www.youtube.com/shorts/{vid}",
        "studio_url": f"https://studio.youtube.com/video/{vid}/edit",
    }


def _kb_youtube_upload_preview(job_id: int) -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(
        inline_keyboard=[
            [InlineKeyboardButton(text="🚀 Залить в YouTube (Private)", callback_data=f"vid:ytgo:{job_id}:private")],
            [InlineKeyboardButton(text="🌍 Попробовать сразу Public", callback_data=f"vid:ytgo:{job_id}:public")],
            [InlineKeyboardButton(text="✖ Отмена", callback_data=f"vid:ytcancel:{job_id}")],
        ]
    )


def _resolve_job_yt_meta(job: store.VideoJob) -> dict[str, Any]:
    meta = youtube_upload.build_shorts_metadata(
        job.script_dict(),
        source_text=job.source_text,
        lang=getattr(job, "lang", "ru"),
    )
    ov = job.job_overrides()
    if str(ov.get("__yt_title") or "").strip():
        meta["title"] = str(ov["__yt_title"]).strip()[:100]
    if str(ov.get("__yt_desc") or "").strip():
        meta["description"] = str(ov["__yt_desc"]).strip()[:4500]
    return meta


def _format_youtube_upload_preview(job_id: int, title: str, description: str, *, note: str = "") -> str:
    note_blk = f"\n\n{note}" if note else ""
    return (
        f"📤 <b>Загрузка Видео #{job_id} в YouTube Shorts</b>\n\n"
        f"📌 <b>Название:</b>\n<code>{html.escape(title)}</code>\n\n"
        f"📝 <b>Описание:</b>\n<code>{html.escape(description[:1500])}</code>\n\n"
        "✏️ <i>Чтобы поправить, ответь (Reply) на это сообщение:\n"
        "• 1-я строка — новое название, с новой строки — описание\n"
        "• или просто <code>Название: ...</code> / <code>Описание: ...</code></i>"
        f"{note_blk}"
    )[:4050]


def _job_mp4_path(job: store.VideoJob | None) -> Path | None:
    if job is None:
        return None
    if job.mp4_path:
        p = Path(job.mp4_path)
        if p.is_file():
            return p
    if job.work_dir:
        cand = Path(job.work_dir) / "final.mp4"
        if cand.is_file():
            return cand
    return None


def _kb_scene_failed(
    job_id: int,
    *,
    evidence_media: dict[str, Any] | None = None,
    media_scenes: list[int] | None = None,
) -> InlineKeyboardMarkup:
    active_m_fail = [int(x) for x in (media_scenes or []) if int(x) > 0]
    rows: list[list[InlineKeyboardButton]] = [
        [
            InlineKeyboardButton(text="🔄 Сцена ($0 TTS)", callback_data=f"vid:rebuild_scene:{job_id}"),
            InlineKeyboardButton(text="🎨 Стиль ($0)", callback_data=f"vid:tmenu:{job_id}:fail"),
        ]
    ]
    if evidence_media is not None or active_m_fail:
        rows.append(
            [
                InlineKeyboardButton(
                    text=_media_entry_button_label(active_m_fail, evidence_media),
                    callback_data=f"vid:mmenu:{job_id}:fail",
                )
            ]
        )
    rows.append(
        [
            InlineKeyboardButton(text="📝 Текст", callback_data=f"vid:edit:{job_id}"),
            InlineKeyboardButton(text="✖ Отмена", callback_data=f"vid:cancel:{job_id}"),
        ]
    )
    return InlineKeyboardMarkup(inline_keyboard=rows)


def _kb_retry_step(job_id: int, step: str, *, label: str = "🔄 Повторить шаг") -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(
        inline_keyboard=[
            [
                InlineKeyboardButton(text=label, callback_data=f"vid:retry:{job_id}:{step}"),
                InlineKeyboardButton(text="✖ Отмена", callback_data=f"vid:cancel:{job_id}"),
            ]
        ]
    )


def _legacy_active_variant_dict(script: dict[str, Any] | None) -> dict[str, Any]:
    """Обратная совместимость для чтения старых `video_jobs`, где `len(variants) > 1`."""
    if not isinstance(script, dict):
        return {}
    variants = script.get("variants")
    if not isinstance(variants, list) or not variants:
        return {}
    try:
        a_idx = max(0, min(len(variants) - 1, int(script.get("active_variant") or 0)))
    except (TypeError, ValueError):
        a_idx = 0
    v = variants[a_idx]
    return v if isinstance(v, dict) else {}


def _extract_script_voiceover(script: dict[str, Any] | None) -> str:
    """Безопасно извлекает текст озвучки (`en` -> `voiceover_en`, `ru` -> `voiceover_ru`, включая старые `variants[]`) без `'None'`."""
    if not isinstance(script, dict):
        return ""
    lang_norm = "en" if str(script.get("lang") or "ru").strip().lower() == "en" else "ru"
    cand = (script.get("voiceover_en") or script.get("voiceover_ru") or "") if lang_norm == "en" else (script.get("voiceover_ru") or "")
    s = re.sub(r"\s+", " ", str(cand).strip())
    if not s or s.lower() in {"none", "null", "n/a", "undefined"}:
        act_v = _legacy_active_variant_dict(script)
        if act_v:
            cand_v = (act_v.get("voiceover_en") or act_v.get("voiceover_ru") or "") if lang_norm == "en" else (act_v.get("voiceover_ru") or "")
            s = re.sub(r"\s+", " ", str(cand_v).strip())
    return "" if s.lower() in {"none", "null", "n/a", "undefined"} else s


TELEGRAM_CAPTION_MAX_CHARS: int = 1024
_SCENE_KEYCAP_BADGES: tuple[str, ...] = ("1️⃣", "2️⃣", "3️⃣", "4️⃣", "5️⃣", "6️⃣", "7️⃣", "8️⃣", "9️⃣", "🔟")


def _telegram_visible_utf16_len(html_text: str) -> int:
    """Точная видимая длина сообщения в UTF-16 code units после снятия HTML-тегов (лимит Telegram `caption` = 1024)."""
    plain = html.unescape(re.sub(r"<[^>]+>", "", str(html_text or "")))
    return len(plain.encode("utf-16-le")) // 2


def _fits_telegram_html_caption(html_text: str, limit: int = TELEGRAM_CAPTION_MAX_CHARS) -> bool:
    """Проверяет, помещается ли полная HTML-карточка в `caption` (`sendPhoto` / `sendVideo`) без обрезки сцен."""
    s = str(html_text or "")
    return _telegram_visible_utf16_len(s) <= max(64, int(limit) - 12) and len(s) <= 3900


def _detect_stale_frames_safe(
    script: dict[str, Any] | None,
    *,
    initial_script: dict[str, Any] | None = None,
) -> list[int]:
    if not isinstance(script, dict):
        return []
    try:
        _ensure_twidgest_on_sys_path()
        from core.canvas_story_engine import detect_stale_frames as _det_sf  # type: ignore[import-not-found]

        return list(_det_sf(script, initial_script=initial_script))
    except Exception:
        raw_sf = script.get("stale_frame_scenes")
        if isinstance(raw_sf, list):
            return [int(x) for x in raw_sf if str(x).isdigit()]
        beats = [b for b in (script.get("beats") or []) if isinstance(b, dict)]
        return [i + 1 for i, b in enumerate(beats) if b.get("stale_frame") and b.get("media_mode") != "source"]


def _job_stale_frames(job: store.VideoJob) -> list[int]:
    initial = job.initial_script_dict() if hasattr(job, "initial_script_dict") else None
    return _detect_stale_frames_safe(job.script_dict() or {}, initial_script=initial)


def _build_scene_voiceover_breakdown(
    script: dict[str, Any] | None,
    *,
    story_data: dict[str, Any] | None = None,
    animated_indices: set[int] | list[int] | None = None,
    show_mode_icons: bool = False,
    actual_timings: bool = False,
    initial_script: dict[str, Any] | None = None,
) -> list[str]:
    """Строит посценовую раскладку текста `1️⃣..N️⃣` без склейки и обрезки с флагом `⚠️ >max` по `SPOKEN_WORD_BUDGETS`."""
    sc = script if isinstance(script, dict) else {}
    legacy_v = _legacy_active_variant_dict(sc)
    lang_norm = "en" if str(sc.get("lang") or "ru").strip().lower() == "en" else "ru"
    theme_norm = _norm_theme(sc.get("theme") or "cartoon")
    vo = _extract_script_voiceover(sc)
    beats = [b for b in (sc.get("beats") or legacy_v.get("beats") or []) if isinstance(b, dict)]
    wps_card = 2.60 if lang_norm == "en" else (2.05 if theme_norm == "true_crime" else 2.20)
    w_unit = "w" if lang_norm == "en" else "сл"
    sec_unit = "s" if lang_norm == "en" else "с"

    sd = story_data if isinstance(story_data, dict) else {}
    cplan = sd.get("cartoon_plan") if isinstance(sd.get("cartoon_plan"), dict) else {}
    sd_shots = [s for s in (cplan.get("shots") or []) if isinstance(s, dict)]
    sd_beats = [b for b in (sd.get("beats") or []) if isinstance(b, dict)]
    n_total = len(sd_shots) if (actual_timings and sd_shots) else (len(beats) or 4)
    raw_tsc_b = int(sc["target_scenes"]) if str(sc.get("target_scenes") or "").isdigit() else n_total
    bud_key = raw_tsc_b if raw_tsc_b in (4, 5, 6) else (6 if n_total >= 6 else (5 if n_total == 5 else 4))
    stale_set = set(_detect_stale_frames_safe(sc, initial_script=initial_script))

    try:
        _ensure_twidgest_on_sys_path()
        from core.canvas_story_engine import (  # type: ignore[import-not-found]
            estimate_spoken_word_count as _est_swc_b,
            evaluate_scene_spoken_budgets as _eval_sb,
            get_spoken_word_budget as _get_sw_bud,
        )

        pver_b = str(sc.get("prompt_version") or "")
        bud_cfg = _get_sw_bud(lang_norm, bud_key, pver_b)
        s1_hi = int(bud_cfg["scene1_hard"][1])
        bd_hi = int(bud_cfg["body_hard"][1])
        eval_rows = _eval_sb(vo, beats, lang=lang_norm, n_scenes=bud_key, prompt_version=pver_b) if beats else []
    except Exception:
        _est_swc_b = lambda txt, lang="ru": len(str(txt or "").split())  # noqa: E731
        s1_hi = 11 if lang_norm == "en" else 9
        bd_hi = 18 if (lang_norm == "en" or bud_key == 4) else 16
        eval_rows = []

    anim_set = {int(x) for x in (animated_indices or ()) if int(x) > 0}
    lines_out: list[str] = []

    if actual_timings and (sd_shots or sd_beats):
        timed_items = sd_shots if sd_shots else sd_beats
        for pos, item in enumerate(timed_items):
            idx = int(item.get("index") or (pos + 1))
            fallback_seg = str(eval_rows[pos]["text"]) if pos < len(eval_rows) else ""
            seg_txt = re.sub(
                r"\s+",
                " ",
                str(item.get("spoken_text") or item.get("narration") or fallback_seg or "").strip(),
            )
            wc_i = int(_est_swc_b(seg_txt, lang=lang_norm)) if seg_txt else 0
            t0 = float(item.get("t0") or 0.0)
            t1 = float(item.get("t1") or t0)
            dur_i = float(item.get("beat_dur_s") or max(0.0, t1 - t0))
            if dur_i <= 0.05 and wc_i > 0:
                dur_i = max(0.8, wc_i / wps_card)
            dur_lbl = f"{dur_i:.1f}{sec_unit}"
            hi = s1_hi if pos == 0 else bd_hi
            warn_lbl = f" ⚠️ &gt;{hi}" if wc_i > hi else ""
            stale_lbl = " ⚠️ старый кадр" if idx in stale_set else ""
            is_card = item.get("media_mode") == "source"
            mode_lbl = (("📎 " if is_card else "🎬 " if idx in anim_set else "🖼 ") if show_mode_icons else "")
            badge_em = _SCENE_KEYCAP_BADGES[idx - 1] if 1 <= idx <= len(_SCENE_KEYCAP_BADGES) else f"{idx}."
            lines_out.append(
                f"{badge_em} {mode_lbl}<code>[{wc_i} {w_unit} · {dur_lbl}{warn_lbl}{stale_lbl}]</code> {html.escape(seg_txt)}"
            )
        return lines_out

    if eval_rows:
        for pos, row in enumerate(eval_rows):
            idx = int(row.get("index") or (pos + 1))
            seg_txt = re.sub(r"\s+", " ", str(row.get("text") or "").strip())
            wc_i = int(row.get("spoken_words") or 0)
            est_i = max(0.8, wc_i / wps_card) if wc_i > 0 else 0.0
            dur_lbl = f"~{est_i:.1f}{sec_unit}"
            hi = int(row.get("hard_max") or (s1_hi if pos == 0 else bd_hi))
            warn_lbl = f" ⚠️ &gt;{hi}" if wc_i > hi else ""
            stale_lbl = " ⚠️ старый кадр" if idx in stale_set else ""
            is_card_row = pos < len(beats) and beats[pos].get("media_mode") == "source"
            mode_lbl = "📎 " if is_card_row else (("🎬 " if idx in anim_set else "🖼 ") if show_mode_icons else "")
            badge_em = _SCENE_KEYCAP_BADGES[idx - 1] if 1 <= idx <= len(_SCENE_KEYCAP_BADGES) else f"{idx}."
            lines_out.append(
                f"{badge_em} {mode_lbl}<code>[{wc_i} {w_unit} · {dur_lbl}{warn_lbl}{stale_lbl}]</code> {html.escape(seg_txt)}"
            )
        return lines_out

    if vo:
        wc_all = int(_est_swc_b(vo, lang=lang_norm))
        est_all = max(0.8, wc_all / wps_card)
        lines_out.append(f"1️⃣ <code>[{wc_all} {w_unit} · ~{est_all:.1f}{sec_unit}]</code> {html.escape(vo)}")
    return lines_out


async def _upsert_overflow_breakdown_message(
    bot: Bot,
    st: store.Store,
    job: store.VideoJob,
    chat_id: int,
    overflow_html: str,
    *,
    override_key: str = "__preview_breakdown_msg_id",
    force_new_below_media: bool = False,
) -> int:
    """Отправляет или обновляет через `editMessageText` полное сообщение с посценовой раскладкой (до 4096 симв.), когда `caption > 1024`."""
    ov = job.job_overrides()
    prev_mid_raw = str(ov.get(override_key) or "").strip()
    prev_mid = int(prev_mid_raw) if prev_mid_raw.isdigit() else 0
    safe_html = overflow_html[:4080]
    if prev_mid > 0 and not force_new_below_media:
        try:
            await bot.edit_message_text(
                text=safe_html,
                chat_id=chat_id,
                message_id=prev_mid,
                parse_mode="HTML",
            )
            return prev_mid
        except Exception:
            pass
    sent = await bot.send_message(chat_id, safe_html, parse_mode="HTML")
    if hasattr(st, "patch_video_job_overrides_atomic"):
        await st.patch_video_job_overrides_atomic(job.id, {override_key: str(sent.message_id)})
    else:
        ov[override_key] = str(sent.message_id)
        await st.update_video_job(job.id, job_overrides_json=json.dumps(ov, ensure_ascii=False))
    return int(sent.message_id)


DEFAULT_PITCH_AUTO_VETO_MINUTES: int = 90
MIN_POST_EDIT_VETO_MINUTES: int = 20
MAX_PITCH_AUTO_OVERDUE_MINUTES: int = 180
MAX_PITCH_AUTO_START_RETRIES: int = 3
PITCH_AUTO_RETRY_BACKOFF_SEC: int = 120
_PITCH_MSK_TZ = timezone(timedelta(hours=3))


def _is_job_claim_disputed(ov: dict[str, Any] | None, script: dict[str, Any] | None = None) -> bool:
    """Возвращает True, если OSINT или воркер сценария пометил сюжет как `disputed` (спорный/опровергнутый)."""
    if isinstance(ov, dict) and str(ov.get("topic_claim_status") or "").strip().lower() == "disputed":
        return True
    if isinstance(script, dict) and str(script.get("topic_claim_status") or "").strip().lower() == "disputed":
        return True
    return False


def _classify_claim_status_safe(source_text: str, osint_brief: str = "") -> str:
    """Безопасный вызов `canvas_story_engine.classify_topic_claim_status` с regex-fallback."""
    try:
        _ensure_twidgest_on_sys_path()
        from core import canvas_story_engine as _cse_cls  # type: ignore[import-not-found]

        return str(_cse_cls.classify_topic_claim_status(source_text, osint_brief=osint_brief) or "").strip().lower()
    except Exception:
        if re.search(r"CLAIM_STATUS\s*:\s*disputed\b", f"{osint_brief}\n{source_text}", re.I):
            return "disputed"
        return ""


def _parse_iso_utc(raw: Any) -> datetime | None:
    s = str(raw or "").strip()
    if not s:
        return None
    if s.endswith("Z"):
        s = s[:-1] + "+00:00"
    try:
        dt = datetime.fromisoformat(s)
    except ValueError:
        return None
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return dt.astimezone(timezone.utc)


def _touch_pitch_auto_on_edit(
    ov: dict[str, Any],
    script: dict[str, Any] | None = None,
    *,
    now_utc: datetime | None = None,
) -> None:
    """Продлевает окно вето минимум на 20 мин после любой правки на Шаге 1 и синхронизирует `script['__pitch_auto']`."""
    if str(ov.get("__pitch_auto_mode") or "") != "rhythm_yt":
        return
    if str(ov.get("__pitch_auto_status") or "") != "armed":
        return
    now = now_utc or datetime.now(timezone.utc)
    min_dl = now + timedelta(minutes=MIN_POST_EDIT_VETO_MINUTES)
    cur_dl = _parse_iso_utc(ov.get("__pitch_auto_deadline_utc"))
    eff_dl = max(cur_dl, min_dl) if cur_dl is not None else min_dl
    dl_iso = eff_dl.strftime("%Y-%m-%dT%H:%M:%SZ")
    ov["__pitch_auto_deadline_utc"] = dl_iso
    raw_vm = ov.get("__pitch_auto_veto_min") or DEFAULT_PITCH_AUTO_VETO_MINUTES
    eff_vm = max(1, int(raw_vm) if str(raw_vm).isdigit() else DEFAULT_PITCH_AUTO_VETO_MINUTES)
    if isinstance(script, dict):
        script["__pitch_auto"] = {
            "mode": "rhythm_yt",
            "status": "armed",
            "deadline_utc": dl_iso,
            "veto_min": eff_vm,
        }


def _extract_pitch_auto_info(
    script: dict[str, Any] | None = None,
    job_overrides: dict[str, Any] | None = None,
) -> dict[str, Any]:
    ov = job_overrides if isinstance(job_overrides, dict) else {}
    sc_auto = (script or {}).get("__pitch_auto") if isinstance(script, dict) else None
    sc_map = sc_auto if isinstance(sc_auto, dict) else {}

    mode = str(ov.get("__pitch_auto_mode") or sc_map.get("mode") or "").strip()
    status = str(ov.get("__pitch_auto_status") or sc_map.get("status") or "").strip()
    deadline_raw = str(ov.get("__pitch_auto_deadline_utc") or sc_map.get("deadline_utc") or "").strip()
    raw_min = ov.get("__pitch_auto_veto_min") or sc_map.get("veto_min") or DEFAULT_PITCH_AUTO_VETO_MINUTES
    veto_min = int(raw_min) if str(raw_min).isdigit() else DEFAULT_PITCH_AUTO_VETO_MINUTES
    deadline_dt = _parse_iso_utc(deadline_raw)
    active = mode == "rhythm_yt" and status == "armed" and deadline_dt is not None
    return {
        "active": active,
        "mode": mode,
        "status": status,
        "deadline_utc": deadline_raw,
        "deadline_dt": deadline_dt,
        "veto_min": max(1, veto_min),
    }


def _format_script_card(
    job_id: int,
    script: dict[str, Any],
    *,
    assets_count: int = 0,
    unfurl_summary: str = "",
    osint_enriched: bool = False,
    evidence_media: dict[str, Any] | None = None,
    initial_script: dict[str, Any] | None = None,
    job_overrides: dict[str, Any] | None = None,
) -> str:
    lang_norm = "en" if str(script.get("lang") or "ru").strip().lower() == "en" else "ru"
    lang_badge = "🇬🇧 EN" if lang_norm == "en" else "🇷🇺 RU"
    theme_norm = _norm_theme(script.get("theme") or "dark")
    theme_badge = _theme_badge(theme_norm)
    legacy_v = _legacy_active_variant_dict(script)
    vo = _extract_script_voiceover(script)[:1800]
    wc_written = len(vo.split())
    try:
        _ensure_twidgest_on_sys_path()
        from core.canvas_story_engine import estimate_spoken_word_count as _est_swc  # type: ignore[import-not-found]
        wc = int(_est_swc(vo, lang=lang_norm)) if vo else 0
    except Exception:
        wc = wc_written
    hud = str(script.get("hud_title") or legacy_v.get("hud_title") or "CANVAS V2").strip()[:60]
    beats = list(script.get("beats") or legacy_v.get("beats") or [])
    stale_nums_card = _detect_stale_frames_safe(script, initial_script=initial_script)
    stale_set_card = set(stale_nums_card)
    scene_vo_lines = _build_scene_voiceover_breakdown(
        script, show_mode_icons=False, actual_timings=False, initial_script=initial_script
    )
    beat_wcs = list(script.get("beat_word_counts") or [])
    beat_lines = []
    max_show_beats = 10 if theme_norm == "story" else 6
    for bi_c, b in enumerate(beats[:max_show_beats]):
        idx = int(b.get("index") or (len(beat_lines) + 1))
        bt = html.escape(str(b.get("title") or "")[:38])
        bv = html.escape(str(b.get("visual") or "")[:220])  # столько же хранит сценарий, обрезанный по границе фразы
        ed_mark = " 📎 медиа источника" if b.get("media_mode") == "source" else " ✏️" if b.get("user_edited") else ""
        stale_mark = " ⚠️ <b>под старую строку</b>" if idx in stale_set_card else ""
        wc_tag = f" <i>({int(beat_wcs[bi_c])} сл.)</i>" if bi_c < len(beat_wcs) and int(beat_wcs[bi_c] or 0) > 0 else ""
        beat_lines.append(f"{idx}. <b>{bt}</b>{wc_tag}{ed_mark}{stale_mark} — {bv}")
    assets_note = f" · 🖼 фото: {assets_count}" if assets_count else ""
    sp = script.get("stage_plan") if isinstance(script.get("stage_plan"), dict) else {}
    arch = str(sp.get("archetype") or "").strip()
    arch_note = f" · 🎥 <code>{html.escape(arch[:20])}</code>" if arch else ""
    osint_note = " · 🔎 OSINT" if osint_enriched else ""
    pb_ver_card = script.get("playbook_version")
    loop_note = f" · 📈 loop:v{int(pb_ver_card)}" if str(pb_ver_card or "").isdigit() and int(pb_ver_card) > 0 else ""
    raw_mq = script.get("media_queries") or legacy_v.get("media_queries") or []
    media_queries = [str(q).strip() for q in raw_mq if str(q or "").strip()][:2]
    mq_line = (
        f"\n🖼 Авто-фото ($0.00): <code>{html.escape(', '.join(media_queries)[:120])}</code>"
        if (media_queries and theme_norm not in _ACTIVE_NB_THEMES) else ""
    )
    unf_line = f"\n🔗 Источник: <i>{html.escape(unfurl_summary[:140])}</i>" if unfurl_summary else ""
    claim_st_card = str(script.get("topic_claim_status") or "").strip().lower()
    if claim_st_card == "disputed":
        unf_line += "\n🚨 <b>Достоверность:</b> <code>disputed</code> (тезис оспаривается / есть опровержения — подача через угол проверки)"
    elif claim_st_card == "author_only":
        unf_line += "\n⚠️ <b>Достоверность:</b> <code>author_only</code> (один автор без независимой верификации — подача с оговоркой)"
    if bool(script.get("preserve_cached_keyframes")):
        unf_line += "\n🖼 <b>Кэш кадров:</b> готовые иллюстрации Nano Banana сохранены (<b>$0.00</b>), перерисуются только кадры с новым описанием"
    active_media_card_nums = _media_scene_numbers(script)
    if theme_norm in _ACTIVE_NB_THEMES and (evidence_media is not None or active_media_card_nums):
        ev_lbl_s1 = _format_evidence_label(evidence_media) if isinstance(evidence_media, dict) else "файл источника"
        if active_media_card_nums:
            unf_line += (
                f"\n📎 <b>Медиа источника:</b> {ev_lbl_s1} — <b>в сцене {_scene_nums(active_media_card_nums)}</b> "
                f"(<b>$0.00</b> · заменить/убрать кнопкой ниже или <code>ИИ {active_media_card_nums[0]}</code>)"
            )
        else:
            unf_line += (
                f"\n📎 <b>Медиа источника:</b> {ev_lbl_s1} — <i>можно вставить в любую сцену за <b>$0.00</b> "
                f"(кнопка «📎 Вставить…» ниже или <code>Медиа 2</code>)</i>"
            )
    cliches = [str(c) for c in (script.get("cliche_warnings") or []) if c]
    cliche_line = (
        f"\n⚠️ <i>Замечены штампы ({html.escape(', '.join(cliches[:2])[:100])}) — можно нажать «🔄 Другой угол» или поправить ответом.</i>"
        if cliches else ""
    )
    vfit = str(script.get("visual_fit") or "medium").strip().lower()
    vfit_note = str(script.get("visual_fit_note") or "").strip()[:120]
    vfit_badge = {"high": " · 🟢 fit:high", "medium": " · 🟡 fit:med", "low": " · 🔴 fit:low"}.get(vfit, "")
    wps_card = 2.60 if lang_norm == "en" else (2.05 if theme_norm == "true_crime" else 2.20)
    est_s = max(1, int(round(wc / wps_card + 0.50))) if wc else 0
    dur_note = f" (~{est_s}с)" if est_s else ""
    vfit_warn = ""
    if bool(script.get("teaser_without_outcome")):
        vfit_warn = (
            "\n\n⚠️ <b>Тизер без развязки: в источнике нет результата/вывода</b> — "
            "добери факты кнопкой «🔎 Добрать OSINT» или возьми другой источник."
        )
    elif vfit == "low":
        reason_part = f" ({html.escape(vfit_note)})" if vfit_note else ""
        vfit_warn = (
            "\n\n⚠️ <b>Тема-мнение без визуального действия</b> (риск скучных текстовых слайдов)"
            f"{reason_part} — лучше увести в <b>📝 Эссе</b> либо развернуть через физический масштаб/механизм."
        )
    if bool(script.get("low_video_substance")):
        vfit_warn += (
            "\n\n⚠️ <b>Мало конкретной фактуры для видео</b> (`low_video_substance`: в источнике нет предметных эпизодов, "
            "шагов механизма или цифр) — лучше добрать фактуру или увести в <b>📝 Эссе</b>."
        )
    if bool(script.get("osint_no_new_facts")):
        vfit_warn += "\n\n🔎 <b>OSINT: новых данных сверх исходного поста не найдено</b> — оценка фактуры не повышена."
    try:
        _ensure_twidgest_on_sys_path()
        from core.canvas_story_engine import audit_placeholder_props  # type: ignore[import-not-found]
        prop_warns = audit_placeholder_props(script)
    except Exception:
        prop_warns = []
    if prop_warns:
        vfit_warn += f"\n\n🎨 <b>Кадры-заглушки:</b> {html.escape(' · '.join(prop_warns)[:220])}"
    raw_val_warns = list(script.get("pre_preview_warnings") or []) + [
        w for w in (script.get("validation_warnings") or []) if w not in (script.get("pre_preview_warnings") or [])
    ]
    pre_warns = [str(w).strip() for w in raw_val_warns if str(w).strip()]
    pre_line = (
        "\n⚠️ <b>Валидатор сценария:</b> "
        + html.escape(" · ".join(pre_warns[:3])[:260])
        if pre_warns else ""
    )
    ret_warns = [str(w).strip() for w in (script.get("retention_warnings") or []) if str(w).strip()]
    ret_line = (
        "\n⚠️ <b>Риск удержания:</b> "
        + html.escape(" · ".join(ret_warns[:3])[:260])
        if ret_warns else ""
    )
    fg_doc = script.get("fact_grounding") if isinstance(script.get("fact_grounding"), dict) else {}
    fg_warns = [str(w).strip() for w in (fg_doc.get("warnings") or []) if str(w).strip()]
    fg_line = (
        "\n🔎 <b>Сверка с источником:</b> "
        + html.escape(" · ".join(fg_warns[:3])[:260])
        if fg_warns else ""
    )
    sync_warns = [str(w).strip() for w in (script.get("scene_sync_warnings") or []) if str(w).strip()]
    sync_line = (
        "\n✏️ <b>Авторские сцены:</b> "
        + html.escape(" · ".join(sync_warns[:2])[:220])
        if sync_warns else ""
    )
    stale_line = (
        f"\n⚠️ <b>Кадры под старую строку ({_scene_nums(stale_nums_card)}):</b> текст озвучки заменён, а описание кадра осталось прежним — нажми «Обновить старые кадры» или напиши <code>Кадр {stale_nums_card[0]}: ...</code>"
        if stale_nums_card
        else ""
    )
    out_doc = script.get("source_outlier") if isinstance(script.get("source_outlier"), dict) else {}
    outlier_line = ""
    if out_doc and float(out_doc.get("multiplier") or 0) >= 5.0:
        om = float(out_doc.get("multiplier") or 0)
        ou = html.escape(str(out_doc.get("username") or "").lstrip("@")[:32])
        omed = int(round(float(out_doc.get("author_median") or 0)))
        olk = int(out_doc.get("likes") or 0)
        obadge = "🔥 <b>Нишевый выброс ≥10×:</b>" if om >= 10.0 else "⚡ <b>Выше медианы автора:</b>"
        outlier_line = f"\n{obadge} <b>{om:.1f}×</b> у @{ou} ({olk} лайков при медиане {omed})"
    try:
        vp_card = _get_image_backend().get_voice_profile(script.get("voice_key"), theme=theme_norm)
        voice_card_lbl = f"{vp_card['label']} · {vp_card['key']} · v2"
    except Exception:
        voice_card_lbl = f"{str(script.get('voice_key') or 'author_male')} · v2"
    cur_card_scenes = (
        len(beats)
        if len(beats) in (4, 5, 6)
        else (int(script["target_scenes"]) if str(script.get("target_scenes") or "") in ("4", "5", "6") else 4)
    )
    fmt_len_badge = (
        "📖 История ~33с"
        if cur_card_scenes == 6
        else ("📐 ~27с (5 сц.)" if cur_card_scenes == 5 else "⚡ ~20с")
    )
    raw_rec_sc = script.get("recommended_scenes")
    rec_sc_val = int(raw_rec_sc) if str(raw_rec_sc or "").isdigit() else 0
    density_hint_line = (
        "\n💡 <b>Плотность сюжета:</b> материал компактный (одноходовая история/список) — в формате "
        "<b>⚡ ~20с (4 сц.)</b> темп будет плотнее без растяжки (переключатель ниже — $0.00)."
        if (cur_card_scenes == 6 and rec_sc_val == 4)
        else ""
    )
    vo_block_html = "\n".join(scene_vo_lines) if scene_vo_lines else f"<blockquote>{html.escape(vo)}</blockquote>"
    media_hint_s1 = (
        "• Реальный кадр/видео из твита ($0.00): кнопка «📎 Медиа…» ниже или <code>Медиа 2</code> / <code>ИИ 2</code>\n"
        if (theme_norm in _ACTIVE_NB_THEMES and (evidence_media is not None or active_media_card_nums))
        else ""
    )
    auto_info_card = _extract_pitch_auto_info(script, job_overrides)
    if auto_info_card["active"] and auto_info_card["deadline_dt"] is not None:
        msk_lbl = auto_info_card["deadline_dt"].astimezone(_PITCH_MSK_TZ).strftime("%H:%M МСК")
        auto_veto_line = (
            f"\n⏱ <b>Zero-HIL автосборка:</b> старт в <b>{msk_lbl}</b> "
            f"(окно <b>{auto_info_card['veto_min']} мин</b>) → ✨ Живой ритм + YouTube Shorts, "
            f"если не нажать <b>«🛑 Отмена»</b>"
        )
    else:
        auto_veto_line = ""
    return (
        f"🎬 <b>Видео #{job_id} · {lang_badge} · {theme_badge} · {fmt_len_badge} · Шаг 1/3 — Сценарий</b>\n"
        f"<code>{html.escape(hud)}</code> · {wc} слов{dur_note}{assets_note}{arch_note}{vfit_badge}{osint_note}{loop_note}{auto_veto_line}{mq_line}{unf_line}{outlier_line}{vfit_warn}{density_hint_line}{fg_line}{sync_line}{stale_line}{pre_line}{ret_line}\n\n"
        f"<b>Посценовая озвучка (<code>{html.escape(voice_card_lbl)}</code>):</b>\n"
        f"{vo_block_html}\n\n"
        f"<b>План кадров ({len(beat_lines)}):</b>\n"
        + "\n".join(beat_lines)
        + cliche_line
        + "\n\n<i>Как поправить прямо в чате:\n"
          "• Текст сцен ($0 кадры): <code>Сцена 1: ...\\nСцена 2: ...</code> (или <code>S1: ...</code>)\n"
          "• Перерисовать картинку (~$0.04, $0 TTS): <code>Кадр 2: Крупный план сургучной печати</code>\n"
        + media_hint_s1
        + "• Можно вернуть сюда блок «План кадров» или «Посценовая озвучка» со своими правками ($0).\n"
          "• Дословная озвучка: <code>Текст: ...</code> · Общая правка: просто напиши текстом.</i>"
    )


def _resolve_job_prompt_version(job_id: int, *, existing: str = "", n_scenes: int | None = None) -> str:
    try:
        _ensure_twidgest_on_sys_path()
        from core.canvas_story_engine import resolve_script_prompt_version as _res_pver  # type: ignore[import-not-found]
        return str(_res_pver(existing or None, job_id=job_id, n_scenes=n_scenes))
    except ValueError:
        raise
    except Exception:
        if str(existing or "").strip():
            ex_s = str(existing).strip()[:64]
            if n_scenes == 6 and ex_s == "v4_director_intrigue":
                return "v4_story6_intrigue"
            if n_scenes == 4 and ex_s == "v4_story6_intrigue":
                return "v4_director_intrigue"
            if n_scenes == 6 and ex_s == "v3_director":
                return "v3_story6_arc"
            if n_scenes == 4 and ex_s in ("v3_story6_arc", "v6_1_essence", "v6_2_essence"):
                return "v3_director"
            return ex_s
        base = os.environ.get("SCRIPT_PROMPT_VERSION", "").strip() or (
            (os.environ.get("SCRIPT_PROMPT_VERSION_6", "").strip() or "v5_prose_first")
            if (n_scenes is None or n_scenes in (4, 5, 6))
            else "v3_director"
        )
        if os.environ.get("SCRIPT_AB_SPLIT", "").strip().lower() in ("1", "true", "yes", "on"):
            return f"{base}_{'b' if (int(job_id) % 2) == 1 else 'a'}"[:64]
        return base[:64]


def _safe_excerpt(text: str, limit: int = 240) -> str:
    s = re.sub(r"\s+", " ", (text or "").strip())
    if len(s) <= limit:
        return s
    return s[:limit].rstrip() + "…"


async def _safe_edit_markup(msg: Message | None, text: str | None = None, kb: InlineKeyboardMarkup | None = None) -> None:
    if msg is None:
        return
    try:
        if text is not None:
            if getattr(msg, "photo", None) or getattr(msg, "audio", None) or getattr(msg, "video", None):
                await msg.edit_caption(caption=text[:1020], reply_markup=kb, parse_mode="HTML")
            else:
                await msg.edit_text(text, reply_markup=kb, parse_mode="HTML")
        else:
            await msg.edit_reply_markup(reply_markup=kb)
    except (TelegramBadRequest, AttributeError):
        pass


@dataclass
class _MediaGroupBuffer:
    messages: list[Message] = field(default_factory=list)
    task: asyncio.Task | None = None


@dataclass
class VideoFlowContext:
    st: store.Store
    admin_id: int
    list_channels_cb: Callable[[int], Awaitable[list[Any]]]
    run_essay_cb: Callable[[Message, int, int, str], Awaitable[None]]
    runner: SystemdWorkerRunner = field(default_factory=SystemdWorkerRunner)
    jobs_dir: Path = field(default_factory=lambda: VIDEO_JOBS_DIR)
    debounce_s: float = MEDIA_GROUP_DEBOUNCE_S
    use_opus: bool = True
    enable_flux: bool = False
    enable_vlm_qc: bool = True
    overrides_path: Path | None = None
    twidgest_db: str = ""
    essayist_db: str = ""
    enrich_short_cb: Callable[[str], Awaitable[tuple[str, float, int, int]]] | None = None
    unfurl_text_cb: Callable[[str], Awaitable[str]] | None = None
    on_job_rendered_cb: Callable[[int], Awaitable[None]] | None = None
    on_pitch_batch_sync_cb: Callable[[Bot, int, int], Awaitable[None]] | None = None
    allowed_user_ids: set[int] = field(default_factory=set)
    allowed_usernames: set[str] = field(default_factory=lambda: set(DEFAULT_VIDEO_TESTER_USERNAMES))
    _mg_buffers: dict[str, _MediaGroupBuffer] = field(default_factory=dict)
    _recent_error_alerts: dict[tuple[int, str], float] = field(default_factory=dict)

    def _merged_env_allowed_users(self) -> tuple[set[int], set[str]]:
        raw_os = os.environ.get("VIDEO_ALLOWED_USERS", "")
        raw_vf = str(_get_video_env().get("VIDEO_ALLOWED_USERS", "") or "")
        combined = f"{raw_os},{raw_vf}".strip(",")
        return _parse_video_allowed_env(combined)

    def __post_init__(self) -> None:
        env_ids, env_names = self._merged_env_allowed_users()
        self.allowed_user_ids.update(env_ids)
        self.allowed_usernames.update(env_names)

    def sync_testers_from_rows(self, rows: list[dict[str, Any]]) -> None:
        """Синхронизирует in-memory whitelist с таблицей `video_testers` и `VIDEO_ALLOWED_USERS` (без рестарта бота)."""
        env_ids, env_names = self._merged_env_allowed_users()
        new_ids: set[int] = set(env_ids)
        new_names: set[str] = set(env_names)
        for r in rows or []:
            if not r.get("enabled"):
                continue
            uname = str(r.get("username") or "").lstrip("@").strip().lower()
            if uname:
                new_names.add(uname)
            raw_uid = r.get("user_id")
            if raw_uid is not None and str(raw_uid).lstrip("-").isdigit():
                uid_i = int(raw_uid)
                if uid_i != 0:
                    new_ids.add(uid_i)
        self.allowed_user_ids = new_ids
        self.allowed_usernames = new_names

    def is_video_user(self, user: Any) -> bool:
        """Проверяет доступ пользователя к видео-контуру (админ или тестер по `user_id`/`@username`)."""
        uid = getattr(user, "id", None)
        if not uid:
            return False
        uid_i = int(uid)
        if self.admin_id > 0 and uid_i == self.admin_id:
            return True
        if uid_i in self.allowed_user_ids:
            return True
        uname = (getattr(user, "username", None) or "").strip().lstrip("@").lower()
        if uname and uname in self.allowed_usernames:
            self.allowed_user_ids.add(uid_i)
            return True
        return False

    def can_manage_job(self, user: Any, job: store.VideoJob | None) -> bool:
        """Проверяет право управлять задачей (владелец задачи или суперадмин)."""
        if job is None or not self.is_video_user(user):
            return False
        uid_i = int(user.id)
        return job.user_id == uid_i or (self.admin_id > 0 and uid_i == self.admin_id)

    def _is_superadmin(self, user_id: int) -> bool:
        return bool(self.admin_id > 0 and int(user_id) == int(self.admin_id))

    def _allow_paid_i2v_for_user(self, user_id: int) -> bool:
        return True if self._is_superadmin(user_id) else _is_tester_paid_i2v_allowed()

    async def _ensure_job_user_defaults(
        self,
        job: store.VideoJob,
        *,
        username: str = "",
        theme: str | None = None,
    ) -> tuple[str, int | None]:
        """Подставляет липкие настройки `user_id` (`preferred_voice`, `preferred_scenes`) и стартовый дефолт `@Gi14n`."""
        ov = job.job_overrides()
        sc = job.script_dict() or {}
        eff_theme = _norm_theme(theme or getattr(job, "theme", "") or sc.get("theme") or "cartoon")
        prefs = await self.st.get_video_user_prefs(job.user_id)
        clean_uname = str(username or "").lstrip("@").strip().lower()
        if clean_uname and clean_uname != str(prefs.get("username") or ""):
            prefs = await self.st.set_video_user_prefs(job.user_id, username=clean_uname)
        eff_uname = clean_uname or str(prefs.get("username") or "").lstrip("@").strip().lower()

        try:
            ib = _get_image_backend()
            dual_ok = bool(ib.has_dual_voices_configured())
        except Exception:
            ib = None
            dual_ok = False

        raw_ov_voice = str(ov.get("voice_key") or "").strip().lower()
        pref_voice = str(prefs.get("preferred_voice") or "").strip().lower()
        if raw_ov_voice in ("author_male", "sister_female"):
            chosen_voice = raw_ov_voice
        elif pref_voice in ("author_male", "sister_female"):
            chosen_voice = pref_voice
        elif eff_uname in _FEMALE_VOICE_DEFAULT_USERNAMES and dual_ok:
            chosen_voice = "sister_female"
        elif ib is not None:
            chosen_voice = str(ib.resolve_default_voice_key_for_theme(eff_theme))
        else:
            chosen_voice = "author_male"
        if ib is not None:
            chosen_voice = str(ib.get_voice_profile(chosen_voice, theme=eff_theme)["key"])

        is_flex_auto = str(ov.get("prose_flexible_scenes") or "") == "1" and not ov.get("pinned_scenes")
        raw_ov_sc = ov.get("pinned_scenes") or ov.get("target_scenes")
        pref_sc = int(prefs.get("preferred_scenes") or 0)
        sc_tsc = sc.get("target_scenes")
        chosen_scenes: int | None
        if is_flex_auto:
            chosen_scenes = None
        elif str(raw_ov_sc or "").isdigit() and int(raw_ov_sc) in (4, 5, 6):
            chosen_scenes = int(raw_ov_sc)
        elif pref_sc in (4, 5, 6):
            chosen_scenes = pref_sc
        elif str(sc_tsc or "").isdigit() and int(sc_tsc) in (4, 5, 6):
            chosen_scenes = int(sc_tsc)
        else:
            chosen_scenes = 4

        changed = False
        if ov.get("voice_key") != chosen_voice:
            ov["voice_key"] = chosen_voice
            changed = True
        if is_flex_auto:
            if ov.get("target_scenes") is not None:
                ov["target_scenes"] = None
                changed = True
        elif int(ov.get("target_scenes") or 0) != chosen_scenes:
            ov["target_scenes"] = chosen_scenes
            changed = True
        if changed:
            new_ov_s = json.dumps(ov, ensure_ascii=False)
            await self.st.update_video_job(job.id, job_overrides_json=new_ov_s)
            job.job_overrides_json = new_ov_s
        return chosen_voice, chosen_scenes

    def make_work_dir(self, job_id: int) -> Path:
        wd = self.jobs_dir / f"job_{job_id}"
        wd.mkdir(parents=True, exist_ok=True)
        return wd

    async def download_photos(self, bot: Bot, messages: list[Message], work_dir: Path) -> list[str]:
        assets_dir = work_dir / "assets"
        saved: list[str] = []
        for msg in messages:
            if len(saved) >= MAX_ASSETS_PER_JOB:
                break
            if not msg.photo:
                continue
            largest = msg.photo[-1]
            assets_dir.mkdir(parents=True, exist_ok=True)
            dst = assets_dir / f"asset_{len(saved)}.jpg"
            try:
                await bot.download(largest, destination=dst)
                if dst.is_file() and dst.stat().st_size > 0:
                    saved.append(str(dst))
            except Exception as exc:
                log.warning("Не удалось скачать фото %s: %s", largest.file_id, exc)
        return saved

    async def _claim_or_notify(
        self,
        job_id: int,
        allowed_from: tuple[str, ...],
        new_state: str,
        step_tag: str,
        notify_cb: Callable[[str], Awaitable[None]],
    ) -> tuple[bool, int, str, Path]:
        job = await self.st.get_video_job(job_id)
        if not job:
            await notify_cb(f"⚠️ Задача #{job_id} не найдена.")
            return False, 0, "", Path()
        wd = Path(job.work_dir) if job.work_dir else self.make_work_dir(job_id)
        if not job.work_dir:
            await self.st.update_video_job(job_id, work_dir=str(wd))

        ok, att, reason = await self.st.claim_video_job_transition(
            job_id,
            allowed_from,
            new_state,
            check_global_busy=True,
            bump_attempt=True,
        )
        if not ok:
            if reason.startswith("busy:"):
                other_id = reason.split(":", 1)[1]
                await notify_cb(f"⏳ Сейчас уже выполняется видео-задача #{other_id}. Дождись её завершения или отмени.")
            else:
                await notify_cb(f"⏳ Действие сейчас недоступно (статус: {reason}).")
            return False, att, "", wd
        unit_name = f"essvid-{job_id}-{step_tag}-{att}"
        res_path = wd / f"res_{step_tag}_{att}.json"
        await self.st.update_video_job(job_id, unit_name=unit_name, result_path=str(res_path))
        return True, att, unit_name, res_path

    async def _maybe_enrich_short_source(
        self,
        bot: Bot,
        chat_id: int,
        job: store.VideoJob,
        wd: Path,
        *,
        allow_new_search: bool,
        force_osint: bool = False,
    ) -> str:
        """Кэшируемый OSINT-добор фактуры для коротких постов (< 50 слов после распаковки URL)."""
        src = (job.source_text or "").strip()
        if not src:
            return ""
        src_hash = hashlib.sha256(src.encode("utf-8")).hexdigest()[:16]
        cache_p = wd / "osint_brief.json"
        cached = _try_read_json(cache_p)
        cached_brief = str(cached.get("brief") or "").strip() if cached and cached.get("source_hash") == src_hash else ""
        if cached_brief and not force_osint:
            return cached_brief

        if not allow_new_search or self.enrich_short_cb is None:
            return cached_brief

        source_gate = _source_gate()
        has_url = bool(re.search(r"https?://", src))
        text_for_check = src
        if has_url:
            unf_cache = _try_read_json(wd / "unfurled_source.json")
            if (
                unf_cache
                and unf_cache.get("original_text") == src
                and unf_cache.get("unfurled_count", 0) > 0
                and str(unf_cache.get("enriched_text") or "").strip()
            ):
                text_for_check = str(unf_cache["enriched_text"]).strip()
            elif self.unfurl_text_cb is not None:
                try:
                    pre = (await self.unfurl_text_cb(src)) or ""
                except Exception:
                    pre = ""
                if pre.strip():
                    text_for_check = pre.strip()
                elif _count_content_words(src) < 3:
                    # Голая ссылка не распаковалась — не тратим поиск, даём воркеру вернуть `needs_source_text`
                    return ""
            elif _count_content_words(src) < 3:
                return ""

        wc = _count_content_words(text_for_check)
        need_osint, gate_reason = should_auto_enrich_short_source(text_for_check, has_url=has_url)
        if force_osint and wc >= 2:
            need_osint, gate_reason = True, "manual_osint"
        if not need_osint:
            if 3 <= wc < SHORT_SOURCE_ENRICH_MAX_WORDS:
                log.info("Видео #%d: авто-OSINT пропущен ($0.00, wc=%d, reason=%s)", job.id, wc, gate_reason)
            return ""

        try:
            await bot.send_message(
                chat_id,
                f"🔎 Видео #{job.id}: ищу в вебе факты сверх исходного поста (~$0.003)…"
                if force_osint
                else f"🔎 Видео #{job.id}: короткий пост ({wc} слов, якорь: <code>{gate_reason}</code>) — добираю проверенную фактуру веб-поиском (~$0.003)…",
                parse_mode="HTML",
            )
        except Exception:
            pass
        try:
            query = text_for_check
            if source_gate.is_teaser_without_outcome(text_for_check):
                query = f"Главный вопрос поиска: какой результат или вывод опубликован по этой проверке?\n\n{text_for_check}"
            brief, s_cost, s_in, s_out = await self.enrich_short_cb(query)
        except Exception as exc:
            log.warning("Видео #%d: OSINT-обогащение пропущено (%s)", job.id, exc)
            if force_osint:
                try:
                    await bot.send_message(chat_id, f"⚠️ Видео #{job.id}: веб-поиск не сработал, факты не добавлены.")
                except Exception:
                    pass
            return cached_brief

        brief = str(brief or "").strip()
        s_cost_f = float(s_cost or 0.0)
        s_in_i = int(s_in or 0)
        s_out_i = int(s_out or 0)
        if s_cost_f > 0 or s_in_i > 0 or s_out_i > 0:
            await self.st.record_cost(
                job.channel_id or 0,
                job.user_id,
                bool(brief),
                1 if brief else 0,
                s_in_i,
                s_out_i,
                cost_usd=s_cost_f,
                kind="video_search",
                chars=len(brief),
            )
            await self.st.add_video_job_cost(job.id, s_cost_f)

        # Повторный поиск без новых фактов не затирает прежнюю справку, КРОМЕ случая, когда свежий OSINT ВПЕРВЫЕ принёс опровержение (`disputed`)!
        fresh_disputed = bool(brief) and _classify_claim_status_safe(text_for_check, brief) == "disputed"
        cached_disputed = bool(cached_brief) and _classify_claim_status_safe(text_for_check, cached_brief) == "disputed"
        newly_disputed = fresh_disputed and not cached_disputed
        if cached_brief and not newly_disputed and not (brief and source_gate.osint_adds_external_facts(brief, text_for_check)):
            return cached_brief
        if newly_disputed and cached_brief:
            prev_body = re.sub(r"(?im)^\s*CLAIM_STATUS\s*:.*$", "", cached_brief).strip()
            if prev_body:
                brief = f"{brief}\n{prev_body}".strip()[:1800]
        if brief:
            wd.mkdir(parents=True, exist_ok=True)
            tmp = cache_p.with_suffix(".json.tmp")
            tmp.write_text(
                json.dumps(
                    {"source_hash": src_hash, "brief": brief, "cost_usd": s_cost_f, "words_before": wc},
                    ensure_ascii=False,
                    indent=2,
                ),
                encoding="utf-8",
            )
            os.replace(tmp, cache_p)
        return brief

    async def _keep_script_without_new_facts(
        self,
        bot: Bot,
        chat_id: int,
        job: store.VideoJob,
        wd: Path,
        osint_brief: str,
        edit_instruction: str,
        before: store.VideoJob,
    ) -> bool:
        """Поиск ничего не добавил к посту: сценарий остаётся прежним, модель не пересказывает тот же источник ещё раз."""
        source_gate = _source_gate()
        script = job.script_dict() or {}
        if not script or (edit_instruction and not source_gate.is_pure_osint_request(edit_instruction)):
            return False
        unf = _try_read_json(wd / "unfurled_source.json") or {}
        src = str(job.source_text or "").strip()
        if unf.get("original_text") == src and str(unf.get("enriched_text") or "").strip():
            src = str(unf["enriched_text"]).strip()
        det_claim_k = _classify_claim_status_safe(src, osint_brief)
        if det_claim_k == "disputed" and str(script.get("topic_claim_status") or "").strip().lower() != "disputed":
            # Новое опровержение — обязательно переписываем сценарий с оговоркой и снимаем Zero-HIL в `_await_script`!
            return False
        if source_gate.osint_adds_external_facts(osint_brief, src):
            return False
        source_gate.apply_source_gate(
            script, src, osint_brief=osint_brief, osint_requested=True, previous_fit=str(script.get("visual_fit") or "")
        )
        ov_k = job.job_overrides()
        if det_claim_k == "disputed" or _is_job_claim_disputed(ov_k, script):
            script["topic_claim_status"] = "disputed"
            if str(ov_k.get("__pitch_auto_mode") or "") == "rhythm_yt":
                if hasattr(self.st, "set_pitch_auto_status_atomic"):
                    await self.st.set_pitch_auto_status_atomic(
                        job.id,
                        "paused_disputed",
                        allowed_from_statuses=("waiting_script", "armed"),
                        extra_overrides={"topic_claim_status": "disputed"},
                    )
                if isinstance(script.get("__pitch_auto"), dict):
                    script["__pitch_auto"]["status"] = "paused_disputed"
                await self._notify_pitch_batch_sync(bot, chat_id, ov_k.get("__pitch_batch_id"))
        fresh_ov_k = ((await self.st.get_video_job(job.id)) or job).job_overrides()
        head = f"🔎 Видео #{job.id}: поиск не дал новых данных сверх исходного поста, сценарий оставил без изменений."
        if before.state == "preview_ready":
            # Готовое превью остаётся в силе: переозвучивать нечего
            await self.st.update_video_job_if_state(
                job.id, ("scripting",), state="preview_ready", unit_name=before.unit_name, result_path=before.result_path
            )
            try:
                await bot.send_message(chat_id, head)
            except Exception:
                pass
            return True
        if not await self.st.update_video_job_if_state(
            job.id, ("scripting",), state="script_edit", unit_name="", script_json=json.dumps(script, ensure_ascii=False)
        ):
            return True
        ev_osint = _load_evidence_media(job)
        try:
            sent = await bot.send_message(
                chat_id,
                f"{head}\n\n"
                + _format_script_card(
                    job.id,
                    script,
                    assets_count=len(job.media_paths()),
                    evidence_media=ev_osint,
                    initial_script=job.initial_script_dict() if hasattr(job, "initial_script_dict") else None,
                    job_overrides=fresh_ov_k,
                ),
                parse_mode="HTML",
                reply_markup=_kb_script_edit(job.id, script=script, evidence_media=ev_osint, job_overrides=fresh_ov_k),
            )
            await self.st.update_video_job_if_state(job.id, ("script_edit",), card_msg_id=sent.message_id)
        except Exception:
            pass
        return True

    async def start_script_step(
        self,
        bot: Bot,
        chat_id: int,
        job_id: int,
        *,
        allowed_from: tuple[str, ...] = (
            "choose_format", "choose_lang", "choose_length", "needs_source_text", "script_edit", "preview_ready", "scene_failed", "failed"
        ),
        angle_hint: str = "",
        edit_instruction: str = "",
        literal_text: str = "",
        force_unfurl: bool = False,
        force_osint: bool = False,
        fresh_format_regen: bool = False,
        on_claimed: Callable[[], Awaitable[Any]] | None = None,
    ) -> bool:
        pre_job_q = await self.st.get_video_job(job_id)
        if pre_job_q is not None and not self._is_superadmin(pre_job_q.user_id):
            v_cap = _get_tester_daily_video_cap()
            if v_cap > 0:
                usage_q = await self.st.get_tester_daily_usage(pre_job_q.user_id, exclude_job_id=job_id)
                if int(usage_q["videos_used"]) >= v_cap:
                    s_cap_lbl = _get_tester_daily_nanobanana_cap()
                    s_part = f" (сцен Nano Banana: {usage_q['scenes_used']}/{s_cap_lbl})" if s_cap_lbl > 0 else ""
                    await bot.send_message(
                        chat_id,
                        f"⏳ Достигнут дневной лимит тестового доступа: <b>{usage_q['videos_used']} из {v_cap}</b> видеороликов за сегодня{s_part}. "
                        f"Новые генерации откроются после 00:00 UTC.",
                        parse_mode="HTML",
                    )
                    return False

        async def _notify(txt: str) -> None:
            try:
                await bot.send_message(chat_id, txt)
            except Exception:
                pass

        ok, att, unit_name, res_path = await self._claim_or_notify(
            job_id, allowed_from, "scripting", "script", _notify
        )
        if not ok:
            return False

        if on_claimed is not None:
            try:
                await on_claimed()
            except Exception:
                pass

        job = await self.st.get_video_job(job_id)
        assert job is not None
        wd = Path(job.work_dir)
        has_url = bool(re.search(r"https?://", job.source_text or ""))

        osint_brief = ""
        if not literal_text:
            osint_brief = await self._maybe_enrich_short_source(
                bot,
                chat_id,
                job,
                wd,
                allow_new_search=(force_osint or (not edit_instruction and not angle_hint)),
                force_osint=force_osint,
            )
            # Защита от cancel-гонки во время веб-поиска
            job_check = await self.st.get_video_job(job_id)
            if not job_check or job_check.state != "scripting":
                return False
            job = job_check
            if force_osint and await self._keep_script_without_new_facts(bot, chat_id, job, wd, osint_brief, edit_instruction, pre_job_q):
                return False

        job_lang = "en" if str(getattr(job, "lang", "ru") or "ru").strip().lower() == "en" else "ru"
        job_theme = _norm_theme(getattr(job, "theme", "dark") or "dark")
        step_voice_key, step_target_scenes = await self._ensure_job_user_defaults(job, theme=job_theme)
        sc_count_lbl = "4–6 сцен" if step_target_scenes is None else f"{step_target_scenes} {'сцены' if step_target_scenes == 4 else 'сцен'}"
        if literal_text:
            mode_lbl = "применяю дословный текст"
        elif angle_hint:
            mode_lbl = "подбираю другой угол"
        elif edit_instruction:
            mode_lbl = (
                "распаковываю ссылку и обновляю сценарий"
                if re.search(r"https?://", edit_instruction)
                else "правлю сценарий"
            )
        elif has_url:
            mode_lbl = f"распаковываю ссылку и пишу сценарий ({sc_count_lbl})"
        else:
            mode_lbl = f"пишу сценарий и план ({sc_count_lbl})"
        lang_tag = "🇬🇧 EN" if job_lang == "en" else "🇷🇺 RU"
        theme_tag = _theme_badge(job_theme)
        try:
            await bot.send_message(chat_id, f"✍️ Видео #{job_id} ({lang_tag} · {theme_tag}): {mode_lbl}…")
        except Exception as tg_exc:
            log.warning("Telegram progress message failed in start_script_step #%d: %s", job_id, tg_exc)

        cur_sc_for_step = {} if fresh_format_regen else (job.script_dict() or {})
        ov_for_pver = job.job_overrides()
        if edit_instruction and cur_sc_for_step:
            cur_beats_cnt = len([b for b in (cur_sc_for_step.get("beats") or []) if isinstance(b, dict)])
            if cur_beats_cnt in (4, 5, 6):
                step_target_scenes = cur_beats_cnt
        if fresh_format_regen:
            if hasattr(self.st, "patch_video_job_overrides_atomic"):
                ov_for_pver = await self.st.patch_video_job_overrides_atomic(job_id, {"__reset_initial_script": "1"})
            else:
                ov_for_pver["__reset_initial_script"] = "1"
                await self.st.update_video_job(job_id, job_overrides_json=json.dumps(ov_for_pver, ensure_ascii=False))
            job.job_overrides_json = json.dumps(ov_for_pver, ensure_ascii=False)
        existing_pver = str(
            getattr(job, "prompt_version", "")
            or ov_for_pver.get("prompt_version")
            or ("" if fresh_format_regen else cur_sc_for_step.get("prompt_version") or "")
        ).strip()
        step_prompt_ver = _resolve_job_prompt_version(
            job_id,
            existing=existing_pver,
            n_scenes=6 if (step_target_scenes is None and existing_pver == "") else step_target_scenes,
        )
        if step_prompt_ver != str(getattr(job, "prompt_version", "") or ""):
            await self.st.update_video_job(job_id, prompt_version=step_prompt_ver)
        media_paths = job.media_paths()
        ov_step = job.job_overrides()
        flex_scenes_flag = bool(ov_step.get("prose_flexible_scenes") == "1" and not edit_instruction)
        payload = {
            "job_id": job_id,
            "source_text": job.source_text,
            "lang": job_lang,
            "theme": job_theme,
            "osint_brief": osint_brief,
            "osint_requested": bool(force_osint),
            "angle_hint": angle_hint,
            "edit_instruction": edit_instruction,
            "current_script": cur_sc_for_step or None,
            "initial_script": (job.initial_script_dict() or None) if hasattr(job, "initial_script_dict") else None,
            "literal_text": literal_text,
            "media_paths": media_paths,
            "assets_count": len(media_paths),
            "twidgest_db": self.twidgest_db or None,
            "essayist_db": self.essayist_db or None,
            "force_unfurl": bool(force_unfurl),
            "use_opus": self.use_opus and not bool(literal_text),
            "voice_key": step_voice_key,
            "prompt_version": step_prompt_ver,
            "n_scenes": step_target_scenes,
            "flexible_scenes": flex_scenes_flag,
            "topic_claim_status": "disputed" if _is_job_claim_disputed(ov_step, cur_sc_for_step) else "",
        }
        try:
            async with GLOBAL_WORKER_SEM:
                await self.runner.launch(
                    unit_name=unit_name,
                    step="script",
                    work_dir=wd,
                    request_payload=payload,
                    result_path=res_path,
                    private_network=False,
                    memory_max="768M",
                    runtime_max_sec=420,
                )
        except Exception as exc:
            prev = "script_edit" if job.script_dict() else "choose_format"
            await self._mark_pitch_auto_failed(job_id)
            rolled = await self.st.update_video_job_if_state(
                job_id, ("scripting",), state=prev, unit_name="", error_text=str(exc)[:350]
            )
            if rolled:
                try:
                    sent = await bot.send_message(
                        chat_id,
                        f"⚠️ Не удалось запустить генерацию сценария #{job_id}: {str(exc)[:220]}",
                        reply_markup=_kb_retry_step(job_id, "script"),
                    )
                    await self.st.update_video_job_if_state(job_id, (prev,), card_msg_id=sent.message_id)
                except Exception:
                    pass
            return False

        post_sc_j = await self.st.get_video_job(job_id)
        if not post_sc_j or post_sc_j.state == "cancelled":
            await self.runner.stop(unit_name)
            return False

        _track_task(self._await_script(bot, chat_id, job_id, unit_name, res_path))
        return True

    async def _record_script_llm_cost(self, job: store.VideoJob, res: dict[str, Any]) -> None:
        cost = float(res.get("cost_usd") or 0.0)
        calls = int(res.get("llm_calls") or 0)
        if cost <= 0.0 and calls <= 0:
            return
        try:
            await self.st.record_cost(
                job.channel_id or 0,
                job.user_id,
                bool(res.get("ok")),
                max(1, calls),
                int(res.get("llm_tokens_in") or 0),
                int(res.get("llm_tokens_out") or 0),
                cost_usd=round(cost, 6),
                kind="video_script",
                chars=0,
            )
            if cost > 0.0:
                await self.st.add_video_job_cost(job.id, cost)
        except Exception as cost_exc:
            log.warning("Failed to record script LLM cost for job #%d: %s", job.id, cost_exc)

    async def start_refresh_frames_step(
        self,
        bot: Bot,
        chat_id: int,
        job_id: int,
        *,
        on_claimed: Callable[[], Awaitable[Any]] | None = None,
    ) -> bool:
        """«Обновить старые кадры»: режиссёр заново описывает помеченные кадры, озвучка не меняется.

        До сборки меняются только описания ($0.00). После превью бот сразу рисует эти кадры заново поверх готового голоса.
        """
        async def _notify(txt: str) -> None:
            try:
                await bot.send_message(chat_id, txt)
            except Exception:
                pass

        before = await self.st.get_video_job(job_id)
        frames = _job_stale_frames(before) if before else []
        if not before or not frames:
            await _notify(f"✅ Видео #{job_id}: кадров под прежний текст нет, обновлять нечего.")
            return False
        ok, _att, unit_name, res_path = await self._claim_or_notify(
            job_id, ("script_edit", "preview_ready"), "scripting", "frames", _notify
        )
        if not ok:
            return False
        if on_claimed is not None:
            try:
                await on_claimed()
            except Exception:
                pass
        await _notify(
            f"🖼 Видео #{job_id}: режиссёр заново описывает кадры {_scene_nums(frames)} под новый текст. "
            "Озвучка и остальные кадры не меняются…"
        )
        try:
            async with GLOBAL_WORKER_SEM:
                await self.runner.launch(
                    unit_name=unit_name,
                    step="script",
                    work_dir=res_path.parent,
                    request_payload={
                        "job_id": job_id,
                        "source_text": before.source_text,
                        "media_paths": before.media_paths(),
                        "current_script": before.script_dict(),
                        "initial_script": before.initial_script_dict() or None,
                        "refresh_frames": frames,
                    },
                    result_path=res_path,
                    private_network=False,
                    memory_max="768M",
                    runtime_max_sec=420,
                )
        except Exception as exc:
            await self._undo_refresh_frames(bot, chat_id, before, str(exc))
            return False
        _track_task(self._await_refresh_frames(bot, chat_id, before, unit_name, res_path))
        return True

    async def _await_refresh_frames(
        self, bot: Bot, chat_id: int, before: store.VideoJob, unit_name: str, res_path: Path
    ) -> None:
        job_id = before.id
        try:
            res = await self.runner.wait_result(unit_name, res_path, max_wait_s=450.0)
            job = await self.st.get_video_job(job_id)
            if not job or job.state != "scripting":
                return
            await self._record_script_llm_cost(job, res)
            script = res.get("script")
            done = [int(n) for n in (res.get("refreshed_frames") or [])]
            if not res.get("ok") or not isinstance(script, dict) or not done:
                await self._undo_refresh_frames(bot, chat_id, before, str(res.get("error") or "режиссёр не вернул новых кадров"))
                return
            redraw = before.state == "preview_ready" and (Path(job.work_dir) / "voice_clean_48k.wav").is_file()
            _rev, ov_json = _bump_card_rev_overrides(job, script=script)
            ov = json.loads(ov_json)
            _touch_pitch_auto_on_edit(ov, script)
            if not await self.st.update_video_job_if_state(
                job_id,
                ("scripting",),
                state="preview_ready" if redraw else "script_edit",
                script_json=json.dumps(script, ensure_ascii=False),
                job_overrides_json=json.dumps(ov, ensure_ascii=False),
                unit_name="",
                error_text="",
            ):
                return
            note = f"{_edit_result_note(res.get('edit_changes') or {})} (озвучка не менялась)"
            job = await self.st.get_video_job(job_id) or job
            if redraw:
                await bot.send_message(chat_id, note, parse_mode="HTML")
                if not await self.start_rebuild_scene_step(bot, chat_id, job_id, target_indices=done):
                    await bot.send_message(
                        chat_id,
                        f"⚠️ Видео #{job_id}: описания новые, а перерисовка не началась. Нажми «🔄 Кадры», когда бот освободится.",
                        reply_markup=self._build_revoice_rollback_kb(job_id, job, "preview_ready"),
                    )
                return
            evidence = _load_evidence_media(job)
            sent = await bot.send_message(
                chat_id,
                f"{note}\n\n"
                + _format_script_card(
                    job_id,
                    script,
                    assets_count=len(job.media_paths()),
                    evidence_media=evidence,
                    initial_script=job.initial_script_dict(),
                    job_overrides=ov,
                ),
                parse_mode="HTML",
                reply_markup=_kb_script_edit(job_id, script=script, evidence_media=evidence, job_overrides=ov),
            )
            await self.st.update_video_job_if_state(job_id, ("script_edit",), card_msg_id=sent.message_id)
        except Exception as exc:
            log.exception("_await_refresh_frames failed for job #%d", job_id)
            await self._undo_refresh_frames(bot, chat_id, before, str(exc))

    async def _undo_refresh_frames(self, bot: Bot, chat_id: int, before: store.VideoJob, error: str) -> None:
        """Обновить кадры не вышло: задача возвращается в то состояние, из которого нажали кнопку."""
        if not await self.st.update_video_job_if_state(
            before.id,
            ("scripting",),
            state=before.state,
            unit_name=before.unit_name,
            result_path=before.result_path,
            error_text=error[:350],
        ):
            return
        script = before.script_dict()
        kb = (
            self._build_revoice_rollback_kb(before.id, before, "preview_ready")
            if before.state == "preview_ready"
            else _kb_script_edit(before.id, script=script, evidence_media=_load_evidence_media(before), job_overrides=before.job_overrides())
        )
        try:
            sent = await bot.send_message(
                chat_id,
                f"⚠️ Видео #{before.id}: обновить кадры не вышло ({error[:200]}). Сценарий и кадры остались прежними.",
                reply_markup=kb,
            )
            await self.st.update_video_job_if_state(before.id, (before.state,), card_msg_id=sent.message_id)
        except Exception:
            pass

    async def _await_script(self, bot: Bot, chat_id: int, job_id: int, unit_name: str, res_path: Path) -> None:
        try:
            res = await self.runner.wait_result(unit_name, res_path, max_wait_s=450.0)
            job = await self.st.get_video_job(job_id)
            if not job or job.state != "scripting":
                return
            await self._record_script_llm_cost(job, res)
            if res.get("status") == "needs_source_text":
                unf = res.get("unfurl") or {}
                failed = unf.get("failed_urls") or []
                reason_hint = ""
                if failed and isinstance(failed[0], dict) and failed[0].get("reason"):
                    reason_hint = f"\n<i>Причина: {html.escape(str(failed[0]['reason'])[:140])}</i>"
                err = str(res.get("error") or "Не удалось вытащить текст по ссылке")[:350]
                await self._mark_pitch_auto_failed(job_id)
                if await self.st.update_video_job_if_state(
                    job_id, ("scripting",), state="needs_source_text", unit_name="", error_text=err
                ):
                    sent = await bot.send_message(
                        chat_id,
                        f"🔒 <b>Видео #{job_id}: не удалось вытащить текст по ссылке</b> "
                        f"(пост удалён, закрыт или недоступен). Пришли текст/скриншот ответом "
                        f"на это сообщение — и сразу соберём сценарий.{reason_hint}",
                        parse_mode="HTML",
                        reply_markup=_kb_retry_step(job_id, "script", label="🔄 Повторить"),
                    )
                    await self.st.update_video_job_if_state(
                        job_id, ("needs_source_text",), card_msg_id=sent.message_id
                    )
                return

            if res.get("status") == "edit_unfurl_failed":
                eunf = res.get("edit_unfurl") or {}
                failed = eunf.get("failed_urls") or []
                reason_hint = ""
                if failed and isinstance(failed[0], dict) and failed[0].get("reason"):
                    reason_hint = f"\n<i>Причина: {html.escape(str(failed[0]['reason'])[:140])}</i>"
                err = str(res.get("error") or "Не удалось вытащить текст по ссылке из правки")[:350]
                fallback_state = "script_edit" if job.script_dict() else "choose_format"
                await self._mark_pitch_auto_failed(job_id)
                if await self.st.update_video_job_if_state(
                    job_id, ("scripting",), state=fallback_state, unit_name="", error_text=err
                ):
                    fresh_keep_j = await self.st.get_video_job(job_id) or job
                    cur_sc_keep = fresh_keep_j.script_dict() or {}
                    ev_keep = _load_evidence_media(fresh_keep_j)
                    sent = await bot.send_message(
                        chat_id,
                        f"🔒 <b>Видео #{job_id}: не удалось раскрыть ссылку из правки</b> "
                        f"(пост удалён, закрыт или недоступен). Черновик сохранён — пришли текст поста прямо сообщением.{reason_hint}",
                        parse_mode="HTML",
                        reply_markup=_kb_script_edit(job_id, script=cur_sc_keep, evidence_media=ev_keep, job_overrides=fresh_keep_j.job_overrides())
                        if cur_sc_keep
                        else _kb_retry_step(job_id, "script"),
                    )
                    await self.st.update_video_job_if_state(
                        job_id, (fallback_state,), card_msg_id=sent.message_id
                    )
                return

            if not res.get("ok") or not isinstance(res.get("script"), dict):
                err = str(res.get("error") or "Неизвестная ошибка генерации сценария")[:350]
                fallback_state = "script_edit" if job.script_dict() else "choose_format"
                await self._mark_pitch_auto_failed(job_id)
                if await self.st.update_video_job_if_state(
                    job_id, ("scripting",), state=fallback_state, unit_name="", error_text=err
                ):
                    sent = await bot.send_message(
                        chat_id,
                        f"⚠️ Видео #{job_id}: сбой сценария — {err}",
                        reply_markup=_kb_retry_step(job_id, "script"),
                    )
                    await self.st.update_video_job_if_state(
                        job_id, (fallback_state,), card_msg_id=sent.message_id
                    )
                return

            script = res["script"]
            merged_media = list(job.media_paths())
            auto_assets = [str(p) for p in (res.get("downloaded_assets") or []) if p]
            for ap in auto_assets:
                if len(merged_media) >= MAX_ASSETS_PER_JOB:
                    break
                if ap not in merged_media:
                    merged_media.append(ap)

            ov_sc = job.job_overrides()
            ov_sc["script_profile"] = str(script.get("script_profile") or "hook_first")
            eff_saved_scenes = _resolve_job_target_scenes(job, script)
            actual_saved_beats = len([b for b in (script.get("beats") or []) if isinstance(b, dict)])
            if actual_saved_beats in (4, 5, 6):
                eff_saved_scenes = actual_saved_beats
                if ov_sc.get("pinned_scenes") and str(ov_sc.get("pinned_scenes")) != str(actual_saved_beats):
                    ov_sc["pinned_scenes"] = str(actual_saved_beats)
            script["target_scenes"] = eff_saved_scenes
            ov_sc["target_scenes"] = eff_saved_scenes
            raw_eff_t = str(getattr(job, "theme", "") or script.get("theme") or "").strip().lower()
            eff_sc_theme = raw_eff_t if raw_eff_t in _ACTIVE_NB_THEMES else "cartoon"
            script["theme"] = eff_sc_theme
            if ov_sc.get("voice_key") and not script.get("voice_key"):
                vp_ov = _get_image_backend().get_voice_profile(str(ov_sc["voice_key"]), theme=eff_sc_theme)
                script["voice_key"] = vp_ov["key"]
                script["narrator_gender"] = vp_ov["gender"]
            elif not script.get("voice_key"):
                vp_def = _get_image_backend().get_voice_profile(None, theme=eff_sc_theme)
                script["voice_key"] = vp_def["key"]
                script["narrator_gender"] = vp_def["gender"]
            eff_pver_saved = str(
                script.get("prompt_version")
                or _resolve_job_prompt_version(
                    job_id,
                    existing=str(getattr(job, "prompt_version", "") or ""),
                    n_scenes=eff_saved_scenes,
                )
            ).strip()[:64]
            script["prompt_version"] = eff_pver_saved
            prev_sc_saved = job.script_dict() or {}
            init_sc_saved = job.initial_script_dict() or {} if hasattr(job, "initial_script_dict") else {}
            eff_pb_ver = (
                script.get("playbook_version")
                or prev_sc_saved.get("playbook_version")
                or init_sc_saved.get("playbook_version")
                or ov_sc.get("playbook_version")
            )
            if str(eff_pb_ver or "").isdigit() and int(eff_pb_ver) > 0:
                script["playbook_version"] = int(eff_pb_ver)
                ov_sc["playbook_version"] = str(int(eff_pb_ver))
            eff_claim_saved = str(script.get("topic_claim_status") or ov_sc.get("topic_claim_status") or "confirmed").strip().lower()
            script["topic_claim_status"] = eff_claim_saved
            ov_sc["topic_claim_status"] = eff_claim_saved
            paused_for_disputed = False
            if str(ov_sc.get("__pitch_auto_mode") or "") == "rhythm_yt":
                cur_auto_st = str(ov_sc.get("__pitch_auto_status") or "waiting_script").strip()
                raw_vmin = ov_sc.get("__pitch_auto_veto_min") or DEFAULT_PITCH_AUTO_VETO_MINUTES
                eff_vmin = max(1, int(raw_vmin) if str(raw_vmin).isdigit() else DEFAULT_PITCH_AUTO_VETO_MINUTES)
                if eff_claim_saved == "disputed" and cur_auto_st in ("", "waiting_script", "armed"):
                    ov_sc["__pitch_auto_status"] = "paused_disputed"
                    script["__pitch_auto"] = {
                        "mode": "rhythm_yt",
                        "status": "paused_disputed",
                        "veto_min": eff_vmin,
                    }
                    paused_for_disputed = True
                elif cur_auto_st in ("", "waiting_script"):
                    dl_iso = (datetime.now(timezone.utc) + timedelta(minutes=eff_vmin)).strftime("%Y-%m-%dT%H:%M:%SZ")
                    ov_sc["__pitch_auto_status"] = "armed"
                    ov_sc["__pitch_auto_deadline_utc"] = dl_iso
                    script["__pitch_auto"] = {
                        "mode": "rhythm_yt",
                        "status": "armed",
                        "deadline_utc": dl_iso,
                        "veto_min": eff_vmin,
                    }
                elif cur_auto_st == "armed":
                    # После «Другой угол» / LLM-правки даём минимум 20 свежих минут на чтение нового варианта!
                    _touch_pitch_auto_on_edit(ov_sc, script)
            reset_init_flag = ov_sc.pop("__reset_initial_script", "") == "1"
            serialized_script = json.dumps(script, ensure_ascii=False)
            update_fields: dict[str, Any] = {
                "state": "script_edit",
                "theme": eff_sc_theme,
                "prompt_version": eff_pver_saved,
                "script_json": serialized_script,
                "job_overrides_json": json.dumps(ov_sc, ensure_ascii=False),
                "unit_name": "",
                "error_text": "",
            }
            is_raw_llm_draft = not bool(script.get("author_edited_text")) and str(script.get("source") or "") != "literal" and res.get("edit_changes") is None
            if is_raw_llm_draft and (reset_init_flag or not str(getattr(job, "initial_script_json", "") or "").strip()):
                update_fields["initial_script_json"] = serialized_script
            if merged_media != job.media_paths():
                update_fields["media_json"] = json.dumps(merged_media, ensure_ascii=False)

            if not await self.st.update_video_job_if_state(job_id, ("scripting",), **update_fields):
                return
            if paused_for_disputed:
                await self._notify_pitch_batch_sync(bot, chat_id, ov_sc.get("__pitch_batch_id"))
            unf_meta = res.get("unfurl") if isinstance(res.get("unfurl"), dict) else {}
            unf_summary = str(unf_meta.get("summary") or "") if unf_meta.get("unfurled_count") else ""
            edit_unf_meta = res.get("edit_unfurl") if isinstance(res.get("edit_unfurl"), dict) else {}
            edit_unf_summary = str(edit_unf_meta.get("summary") or "") if edit_unf_meta.get("unfurled_count") else ""
            edit_changes = res.get("edit_changes")
            fresh_sc_job = await self.st.get_video_job(job_id) or job
            ev_s1 = res.get("evidence_media") if isinstance(res.get("evidence_media"), dict) else _load_evidence_media(fresh_sc_job)
            prefix_parts: list[str] = []
            if paused_for_disputed:
                prefix_parts.append(
                    "🛑 <b>Zero-HIL автозалив снят:</b> сюжет помечен как <code>disputed</code> (спорный/опровергнутый) — только ручной запуск."
                )
            if edit_unf_summary:
                prefix_parts.append(f"🔗 Добавил контекст по ссылке: <i>{html.escape(edit_unf_summary[:140])}</i>")
            if isinstance(edit_changes, dict):
                prefix_parts.append(_edit_result_note(edit_changes))
            prefix_blk = ("\n".join(prefix_parts) + "\n\n") if prefix_parts else ""
            sent = await bot.send_message(
                chat_id,
                prefix_blk
                + _format_script_card(
                    job_id,
                    script,
                    assets_count=len(merged_media),
                    unfurl_summary=unf_summary,
                    osint_enriched=bool(res.get("osint_enriched")),
                    evidence_media=ev_s1,
                    initial_script=fresh_sc_job.initial_script_dict() if hasattr(fresh_sc_job, "initial_script_dict") else None,
                    job_overrides=ov_sc,
                ),
                parse_mode="HTML",
                reply_markup=_kb_script_edit(job_id, script=script, evidence_media=ev_s1, job_overrides=ov_sc),
            )
            await self.st.update_video_job_if_state(job_id, ("script_edit",), card_msg_id=sent.message_id)
        except Exception as exc:
            log.exception("_await_script failed for job #%d", job_id)
            await self._mark_pitch_auto_failed(job_id)
            job = await self.st.get_video_job(job_id)
            fb = "script_edit" if (job and job.script_dict()) else "failed"
            await self.st.update_video_job_if_state(
                job_id, ("scripting",), state=fb, unit_name="", error_text=str(exc)[:350]
            )
            try:
                await bot.send_message(
                    chat_id,
                    f"⚠️ Видео #{job_id}: внутренний сбой сценария — {str(exc)[:200]}",
                    reply_markup=_kb_retry_step(job_id, "script"),
                )
            except Exception:
                pass

    async def start_preview_step(self, bot: Bot, chat_id: int, job_id: int) -> bool:
        pre_job_p = await self.st.get_video_job(job_id)
        if pre_job_p is not None and not self._is_superadmin(pre_job_p.user_id):
            pre_sc_p = pre_job_p.script_dict() or {}
            pre_t_p = _norm_theme(getattr(pre_job_p, "theme", "") or pre_sc_p.get("theme") or "cartoon")
            if pre_t_p in _ACTIVE_NB_THEMES:
                nb_cap = _get_tester_daily_nanobanana_cap()
                if nb_cap > 0:
                    beats_p = [b for b in (pre_sc_p.get("beats") or []) if isinstance(b, dict)]
                    total_nb_frames = max(3, min(5 if pre_t_p == "cinema" else 6, len(beats_p) or 4))
                    media_set_p = set(_media_scene_numbers(pre_sc_p))
                    need_nb = max(0, total_nb_frames - len(media_set_p))
                    if bool(pre_sc_p.get("preserve_cached_keyframes")) and pre_job_p.work_dir:
                        preset_p = _get_image_backend().get_style_preset(pre_t_p)
                        kf_dir_p = Path(pre_job_p.work_dir) / preset_p["keyframes_subdir"]
                        cached_on_disk = sum(
                            (kf_dir_p / f"{preset_p['frame_prefix']}_{idx_k:02d}.jpg").is_file()
                            for idx_k in range(1, total_nb_frames + 1)
                            if idx_k not in media_set_p
                        )
                        need_nb = max(0, need_nb - cached_on_disk)
                    usage_p = await self.st.get_tester_daily_usage(pre_job_p.user_id)
                    used_nb = int(usage_p["scenes_used"])
                    if need_nb > 0 and used_nb + need_nb > nb_cap:
                        rem_nb = max(0, nb_cap - used_nb)
                        await bot.send_message(
                            chat_id,
                            f"⏳ Достигнут дневной лимит сцен Nano Banana: использовано <b>{used_nb} из {nb_cap}</b> кадров за сегодня "
                            f"(осталось {rem_nb}, для этого ролика нужно {need_nb}). Лимит обновится после 00:00 UTC.",
                            parse_mode="HTML",
                        )
                        return False

        async def _notify(txt: str) -> None:
            try:
                await bot.send_message(chat_id, txt)
            except Exception:
                pass

        ok, att, unit_name, res_path = await self._claim_or_notify(
            job_id, ("script_edit", "preview_ready", "failed"), "previewing", "pgen", _notify
        )
        if not ok:
            return False

        job = await self.st.get_video_job(job_id)
        assert job is not None
        script = job.script_dict()
        if not script:
            await self._mark_pitch_auto_failed(job_id)
            await self.st.update_video_job_if_state(job_id, ("previewing",), state="choose_format", unit_name="")
            try:
                await bot.send_message(chat_id, f"⚠️ У задачи #{job_id} нет сценария.")
            except Exception:
                pass
            return False
        vo_chk = _extract_script_voiceover(script)
        live = _is_live_tts_enabled()
        if not vo_chk or (live and len(vo_chk.split()) < 4):
            await self._mark_pitch_auto_failed(job_id)
            await self.st.update_video_job_if_state(job_id, ("previewing",), state="script_edit", unit_name="")
            try:
                await bot.send_message(
                    chat_id,
                    f"⚠️ У Видео #{job_id} пустой или слишком короткий текст озвучки ({len(vo_chk.split())} слов) — TTS не запущен ($0.00). Нажми «🔄 Другой угол» или пришли текст озвучки.",
                )
            except Exception:
                pass
            return False

        wd = Path(job.work_dir)
        job_lang = "en" if str(getattr(job, "lang", "") or script.get("lang") or "ru").strip().lower() == "en" else "ru"
        job_theme = _norm_theme(getattr(job, "theme", "") or script.get("theme") or "dark")
        is_nb = job_theme in _ACTIVE_NB_THEMES
        is_story = job_theme == "story"
        live_flux = (
            _is_live_cartoon_fal_enabled()
            if is_nb
            else (False if is_story else (_is_live_flux_enabled() and self.enable_flux))
        )
        sp = script.get("stage_plan") if isinstance(script.get("stage_plan"), dict) else {}
        zone_cnt = max(4, min(5, len(sp.get("zones") or [])))
        est_flux = 0 if is_story else (len(script.get("beats") or []) if is_nb else (zone_cnt if self.enable_flux else 0))
        mq_cnt = len([q for q in (script.get("media_queries") or []) if str(q or "").strip()])
        pgen_voice_key = _resolve_job_voice_key(job, script, theme=job_theme)
        n_nb_kf = max(3, min(6, est_flux or 4))
        n_media_pgen = len(_media_scene_numbers(script)) if is_nb else 0
        n_ai_pgen = max(0, n_nb_kf - n_media_pgen)
        kf_usd_est = n_ai_pgen * 0.0398
        try:
            if is_nb:
                icon, look_name, verb, few_w, many_w = _NB_THEME_TEXT[job_theme]
                media_pgen_tail = f" + {n_media_pgen} медиа источника ($0)" if n_media_pgen else ""
                await bot.send_message(
                    chat_id,
                    f"{icon} Видео #{job_id} (<b>{look_name}</b>): синтезирую <code>{html.escape(pgen_voice_key)} ({html.escape(job.tts_model)})</code>"
                    f"{'' if live else ' [MOCK $0]'} и {verb} {n_ai_pgen} {few_w if n_ai_pgen in (3, 4) else many_w}{media_pgen_tail} 9:16 через <code>Google Nano Banana</code> (~${kf_usd_est:.2f})…",
                    parse_mode="HTML",
                )
            elif is_story:
                await bot.send_message(
                    chat_id,
                    f"🎭 Видео #{job_id} (<b>Сюжет · Opus 2D</b>): синтезирую <code>clone_clean ({html.escape(job.tts_model)})</code>"
                    f"{'' if live else ' [MOCK $0]'} и пишу свободную процедурную 2D-анимацию по словам (<b>$0.00 T2I</b>)…",
                    parse_mode="HTML",
                )
            else:
                if self.enable_flux and est_flux > 0:
                    visual_note = f" + до {est_flux} Flux-сцен"
                elif mq_cnt > 0:
                    visual_note = " + 🖼 реальные фото ($0.00)"
                else:
                    visual_note = " + 🖼 Voyager+Vox ($0.00)"
                await bot.send_message(
                    chat_id,
                    f"🎙 Видео #{job_id}: синтезирую <code>clone_clean ({html.escape(job.tts_model)})</code>"
                    f"{'' if live else ' [MOCK $0]'}{visual_note}, строю живую 2.5D-сцену и контакт-лист 12 кадров…",
                    parse_mode="HTML",
                )
        except Exception as tg_exc:
            log.warning("Telegram progress message failed in start_preview_step #%d: %s", job_id, tg_exc)
        scene_t, scene_r = _resolve_scene_timeouts(is_story=is_story)
        pgen_runtime = _compute_scene_unit_runtime_max("preview-gen", is_story=is_story, timeout_s=scene_t, retry_timeout_s=scene_r)
        payload = {
            "script": script,
            "lang": job_lang,
            "theme": job_theme,
            "media_paths": job.media_paths(),
            "tts_model": job.tts_model or DEFAULT_TTS_MODEL,
            "voice_profile": "clone_clean",
            "voice_key": pgen_voice_key,
            "pad_rel_db": PAD_REL_DB,
            "job_overrides": job.job_overrides(),
            "use_opus": self.use_opus,
            "scene_model": _active_scene_model(job_theme),
            "captions_mode": _active_captions_mode(),
            "clean_hud": _active_clean_hud(),
            "timeout_s": scene_t,
            "retry_timeout_s": scene_r,
            "enable_flux": self.enable_flux,
            "fetch_real_media": (job_theme != "paper"),
            "max_real_media": 2,
            "max_flux_calls": est_flux,
            "overrides_path": str(self.overrides_path) if self.overrides_path else None,
        }
        try:
            launch_kwargs: dict[str, Any] = dict(
                unit_name=unit_name,
                step="preview-gen",
                work_dir=wd,
                request_payload=payload,
                result_path=res_path,
                private_network=False,
                live_tts=live,
                memory_max="768M",
                runtime_max_sec=pgen_runtime,
            )
            if live_flux:
                launch_kwargs["live_flux"] = True
            async with GLOBAL_WORKER_SEM:
                await self.runner.launch(**launch_kwargs)
        except Exception as exc:
            await self._mark_pitch_auto_failed(job_id)
            rolled_prev = await self.st.update_video_job_if_state(
                job_id, ("previewing",), state="script_edit", unit_name="", error_text=str(exc)[:350]
            )
            if rolled_prev:
                try:
                    await bot.send_message(
                        chat_id,
                        f"⚠️ Не удалось запустить preview-gen #{job_id}: {str(exc)[:220]}",
                        reply_markup=_kb_retry_step(job_id, "preview"),
                    )
                except Exception:
                    pass
            return False

        post_prev_j = await self.st.get_video_job(job_id)
        if not post_prev_j or post_prev_j.state == "cancelled":
            await self.runner.stop(unit_name)
            return False

        _track_task(self._await_preview_pipeline(bot, chat_id, job_id, att, unit_name, res_path, stage="pgen"))
        return True

    async def start_rebuild_scene_step(
        self,
        bot: Bot,
        chat_id: int,
        job_id: int,
        *,
        target_indices: list[int] | None = None,
        reroll_all: bool = False,
        theme_switch: bool = False,
        media_toggle: bool = False,
    ) -> bool:
        """Пересобирает визуал (все кадры или поцелево 1 сцену) поверх закэшированной озвучки за `$0.00` TTS.

        `media_toggle` — переключение `Медиа N` / `ИИ N`: готовые кадры берутся с диска, а `target_indices`
        перечисляет только возвращённые ИИ-сцены, которых на диске нет (обычно пусто, `$0.00`).
        """
        async def _notify(txt: str) -> None:
            try:
                await bot.send_message(chat_id, txt)
            except Exception:
                pass

        pre_job = await self.st.get_video_job(job_id)
        if not pre_job:
            await _notify(f"⚠️ Задача #{job_id} не найдена.")
            return False
        pre_wd = Path(pre_job.work_dir) if pre_job.work_dir else self.make_work_dir(job_id)
        if not (pre_wd / "voice_clean_48k.wav").is_file():
            await _notify(
                f"⚠️ У задачи #{job_id} нет закэшированного голоса (`voice_clean_48k.wav`). "
                f"Запусти «🎙 Озвучка + 12 кадров»."
            )
            return False

        pre_t_rb = _norm_theme(getattr(pre_job, "theme", "") or (pre_job.script_dict() or {}).get("theme") or "cartoon")
        pre_tgt = [int(x) for x in (target_indices or []) if int(x) > 0]
        if not self._is_superadmin(pre_job.user_id) and pre_t_rb in _ACTIVE_NB_THEMES:
            nb_cap_rb = _get_tester_daily_nanobanana_cap()
            if nb_cap_rb > 0:
                beats_rb = [b for b in ((pre_job.script_dict() or {}).get("beats") or []) if isinstance(b, dict)]
                full_cnt_rb = max(3, min(5 if pre_t_rb == "cinema" else 6, len(beats_rb) or 4))
                n_cards_rb = len(_media_scene_numbers(pre_job.script_dict()))
                need_nb_rb = len(pre_tgt) if (pre_tgt or media_toggle) else max(0, full_cnt_rb - n_cards_rb)
                usage_rb = await self.st.get_tester_daily_usage(pre_job.user_id)
                used_nb_rb = int(usage_rb["scenes_used"])
                if need_nb_rb > 0 and used_nb_rb + need_nb_rb > nb_cap_rb:
                    rem_nb_rb = max(0, nb_cap_rb - used_nb_rb)
                    hint_rb = (
                        " На готовых кадрах по-прежнему доступна сборка MP4 за $0.00 (Ken Burns)."
                        if pre_job.state == "preview_ready"
                        else ""
                    )
                    await bot.send_message(
                        chat_id,
                        f"⏳ Достигнут дневной лимит сцен Nano Banana: использовано <b>{used_nb_rb} из {nb_cap_rb}</b> кадров за сегодня "
                        f"(осталось {rem_nb_rb}, запрошено {need_nb_rb}).{hint_rb}",
                        parse_mode="HTML",
                    )
                    return False

        ok, att, unit_name, res_path = await self._claim_or_notify(
            job_id,
            ("scene_failed", "preview_ready", "script_edit", "done", "failed"),
            "previewing",
            "rscene",
            _notify,
        )
        if not ok:
            return False

        job = await self.st.get_video_job(job_id)
        assert job is not None
        wd = Path(job.work_dir)
        job_theme = _norm_theme(getattr(job, "theme", "dark") or "dark")
        theme_tag = _theme_badge(job_theme)
        is_nb_rb = job_theme in _ACTIVE_NB_THEMES
        tgt_list = [int(x) for x in (target_indices or []) if int(x) > 0]
        try:
            if is_nb_rb and media_toggle:
                pay_lbl = (
                    f"готового ИИ-кадра сцены {', '.join('#' + str(x) for x in tgt_list)} нет, рисую заново: ~${len(tgt_list) * 0.04:.2f}"
                    if tgt_list
                    else "<b>$0.00</b>, остальные кадры и озвучка не меняются"
                )
                await bot.send_message(
                    chat_id,
                    f"📎 Видео #{job_id} ({theme_tag}): переключаю сцены ({pay_lbl})…",
                    parse_mode="HTML",
                )
            elif is_nb_rb:
                est_rb_usd = (len(tgt_list) if tgt_list else 4) * 0.04
                scope_lbl = (
                    f"только сцену {', '.join('#' + str(x) for x in tgt_list)} (~${est_rb_usd:.2f}"
                    if tgt_list
                    else f"кадры раскадровки (~${est_rb_usd:.2f}"
                )
                await bot.send_message(
                    chat_id,
                    f"🔄 Видео #{job_id} ({theme_tag}): обновляю {scope_lbl} · <b>$0.00 TTS</b>)…",
                    parse_mode="HTML",
                )
            elif job_theme == "three3d":
                await bot.send_message(
                    chat_id,
                    f"🔄 Видео #{job_id} ({theme_tag}): собираю 3D-сцену Three.js + рентген-план "
                    f"(<b>$0.00 TTS</b>, озвучка уже в кэше)…",
                    parse_mode="HTML",
                )
            elif job_theme == "story":
                st_lbl = _active_scene_model("story").capitalize()
                await bot.send_message(
                    chat_id,
                    f"🔄 Видео #{job_id} ({theme_tag}): рисую процедурный 2D-мультфильм через {st_lbl} "
                    f"(<b>$0.00 TTS</b>, озвучка уже в кэше)…",
                    parse_mode="HTML",
                )
            else:
                sc_lbl = _active_scene_model(job_theme).capitalize()
                await bot.send_message(
                    chat_id,
                    f"🔄 Видео #{job_id} ({theme_tag}): пересобираю сцену Canvas v2 через {sc_lbl} "
                    f"(<b>$0.00 TTS</b>, озвучка уже в кэше)…",
                    parse_mode="HTML",
                )
        except Exception as tg_exc:
            log.warning("Telegram progress message failed in start_rebuild_scene_step #%d: %s", job_id, tg_exc)
        is_story_rb = job_theme == "story"
        rb_t, rb_r = _resolve_scene_timeouts(is_story=is_story_rb)
        rb_runtime = _compute_scene_unit_runtime_max("rebuild-scene", is_story=is_story_rb, timeout_s=rb_t, retry_timeout_s=rb_r)
        payload = {
            "theme": job_theme,
            "media_paths": job.media_paths(),
            "pad_rel_db": PAD_REL_DB,
            "use_opus": self.use_opus,
            "scene_model": _active_scene_model(job_theme),
            "captions_mode": _active_captions_mode(),
            "clean_hud": _active_clean_hud(),
            "timeout_s": rb_t,
            "retry_timeout_s": rb_r,
            "reroll_all": bool(reroll_all),
            "theme_switch": bool(theme_switch),
        }
        if tgt_list:
            payload["target_indices"] = tgt_list
        may_draw = bool(tgt_list) or not media_toggle
        if media_toggle:
            payload["media_toggle"] = True
            payload["live_flux"] = may_draw and _is_live_cartoon_fal_enabled()
        try:
            rb_kwargs: dict[str, Any] = dict(
                unit_name=unit_name,
                step="rebuild-scene",
                work_dir=wd,
                request_payload=payload,
                result_path=res_path,
                private_network=False,
                live_tts=False,
                memory_max="768M",
                runtime_max_sec=rb_runtime,
            )
            if is_nb_rb and may_draw and _is_live_cartoon_fal_enabled():
                rb_kwargs["live_flux"] = True
            async with GLOBAL_WORKER_SEM:
                await self.runner.launch(**rb_kwargs)
        except Exception as exc:
            await self._mark_pitch_auto_failed(job_id)
            rolled_rb = await self.st.update_video_job_if_state(
                job_id, ("previewing",), state="scene_failed", unit_name="", error_text=str(exc)[:350]
            )
            if rolled_rb:
                try:
                    sent = await bot.send_message(
                        chat_id,
                        f"⚠️ Не удалось запустить пересборку сцены #{job_id}: {str(exc)[:220]}",
                        reply_markup=_kb_scene_failed(
                            job_id,
                            evidence_media=_load_evidence_media(job),
                            media_scenes=_media_scene_numbers(job.script_dict()),
                        ),
                    )
                    await self.st.update_video_job_if_state(job_id, ("scene_failed",), card_msg_id=sent.message_id)
                except Exception:
                    pass
            return False

        post_rb_j = await self.st.get_video_job(job_id)
        if not post_rb_j or post_rb_j.state == "cancelled":
            await self.runner.stop(unit_name)
            return False

        _track_task(self._await_preview_pipeline(bot, chat_id, job_id, att, unit_name, res_path, stage="rscene"))
        return True

    @staticmethod
    def _format_scene_failure_alert(job_id: int, cur_theme: str, err: str) -> tuple[str, str]:
        """Строит честный заголовок/текст ошибки по реальному движку/этапу + ключ дедупликации параллельных сбоев."""
        cur_t = _norm_theme(cur_theme)
        err_clean = str(err or "Неизвестный сбой сцены").strip()
        err_low = err_clean.lower()
        dedup_sig = re.sub(r"request_id=[^\s):;]+", "request_id=*", err_low)
        dedup_sig = re.sub(r"essvid-\d+-[a-z0-9-]+", "essvid-*", dedup_sig)
        dedup_sig = re.sub(r"\[кадр\w*[^\]]*\]", "[shots]", dedup_sig)[:180]

        is_http_422 = "http 422" in err_low or (
            ("fal.ai" in err_low or "nano banana" in err_low) and ("422" in err_low or "unsafe content" in err_low)
        )
        is_fal_media = is_http_422 or "fal.ai" in err_low or "nano banana" in err_low or (
            cur_t in _ACTIVE_NB_THEMES and "canvas" not in err_low and "preflight" not in err_low
        )
        if is_http_422:
            head = f"⚠️ <b>Видео #{job_id}: Nano Banana / fal.ai отклонил промпт иллюстрации (HTTP 422)</b>"
            tail = (
                "Фильтр контента генератора иллюстраций отклонил описание кадра даже после авто-смягчения. "
                "Озвучка уже сохранена в кэше (<b>$0.00 TTS</b>) — смягчи формулировку сцены («📝 Править текст»), "
                "перерисуй кадры или выбери другой шаблон."
            )
        elif is_fal_media:
            head = f"⚠️ <b>Видео #{job_id}: сбой генерации иллюстраций Nano Banana / fal.ai</b>"
            tail = (
                "Озвучка уже сохранена в кэше — нажми кнопку ниже, чтобы перерисовать кадры "
                "за <b>$0.00 TTS</b>, или выбери другой шаблон."
            )
        elif cur_t == "three3d" and "fal.ai" not in err_low:
            head = f"⚠️ <b>Видео #{job_id}: сбой сборки 3D-сцены Three.js</b>"
            tail = (
                "Озвучка уже сохранена в кэше — нажми кнопку ниже, чтобы пересобрать 3D-сцену "
                "за <b>$0.00 TTS</b>."
            )
        else:
            m_lbl = _active_scene_model(cur_t).capitalize()
            head = f"⚠️ <b>Видео #{job_id}: {html.escape(m_lbl)} не смог собрать сцену Canvas</b>"
            tail = (
                "Молчаливый шаблон отключён. Озвучка уже сохранена в кэше — нажми кнопку ниже, "
                "чтобы пересобрать только сцену за <b>$0.00 TTS</b>."
            )
        msg_html = f"{head}\n<i>{html.escape(err_clean[:280])}</i>\n\n{tail}"
        return msg_html, f"{cur_t}:{dedup_sig}"

    def _should_suppress_duplicate_alert(self, job_id: int, dedup_key: str, *, window_s: float = 15.0) -> bool:
        """Подавляет дублирование одинаковых алертов в Telegram при параллельных кадрах / двойных сбоях в одну секунду."""
        now = time.monotonic()
        stale = [k for k, ts in self._recent_error_alerts.items() if now - ts > 120.0]
        for k in stale:
            self._recent_error_alerts.pop(k, None)
        full_k = (int(job_id), str(dedup_key))
        prev_ts = self._recent_error_alerts.get(full_k)
        if prev_ts is not None and (now - prev_ts) < window_s:
            return True
        self._recent_error_alerts[full_k] = now
        return False

    async def _fail_to_scene_failed(
        self,
        bot: Bot,
        chat_id: int,
        job_id: int,
        err: str,
        *,
        extra_fields: dict[str, Any] | None = None,
    ) -> None:
        await self._mark_pitch_auto_failed(job_id)
        fields: dict[str, Any] = {
            "state": "scene_failed",
            "scene_source": "scene_failed",
            "unit_name": "",
            "error_text": err[:350],
        }
        if extra_fields:
            fields.update({k: v for k, v in extra_fields.items() if v})
        if await self.st.update_video_job_if_state(job_id, ("previewing",), **fields):
            cur_j = await self.st.get_video_job(job_id)
            cur_t = _norm_theme(getattr(cur_j, "theme", "dark") if cur_j else "dark")
            msg_html, dedup_key = self._format_scene_failure_alert(job_id, cur_t, err)
            if self._should_suppress_duplicate_alert(job_id, dedup_key):
                log.info("Видео #%d: подавлен дублирующийся алерт ошибки (%s)", job_id, dedup_key[:80])
                return
            sent = await bot.send_message(
                chat_id,
                msg_html,
                parse_mode="HTML",
                reply_markup=_kb_scene_failed(
                    job_id,
                    evidence_media=_load_evidence_media(cur_j) if cur_j else None,
                    media_scenes=_media_scene_numbers(cur_j.script_dict() if cur_j else None),
                ),
            )
            await self.st.update_video_job_if_state(job_id, ("scene_failed",), card_msg_id=sent.message_id)

    async def _sync_media_fallback(self, job: store.VideoJob, gen_res: dict[str, Any]) -> None:
        """Если медиа источника не загрузилось, воркер оставил ИИ-кадр: снимаем режим `Медиа` и в сценарии задачи."""
        failed = [int(x) for x in (gen_res.get("media_fallback_scenes") or [])]
        script = job.script_dict() or {}
        if not failed or not isinstance(script.get("beats"), list):
            return
        try:
            fixed, _changed = _apply_scene_media_modes(script, [(n, "ai") for n in failed])
        except (IndexError, ValueError) as exc:
            log.warning("Не смог снять режим медиа у #%d: %s", job.id, exc)
            return
        if await self.st.update_video_job_if_state(
            job.id, ("previewing",), script_json=json.dumps(fixed, ensure_ascii=False)
        ):
            _write_job_script(job, fixed)

    async def _await_preview_pipeline(
        self,
        bot: Bot,
        chat_id: int,
        job_id: int,
        att: int,
        unit_name: str,
        res_path: Path,
        *,
        stage: str = "pgen",
        gen_meta: dict[str, Any] | None = None,
    ) -> None:
        try:
            job = await self.st.get_video_job(job_id)
            if not job or job.state != "previewing":
                return
            wd = Path(job.work_dir)
            meta = dict(gen_meta or {})

            if stage in ("pgen", "rscene"):
                is_st_w = _norm_theme(getattr(job, "theme", "dark")) == "story"
                wait_cap = float(_compute_scene_unit_runtime_max("preview-gen" if stage == "pgen" else "rebuild-scene", is_story=is_st_w) + 60)
                gen_res = await self.runner.wait_result(unit_name, res_path, max_wait_s=wait_cap)
                tts_cost = float(gen_res.get("cost_usd") or 0.0)
                tts_chars = int(gen_res.get("tts_chars") or 0)
                if tts_cost > 0 or tts_chars > 0:
                    await self.st.record_cost(
                        job.channel_id or 0,
                        job.user_id,
                        bool(gen_res.get("ok")) or bool(gen_res.get("audio_cached")),
                        0, 0, 0,
                        cost_usd=tts_cost,
                        kind="video_tts",
                        chars=tts_chars,
                    )
                    await self.st.add_video_job_cost(job_id, tts_cost)
                flux_cost = float(gen_res.get("flux_cost_usd") or 0.0)
                flux_calls = int(gen_res.get("flux_calls") or 0)
                flux_ok = int(gen_res.get("flux_ok") or 0)
                if flux_cost > 0 or flux_calls > 0:
                    n_rec = max(1, flux_calls)
                    per_cost = flux_cost / float(n_rec)
                    for fk in range(n_rec):
                        await self.st.record_cost(
                            job.channel_id or 0,
                            job.user_id,
                            fk < flux_ok if flux_calls > 0 else (flux_cost > 0),
                            0, 0, 0,
                            cost_usd=round(per_cost, 6),
                            kind="video_flux",
                            chars=0,
                        )
                    if flux_cost > 0:
                        await self.st.add_video_job_cost(job_id, flux_cost)
                job = await self.st.get_video_job(job_id)
                if not job or job.state != "previewing":
                    return
                if not gen_res.get("ok"):
                    err = str(gen_res.get("error") or f"Сбой {stage}")[:350]
                    has_cached_audio = (
                        gen_res.get("status") == "scene_failed"
                        or bool(gen_res.get("audio_cached"))
                        or stage == "rscene"
                        or (wd / "voice_clean_48k.wav").is_file()
                    )
                    if has_cached_audio:
                        await self._fail_to_scene_failed(
                            bot,
                            chat_id,
                            job_id,
                            err,
                            extra_fields={
                                "tts_path": str(gen_res.get("tts_path") or ""),
                                "align_path": str(gen_res.get("align_path") or ""),
                            },
                        )
                    else:
                        await self._mark_pitch_auto_failed(job_id)
                        if await self.st.update_video_job_if_state(
                            job_id, ("previewing",), state="script_edit", unit_name="", error_text=err
                        ):
                            cur_t_fb = _norm_theme(getattr(job, "theme", "dark"))
                            msg_fb, dedup_fb = self._format_scene_failure_alert(job_id, cur_t_fb, err)
                            if not self._should_suppress_duplicate_alert(job_id, dedup_fb):
                                if "http 422" in err.lower() or "fal.ai" in err.lower() or "nano banana" in err.lower():
                                    await bot.send_message(
                                        chat_id,
                                        msg_fb,
                                        parse_mode="HTML",
                                        reply_markup=_kb_retry_step(job_id, "preview"),
                                    )
                                else:
                                    await bot.send_message(
                                        chat_id,
                                        f"⚠️ Видео #{job_id}: сбой озвучки/сцены — {err}",
                                        reply_markup=_kb_retry_step(job_id, "preview"),
                                    )
                    return

                meta = gen_res
                await self._sync_media_fallback(job, gen_res)
                unit_name = f"essvid-{job_id}-sheet-{att}"
                res_path = wd / f"res_sheet_{att}.json"
                if not await self.st.update_video_job_if_state(
                    job_id,
                    ("previewing",),
                    tts_path=str(gen_res.get("tts_path") or job.tts_path or ""),
                    align_path=str(gen_res.get("align_path") or job.align_path or ""),
                    preview_mp3_path=str(gen_res.get("preview_mp3") or job.preview_mp3_path or ""),
                    scene_source=str(gen_res.get("scene_source") or ""),
                    unit_name=unit_name,
                    result_path=str(res_path),
                ):
                    return
                try:
                    await self.runner.launch(
                        unit_name=unit_name,
                        step="preflight-sheet",
                        work_dir=wd,
                        request_payload={"scene_source": meta.get("scene_source", "sonnet")},
                        result_path=res_path,
                        private_network=True,
                        memory_max="1024M",
                        runtime_max_sec=180,
                    )
                except Exception as exc:
                    await self._fail_to_scene_failed(bot, chat_id, job_id, f"Сбой запуска префлайта: {str(exc)[:220]}")
                    return
                stage = "sheet"

            if stage == "repair":
                rep_res = await self.runner.wait_result(unit_name, res_path, max_wait_s=240.0)
                job = await self.st.get_video_job(job_id)
                if not job or job.state != "previewing":
                    return
                if not rep_res.get("ok") or rep_res.get("status") == "scene_failed":
                    rep_m_lbl = _active_scene_model(getattr(job, "theme", "dark")).capitalize()
                    err = str(rep_res.get("error") or f"Self-repair {rep_m_lbl} не прошёл")[:350]
                    await self._fail_to_scene_failed(bot, chat_id, job_id, err)
                    return
                if rep_res.get("scene_source"):
                    meta["scene_source"] = rep_res["scene_source"]
                if rep_res.get("warning"):
                    meta["warning"] = rep_res["warning"]
                unit_name = f"essvid-{job_id}-sheetr-{att}"
                res_path = wd / f"res_sheetr_{att}.json"
                rep_default_src = f"{_active_scene_model(getattr(job, 'theme', 'dark'))}:repaired"
                if not await self.st.update_video_job_if_state(
                    job_id,
                    ("previewing",),
                    scene_source=str(meta.get("scene_source") or job.scene_source or rep_default_src),
                    unit_name=unit_name,
                    result_path=str(res_path),
                ):
                    return
                await self.runner.launch(
                    unit_name=unit_name,
                    step="preflight-sheet",
                    work_dir=wd,
                    request_payload={"scene_source": meta.get("scene_source", rep_default_src)},
                    result_path=res_path,
                    private_network=True,
                    memory_max="1024M",
                    runtime_max_sec=180,
                )
                stage = "sheet_r"

            repaired_once = (stage == "sheet_r")
            if stage == "vlm":
                vlm_res = await self.runner.wait_result(unit_name, res_path, max_wait_s=130.0)
                vlm_obj = vlm_res.get("vlm") if isinstance(vlm_res.get("vlm"), dict) else {}
                sheet_path = str(wd / "contact_sheet_12.jpg")
                pf_obj = {}
                prev_sheet_res = _try_read_json(wd / f"res_sheet_{att}.json")
                if prev_sheet_res and isinstance(prev_sheet_res.get("preflight"), dict):
                    pf_obj = prev_sheet_res["preflight"]
                verdict = str(vlm_obj.get("verdict") or "SKIPPED").upper()
                vlm_fail_rec = False
                vlm_iss_rec: list[str] = []
                cur_j_rec = await self.st.get_video_job(job_id)
                is_nb_rec = _norm_theme(getattr(cur_j_rec, "theme", "dark")) in _ACTIVE_NB_THEMES
                if verdict == "PASS":
                    meta["vlm_status"] = (
                        f"PASS ({vlm_obj.get('passed_count', 5)}/{vlm_obj.get('total_checks', 5)}, "
                        f"{float(vlm_obj.get('elapsed_s') or 0):.0f}с)"
                    )
                elif verdict == "FAIL":
                    vlm_iss_rec = [str(x) for x in (vlm_obj.get("issues") or []) if x][:4] or ["visual quality check failed"]
                    if is_nb_rec:
                        # Для шаблонов Nano Banana (`cinema`, `cartoon`, `true_crime`) VLM работает как неблокирующая `⚠️ VLM-заметка`!
                        vlm_fail_rec = False
                        meta["vlm_advisory_issues"] = list(vlm_iss_rec)
                        meta["vlm_status"] = f"WARN ({'; '.join(vlm_iss_rec[:2])[:90]})"
                    else:
                        vlm_fail_rec = True
                        meta["vlm_status"] = f"FAIL ({'; '.join(vlm_iss_rec[:2])[:90]})"
                else:
                    meta["vlm_status"] = "SKIPPED"
                ov_rec = cur_j_rec.job_overrides() if cur_j_rec else {}
                ov_rec["__vlm_fail"] = "1" if vlm_fail_rec else "0"
                ov_rec["__vlm_override"] = "0"
                ov_rec["__vlm_issues"] = json.dumps(vlm_iss_rec if vlm_fail_rec else [], ensure_ascii=False)
                ov_rec["captions_mode"] = _active_captions_mode()
                meta["vlm_fail"] = bool(vlm_fail_rec)
                meta["vlm_issues"] = list(vlm_iss_rec)
                if not await self.st.update_video_job_if_state(
                    job_id,
                    ("previewing",),
                    state="preview_ready",
                    sheet_path=sheet_path,
                    job_overrides_json=json.dumps(ov_rec, ensure_ascii=False),
                    unit_name="",
                    error_text="",
                ):
                    return
                await self._deliver_preview_bundle(bot, chat_id, job_id, meta=meta, pf=pf_obj)
                return

            if stage in ("sheet", "sheet_r"):
                pf_res = await self.runner.wait_result(unit_name, res_path, max_wait_s=210.0)
                job = await self.st.get_video_job(job_id)
                if not job or job.state != "previewing":
                    return

                # Ровно 1 автоматический self-repair проход через Opus при ошибке JS / чёрных кадрах / анти-слайд!
                if not pf_res.get("ok") and stage == "sheet":
                    repaired_once = True
                    pf_obj = pf_res.get("preflight") or {}
                    errs = pf_obj.get("errors") or [pf_res.get("error") or "unknown"]
                    err_txt = "; ".join(str(x) for x in errs[:6])
                    log.warning("Видео #%d: preflight failed (%s) -> 1 auto self-repair", job_id, err_txt)
                    await bot.send_message(
                        chat_id,
                        f"🛠 Видео #{job_id}: префлайт поймал ошибку ({html.escape(err_txt[:140])}), делаю 1 авто-починку…",
                        parse_mode="HTML",
                    )

                    rep_unit = f"essvid-{job_id}-repair-{att}"
                    rep_res_p = wd / f"res_repair_{att}.json"
                    if not await self.st.update_video_job_if_state(
                        job_id, ("previewing",), unit_name=rep_unit, result_path=str(rep_res_p)
                    ):
                        return
                    rep_scene_m = _active_scene_model(getattr(job, "theme", "dark"))
                    try:
                        await self.runner.launch(
                            unit_name=rep_unit,
                            step="repair-scene",
                            work_dir=wd,
                            request_payload={
                                "error_report": err_txt,
                                "use_opus": self.use_opus,
                                "scene_model": rep_scene_m,
                            },
                            result_path=rep_res_p,
                            private_network=False,
                            memory_max="768M",
                            runtime_max_sec=300,
                        )
                        rep_res = await self.runner.wait_result(rep_unit, rep_res_p, max_wait_s=320.0)
                    except Exception as exc:
                        rep_res = {"ok": False, "error": str(exc)}

                    # Проверяем отмену между repair и sheetr!
                    job = await self.st.get_video_job(job_id)
                    if not job or job.state != "previewing":
                        return
                    if not rep_res.get("ok") or rep_res.get("status") == "scene_failed":
                        err_rep = str(rep_res.get("error") or f"Self-repair {rep_scene_m.capitalize()} не прошёл ({err_txt[:140]})")[:350]
                        await self._fail_to_scene_failed(bot, chat_id, job_id, err_rep)
                        return
                    if rep_res.get("scene_source"):
                        meta["scene_source"] = rep_res["scene_source"]
                    if rep_res.get("warning"):
                        meta["warning"] = rep_res["warning"]

                    sh2_unit = f"essvid-{job_id}-sheetr-{att}"
                    sh2_res_p = wd / f"res_sheetr_{att}.json"
                    sh2_def_src = f"{rep_scene_m}:repaired"
                    if not await self.st.update_video_job_if_state(
                        job_id,
                        ("previewing",),
                        scene_source=str(meta.get("scene_source") or job.scene_source or sh2_def_src),
                        unit_name=sh2_unit,
                        result_path=str(sh2_res_p),
                    ):
                        return
                    try:
                        await self.runner.launch(
                            unit_name=sh2_unit,
                            step="preflight-sheet",
                            work_dir=wd,
                            request_payload={"scene_source": meta.get("scene_source", sh2_def_src)},
                            result_path=sh2_res_p,
                            private_network=True,
                            memory_max="1024M",
                            runtime_max_sec=180,
                        )
                        pf_res = await self.runner.wait_result(sh2_unit, sh2_res_p, max_wait_s=210.0)
                    except Exception as exc:
                        pf_res = {"ok": False, "error": str(exc)}

                sheet_path = str(pf_res.get("sheet_path") or (wd / "contact_sheet_12.jpg"))
                pf_obj = pf_res.get("preflight") or {}
                if not pf_res.get("ok"):
                    err = "; ".join(str(x) for x in (pf_obj.get("errors") or [pf_res.get("error") or "preflight failed"])[:4])
                    if (wd / "voice_clean_48k.wav").is_file():
                        await self._fail_to_scene_failed(
                            bot,
                            chat_id,
                            job_id,
                            f"Префлайт не пройден даже после self-repair — {err[:240]}",
                        )
                    else:
                        await self._mark_pitch_auto_failed(job_id)
                        if await self.st.update_video_job_if_state(
                            job_id, ("previewing",), state="script_edit", unit_name="", error_text=err[:350]
                        ):
                            await bot.send_message(
                                chat_id,
                                f"⚠️ Видео #{job_id}: префлайт не пройден даже после self-repair — {err[:280]}",
                                reply_markup=_kb_retry_step(job_id, "preview"),
                            )
                    return

                # WP1: Изолированный VLM-критик контакт-листа (для `_ACTIVE_NB_THEMES` без Chromium repair!)
                is_cartoon_prev = (
                    _norm_theme(getattr(job, "theme", "dark")) in _ACTIVE_NB_THEMES
                    or str(meta.get("scene_source") or "").endswith("_nano_banana")
                    or meta.get("scene_source") == "cartoon_flux"
                )
                vlm_final_fail = False
                vlm_final_issues: list[str] = []
                if self.use_opus and self.enable_vlm_qc and Path(sheet_path).is_file():
                    vlm_unit = f"essvid-{job_id}-vlm-{att}"
                    vlm_res_p = wd / f"res_vlm_{att}.json"
                    if await self.st.update_video_job_if_state(
                        job_id, ("previewing",), unit_name=vlm_unit, result_path=str(vlm_res_p)
                    ):
                        try:
                            await self.runner.launch(
                                unit_name=vlm_unit,
                                step="vlm-critique",
                                work_dir=wd,
                                request_payload={"sheet_path": sheet_path},
                                result_path=vlm_res_p,
                                private_network=False,
                                memory_max="512M",
                                runtime_max_sec=110,
                            )
                            vlm_res = await self.runner.wait_result(vlm_unit, vlm_res_p, max_wait_s=130.0)
                        except Exception as exc:
                            log.warning("Видео #%d: VLM QC skipped (%s)", job_id, exc)
                            vlm_res = {"ok": False, "vlm": {"verdict": "SKIPPED", "error": str(exc)[:100]}}
                        job = await self.st.get_video_job(job_id)
                        if not job or job.state != "previewing":
                            return
                        vlm_obj = vlm_res.get("vlm") if isinstance(vlm_res.get("vlm"), dict) else {}
                        verdict = str(vlm_obj.get("verdict") or "").upper()
                        if verdict == "PASS":
                            meta["vlm_status"] = (
                                f"PASS ({vlm_obj.get('passed_count', 5)}/{vlm_obj.get('total_checks', 5)}, "
                                f"{float(vlm_obj.get('elapsed_s') or 0):.0f}с)"
                            )
                        elif verdict == "SKIPPED":
                            meta["vlm_status"] = "SKIPPED"
                        elif verdict == "FAIL":
                            issues = [str(x) for x in (vlm_obj.get("issues") or []) if x]
                            iss_txt = "; ".join(issues[:4]) or "visual quality check failed"
                            if is_cartoon_prev:
                                # Для шаблонов Nano Banana (`cinema`, `cartoon`, `true_crime`) вердикт VLM — неблокирующая `⚠️ VLM-заметка`!
                                vlm_final_fail = False
                                meta["vlm_advisory_issues"] = issues[:4] or [iss_txt]
                                meta["vlm_status"] = f"WARN ({iss_txt[:90]})"
                            elif repaired_once:
                                vlm_final_fail = True
                                vlm_final_issues = issues[:4] or [iss_txt]
                                meta["vlm_status"] = f"FAIL ({iss_txt[:90]})"
                            else:
                                # Максимум 1 целевой repair по замечаниям VLM (с бэкапом, откатом при сбое И повторным VLM-чеком!)
                                await bot.send_message(
                                    chat_id,
                                    f"👁 Видео #{job_id}: VLM-критик нашёл дефекты "
                                    f"(<i>{html.escape(iss_txt[:150])}</i>) — делаю 1 целевую починку…",
                                    parse_mode="HTML",
                                )
                                vrep_unit = f"essvid-{job_id}-repair-{att}v"
                                vrep_res_p = wd / f"res_vlm_repair_{att}.json"
                                if not await self.st.update_video_job_if_state(
                                    job_id, ("previewing",), unit_name=vrep_unit, result_path=str(vrep_res_p)
                                ):
                                    return
                                rep_ok = False
                                try:
                                    await self.runner.launch(
                                        unit_name=vrep_unit,
                                        step="repair-scene",
                                        work_dir=wd,
                                        request_payload={
                                            "error_report": f"VLM contact sheet QC failed:\n{iss_txt}",
                                            "use_opus": self.use_opus,
                                            "scene_model": _active_scene_model(getattr(job, "theme", "dark")),
                                            "backup_pre_vlm": True,
                                        },
                                        result_path=vrep_res_p,
                                        private_network=False,
                                        memory_max="768M",
                                        runtime_max_sec=240,
                                    )
                                    vrep_res = await self.runner.wait_result(vrep_unit, vrep_res_p, max_wait_s=260.0)
                                    rep_ok = bool(vrep_res.get("ok"))
                                except Exception as exc:
                                    log.warning("Видео #%d: VLM repair error (%s)", job_id, exc)
                                    vrep_res = {}
                                    rep_ok = False

                                job = await self.st.get_video_job(job_id)
                                if not job or job.state != "previewing":
                                    return
                                new_pf_ok = False
                                vlm_sheet_tmp = wd / f"contact_sheet_vlm_try_{att}.jpg"
                                vrep_src = str(vrep_res.get("scene_source") or f"{_active_scene_model(getattr(job, 'theme', 'dark'))}:vlm_repaired")
                                if rep_ok:
                                    vsh_unit = f"essvid-{job_id}-sheetr-{att}v"
                                    vsh_res_p = wd / f"res_sheet_vlm_{att}.json"
                                    if await self.st.update_video_job_if_state(
                                        job_id, ("previewing",), unit_name=vsh_unit, result_path=str(vsh_res_p)
                                    ):
                                        try:
                                            await self.runner.launch(
                                                unit_name=vsh_unit,
                                                step="preflight-sheet",
                                                work_dir=wd,
                                                request_payload={
                                                    "scene_source": vrep_src,
                                                    "out_image": str(vlm_sheet_tmp),
                                                },
                                                result_path=vsh_res_p,
                                                private_network=True,
                                                memory_max="1024M",
                                                runtime_max_sec=180,
                                            )
                                            vpf_res = await self.runner.wait_result(vsh_unit, vsh_res_p, max_wait_s=210.0)
                                            if vpf_res.get("ok"):
                                                new_pf_ok = True
                                                pf_obj = vpf_res.get("preflight") or pf_obj
                                                final_sheet = wd / "contact_sheet_12.jpg"
                                                if vlm_sheet_tmp.is_file():
                                                    vlm_sheet_tmp.replace(final_sheet)
                                                    sheet_path = str(final_sheet)
                                                else:
                                                    sheet_path = str(vpf_res.get("sheet_path") or sheet_path)
                                                meta["scene_source"] = vrep_src
                                                await self.st.update_video_job_if_state(
                                                    job_id, ("previewing",), scene_source=vrep_src
                                                )
                                                # WP1: Повторная проверка критика после починки!
                                                vlm2_unit = f"essvid-{job_id}-vlm2-{att}"
                                                vlm2_res_p = wd / f"res_vlm2_{att}.json"
                                                try:
                                                    await self.runner.launch(
                                                        unit_name=vlm2_unit,
                                                        step="vlm-critique",
                                                        work_dir=wd,
                                                        request_payload={"sheet_path": sheet_path},
                                                        result_path=vlm2_res_p,
                                                        private_network=False,
                                                        memory_max="512M",
                                                        runtime_max_sec=110,
                                                    )
                                                    vlm2_res = await self.runner.wait_result(vlm2_unit, vlm2_res_p, max_wait_s=130.0)
                                                    v2_obj = vlm2_res.get("vlm") if isinstance(vlm2_res.get("vlm"), dict) else {}
                                                    v2_ver = str(v2_obj.get("verdict") or "").upper()
                                                    if v2_ver == "FAIL":
                                                        v2_iss = [str(x) for x in (v2_obj.get("issues") or []) if x] or issues
                                                        vlm_final_fail = True
                                                        vlm_final_issues = v2_iss[:4]
                                                        meta["vlm_status"] = f"FAIL (после починки: {'; '.join(v2_iss[:3])[:75]})"
                                                    elif v2_ver == "PASS":
                                                        vlm_final_fail = False
                                                        meta["vlm_status"] = f"REPAIRED -> PASS ({v2_obj.get('passed_count', 5)}/{v2_obj.get('total_checks', 5)})"
                                                    else:
                                                        meta["vlm_status"] = f"REPAIRED (исправлено: {iss_txt[:75]})"
                                                except Exception as exc2:
                                                    log.warning("Видео #%d: post-repair VLM check skipped (%s)", job_id, exc2)
                                                    meta["vlm_status"] = f"REPAIRED (исправлено: {iss_txt[:75]})"
                                        except Exception as exc:
                                            log.warning("Видео #%d: VLM re-sheet failed (%s)", job_id, exc)
                                if not new_pf_ok:
                                    # Удаляем временный лист неудачного VLM-репейра, сохраняя исходный чистый contact_sheet_12.jpg!
                                    try:
                                        vlm_sheet_tmp.unlink(missing_ok=True)
                                    except OSError:
                                        pass
                                    # Безопасный откат к рабочей сцене до VLM-репейра (без silent fallback!)
                                    bak_js = wd / "world.pre_vlm_repair.js"
                                    if bak_js.is_file():
                                        try:
                                            rev_unit = f"essvid-{job_id}-revert-{att}"
                                            rev_res_p = wd / f"res_revert_{att}.json"
                                            await self.runner.launch(
                                                unit_name=rev_unit,
                                                step="repair-scene",
                                                work_dir=wd,
                                                request_payload={"revert_pre_vlm": True},
                                                result_path=rev_res_p,
                                                private_network=False,
                                                memory_max="256M",
                                                runtime_max_sec=45,
                                            )
                                            await self.runner.wait_result(rev_unit, rev_res_p, max_wait_s=60.0)
                                        except Exception as exc:
                                            log.warning("Видео #%d: revert pre-VLM failed (%s)", job_id, exc)
                                    vlm_final_fail = True
                                    vlm_final_issues = issues[:4] or [iss_txt]
                                    meta["vlm_status"] = f"FAIL (откат, {iss_txt[:70]})"

                # Сохраняем флаг `vlm_fail` / `vlm_override` и параметры рендера в `job_overrides_json`
                cur_j_ov = await self.st.get_video_job(job_id)
                ov_map = cur_j_ov.job_overrides() if cur_j_ov else {}
                ov_map["__vlm_fail"] = "1" if vlm_final_fail else "0"
                ov_map["__vlm_override"] = "0"
                ov_map["__vlm_issues"] = json.dumps(vlm_final_issues, ensure_ascii=False)
                ov_map["captions_mode"] = _active_captions_mode()
                meta["vlm_fail"] = bool(vlm_final_fail)
                meta["vlm_issues"] = list(vlm_final_issues)

                if not await self.st.update_video_job_if_state(
                    job_id,
                    ("previewing",),
                    state="preview_ready",
                    sheet_path=sheet_path,
                    job_overrides_json=json.dumps(ov_map, ensure_ascii=False),
                    unit_name="",
                    error_text="",
                ):
                    return
                await self._deliver_preview_bundle(bot, chat_id, job_id, meta=meta, pf=pf_obj)
        except Exception as exc:
            log.exception("_await_preview_pipeline failed for job #%d", job_id)
            await self._mark_pitch_auto_failed(job_id)
            cur_job = await self.st.get_video_job(job_id)
            has_audio = bool(cur_job and cur_job.work_dir and (Path(cur_job.work_dir) / "voice_clean_48k.wav").is_file())
            if has_audio:
                try:
                    await self._fail_to_scene_failed(bot, chat_id, job_id, f"Внутренний сбой превью — {str(exc)[:200]}")
                    return
                except Exception:
                    pass
            await self.st.update_video_job_if_state(
                job_id, ("previewing",), state="script_edit", unit_name="", error_text=str(exc)[:350]
            )
            try:
                await bot.send_message(
                    chat_id,
                    f"⚠️ Видео #{job_id}: внутренний сбой превью — {str(exc)[:200]}",
                    reply_markup=_kb_retry_step(job_id, "preview"),
                )
            except Exception:
                pass
            return

        # Автопродолжение вызываем ВНЕ try/except превью (M5), чтобы сбой Telegram не откатывал готовое превью
        try:
            await self._continue_pitch_auto_after_preview(bot, chat_id, job_id)
        except Exception as auto_prev_exc:
            log.warning("_continue_pitch_auto_after_preview error for #%d: %s", job_id, auto_prev_exc)

    async def _deliver_preview_bundle(
        self,
        bot: Bot,
        chat_id: int,
        job_id: int,
        *,
        meta: dict[str, Any],
        pf: dict[str, Any],
    ) -> None:
        job = await self.st.get_video_job(job_id)
        if not job:
            return
        mp3_p = Path(job.preview_mp3_path) if job.preview_mp3_path else Path(job.work_dir) / "preview_audio.mp3"
        sheet_p = Path(job.sheet_path) if job.sheet_path else Path(job.work_dir) / "contact_sheet_12.jpg"

        dur_s = float(meta.get("duration_s") or 0.0)
        acutes = int(meta.get("acutes_count") or 0)
        trim_s = float(meta.get("trim_start_s") or 0.0)
        src_lbl = str(meta.get("scene_source") or job.scene_source or _active_scene_model(getattr(job, "theme", "dark")))
        cost_s = f"${job.cost_usd:.4f}"
        loud = meta.get("loudness") or {}
        lufs_s = (
            f"{loud.get('measured_lufs', '-14.0')} LUFS / LRA {loud.get('measured_lra', '?')} / TP {loud.get('measured_true_peak_dbfs', '-1.5')} dBFS"
            if loud else "-14 LUFS"
        )
        mads = [float(x.get("mad", 0.0)) for x in (pf.get("beat_mad") or [])]
        mad_s = f"MAD {min(mads):.1f}–{max(mads):.1f}" if mads else "MAD ok"
        cam_tel = pf.get("camera_telemetry") if isinstance(pf.get("camera_telemetry"), dict) else {}
        cam_s = (
            f" · 🎥 {cam_tel['min_zoom']}–{cam_tel['max_zoom']}×"
            if cam_tel.get("min_zoom") and cam_tel.get("max_zoom") else ""
        )
        flux_gen = int(meta.get("flux_generated") or 0)
        ev_cnt = int(meta.get("evidence_count") or 0)
        rm_cnt = int(meta.get("real_media_count") or 0)
        plate_parts: list[str] = []
        if ev_cnt > 0:
            plate_parts.append(f"🖼 {ev_cnt}")
        if rm_cnt > 0:
            srcs = [str(s).upper() for s in (meta.get("real_media_sources") or []) if s]
            src_s = f" ({'/'.join(dict.fromkeys(srcs))})" if srcs else ""
            plate_parts.append(f"📷 архив {rm_cnt}{src_s}")
        if flux_gen > 0:
            plate_parts.append(f"🎨 Flux {flux_gen}")
        plates_s = f" · {' / '.join(plate_parts)}" if plate_parts else ""
        vlm_s = f"\n👁 VLM QC: <code>{html.escape(str(meta['vlm_status'])[:95])}</code>" if meta.get("vlm_status") else ""

        is_scene_rebuild = str(meta.get("step") or "") == "rebuild-scene"
        active_vk_prev = _resolve_job_voice_key(job)
        if mp3_p.is_file() and not is_scene_rebuild:
            await bot.send_audio(
                chat_id,
                audio=FSInputFile(str(mp3_p)),
                title=f"Превью видео #{job_id} (голос + пад + SFX)",
                performer=f"{active_vk_prev} · {job.tts_model}",
                caption=f"🎙 Аудио-превью #{job_id} · {dur_s:.1f}с · {lufs_s} · trim -{trim_s:.2f}с · ударений: {acutes}",
            )

        notes: list[str] = []
        sc_meta = meta.get("scene_meta") if isinstance(meta.get("scene_meta"), dict) else {}
        if bool(meta.get("used_compact_fallback")) or ":compact" in src_lbl:
            pt = int(sc_meta.get("primary_timeout_s") or 240)
            pm = str(sc_meta.get("model") or src_lbl.split(":")[0] or "модель")
            notes.append(f"⚠️ Упрощённая сцена (<code>compact</code>): основная модель <code>{html.escape(pm)}</code> не уложилась в {pt}с")
        if meta.get("warning") and not (bool(meta.get("used_compact_fallback")) and "Упрощённая сцена" in str(meta.get("warning"))):
            notes.append(f"⚠️ {html.escape(str(meta['warning'])[:180])}")
        vlm_blocked_now, vlm_issues_now = _vlm_gate_state(job)
        if vlm_blocked_now or bool(meta.get("vlm_fail")):
            vlm_blocked_now = True
            iss_preview = "; ".join(vlm_issues_now[:3]) if vlm_issues_now else str(meta.get("vlm_status") or "FAIL")
            notes.append(f"🔴 <b>VLM FAIL</b> (рендер заблокирован до пересборки или явного подтверждения): {html.escape(iss_preview[:150])}")
        elif str(meta.get("vlm_status") or "").startswith("WARN"):
            adv_list = [str(x).strip() for x in (meta.get("vlm_advisory_issues") or []) if str(x).strip()]
            adv_s = "; ".join(adv_list[:2])[:150] if adv_list else str(meta.get("vlm_status"))[4:].strip(" ()")[:150]
            notes.append(
                f"⚠️ <b>VLM-заметка</b> (не блокирует рендер): {html.escape(adv_s)}"
                if adv_s
                else "⚠️ <b>VLM-заметка</b>: проверь кадры или поправь сцену («Сцена N: …»)"
            )
        if meta.get("media_fallback_scenes"):
            fb_nums = ", ".join(f"#{x}" for x in meta["media_fallback_scenes"])
            notes.append(
                f"⚠️ Сцена {fb_nums}: оставлен ИИ-кадр, медиа источника недоступно "
                f"({html.escape(str(meta.get('media_error') or 'нет файла')[:110])})"
            )
        if pf.get("warnings"):
            notes.append("ℹ️ " + html.escape(", ".join(str(w) for w in pf["warnings"][:3])))
        init_sc_prev = job.initial_script_dict() if hasattr(job, "initial_script_dict") else None
        stale_prev_nums = _detect_stale_frames_safe(job.script_dict() or {}, initial_script=init_sc_prev)
        if stale_prev_nums:
            notes.append(
                f"⚠️ <b>Старые кадры ({_scene_nums(stale_prev_nums)}):</b> нарисованы под прежний текст строки — нажми «Обновить старые кадры» или напиши <code>Кадр {stale_prev_nums[0]}: ...</code>"
            )
        note_blk = ("\n" + "\n".join(notes)) if notes else ""

        job_theme_cur = _norm_theme(getattr(job, "theme", "dark"))
        is_nb_cur = job_theme_cur in _ACTIVE_NB_THEMES
        allow_i2v_cur = self._allow_paid_i2v_for_user(job.user_id)
        plan_sum_cur = _load_job_motion_plan_summary(job) if is_nb_cur else {}
        c_shots = int(meta.get("cartoon_shots") or pf.get("cartoon_shots") or plan_sum_cur.get("n_shots") or 4)
        veo_est = float(
            plan_sum_cur.get("full_uncached_cost_usd")
            or meta.get("veo_est_cost_usd")
            or pf.get("veo_est_cost_usd")
            or _default_full_i2v_est_cost_usd(c_shots)
        )
        rhythm_est = float(
            plan_sum_cur.get("rhythm_uncached_cost_usd")
            or meta.get("rhythm_est_cost_usd")
            or pf.get("rhythm_est_cost_usd")
            or _default_rhythm_est_cost_usd(c_shots)
        )
        n_cards_cur = int(plan_sum_cur.get("n_cards") or 0)
        rhythm_k = len(plan_sum_cur.get("rhythm_indices") or _compute_preset_indices_local(c_shots, "rhythm"))
        anim14_est = float(meta.get("anim14_est_cost_usd") or pf.get("anim14_est_cost_usd") or rhythm_est)
        anim14_partial = bool(meta.get("anim14_partial_kb_indices"))

        cur_rev = _get_card_rev(job)
        theme_lbl_cur = _theme_badge(job_theme_cur)
        sd_prev_doc = _try_read_json(Path(job.work_dir) / "story_data.json") if job.work_dir else None
        prev_rhy_idxs = list(plan_sum_cur.get("rhythm_indices") or _compute_preset_indices_local(c_shots, "rhythm"))
        prev_anim_icons = set(prev_rhy_idxs) if (is_nb_cur and allow_i2v_cur) else set()
        prev_scene_lines = _build_scene_voiceover_breakdown(
            job.script_dict() or {},
            story_data=sd_prev_doc,
            animated_indices=prev_anim_icons,
            show_mode_icons=is_nb_cur,
            actual_timings=True,
            initial_script=init_sc_prev,
        )
        prev_breakdown_block = "\n".join(prev_scene_lines)
        prev_edit_hint = (
            "<i>Текст ($0 кадры): <code>Сцена 1: ...</code> · Кадр (~$0.04): <code>Кадр 2: ...</code> · Ударение: <code>винЯт</code></i>"
        )
        evidence_cur = _load_evidence_media(job) if is_nb_cur else None
        evidence_line = ""
        if evidence_cur:
            card_nums = _media_scene_numbers(job.script_dict())
            in_use = f" · стоит в сцене {', '.join('#' + str(x) for x in card_nums)}" if card_nums else ""
            evidence_line = f"\n📎 Есть медиа источника: {_format_evidence_label(evidence_cur)}{in_use}"
            prev_edit_hint += (
                "\n<i>📎 В сцену 2 ($0.00): <code>Медиа 2</code> · вернуть ИИ-кадр: <code>ИИ 2</code></i>"
            )
        if is_nb_cur:
            head_em = _NB_THEME_TEXT[job_theme_cur][0]
            i2v_cap_line = (
                f"\n• I2V: все {c_shots - n_cards_cur}/{c_shots} (<b>+${veo_est:.2f}</b>) · ритм {rhythm_k}/{c_shots} (<b>+${rhythm_est:.2f}</b>)"
                if allow_i2v_cur
                else ""
            )
            header_prev_html = (
                f"{head_em} <b>Раскадровка #{job_id} · {theme_lbl_cur} · Шаг 2/3 — Превью готово</b>\n"
                f"• Кадров: <b>{c_shots}</b> ({dur_s:.1f}с) · Расход: <b>{cost_s}</b> · Статика: <b>$0.00</b>"
                f"{i2v_cap_line}{evidence_line}{note_blk}"
            )
        else:
            header_prev_html = (
                f"🖼 <b>Видео #{job_id} · {theme_lbl_cur} · Шаг 2/3 — Превью готово</b>\n"
                f"Сцена: <code>{html.escape(src_lbl)}</code> · maxSubs={pf.get('max_subs', 1)} · {mad_s}{cam_s}{plates_s}{vlm_s}\n"
                f"Расход: <b>{cost_s}</b>{note_blk}"
            )
        full_prev_caption = (
            f"{header_prev_html}\n\n{prev_breakdown_block}\n\n{prev_edit_hint}"
            if prev_breakdown_block
            else f"{header_prev_html}\n\n{prev_edit_hint}"
        )
        need_prev_overflow = bool(prev_breakdown_block) and not _fits_telegram_html_caption(full_prev_caption)
        if need_prev_overflow:
            caption = (
                f"{header_prev_html}\n\n"
                f"<i>📋 Полная посценовая раскладка (1..{len(prev_scene_lines)}) — в сообщении ниже 👇</i>\n"
                f"{prev_edit_hint}"
            )
            if not _fits_telegram_html_caption(caption):
                # Подсказка по командам есть и в сообщении с раскладкой: обрезать HTML посередине нельзя
                caption = f"{header_prev_html}\n\n<i>📋 Раскладка и команды правки — в сообщении ниже 👇</i>"
        else:
            caption = full_prev_caption

        kb_prev_out = _kb_preview_ready(
            job_id,
            theme=job_theme_cur,
            veo_est_cost_usd=veo_est,
            rhythm_est_cost_usd=rhythm_est,
            anim14_est_cost_usd=anim14_est,
            anim14_partial=anim14_partial,
            n_shots=c_shots,
            rhythm_count=rhythm_k,
            vlm_fail=vlm_blocked_now,
            rev=cur_rev,
            allow_paid_i2v=allow_i2v_cur,
            voice_key=active_vk_prev,
            n_cards=n_cards_cur,
            evidence_media=evidence_cur,
            media_scenes=_media_scene_numbers(job.script_dict()),
            stale_scenes=stale_prev_nums,
        )
        if sheet_p.is_file():
            sent = await bot.send_photo(
                chat_id,
                photo=FSInputFile(str(sheet_p)),
                caption=caption,
                parse_mode="HTML",
                reply_markup=kb_prev_out,
            )
        else:
            sent = await bot.send_message(
                chat_id,
                caption if not need_prev_overflow else full_prev_caption[:4080],
                parse_mode="HTML",
                reply_markup=kb_prev_out,
            )
            need_prev_overflow = False
        await self.st.update_video_job(job_id, card_msg_id=sent.message_id)
        if need_prev_overflow:
            fresh_j_ov = await self.st.get_video_job(job_id) or job
            overflow_prev_html = (
                f"📋 <b>Посценовая раскладка #{job_id} ({theme_lbl_cur} · {dur_s:.1f}с):</b>\n\n"
                f"{prev_breakdown_block}\n\n{prev_edit_hint}"
            )
            await _upsert_overflow_breakdown_message(
                bot,
                self.st,
                fresh_j_ov,
                chat_id,
                overflow_prev_html,
                override_key="__preview_breakdown_msg_id",
                force_new_below_media=True,
            )

    async def start_revoice_step(
        self,
        bot: Bot,
        chat_id: int,
        job_id: int,
        *,
        stress_spec: str,
        clean_word: str,
        stressed_word: str,
    ) -> bool:
        async def _notify(txt: str) -> None:
            await bot.send_message(chat_id, txt)

        ok, att, unit_name, res_path = await self._claim_or_notify(
            job_id, ("preview_ready",), "revoicing", "revoice", _notify
        )
        if not ok:
            return False

        job = await self.st.get_video_job(job_id)
        assert job is not None
        wd = Path(job.work_dir)
        live = _is_live_tts_enabled()
        await bot.send_message(
            chat_id,
            f"🔤 Видео #{job_id}: применяю ударение <code>{html.escape(clean_word)} → {html.escape(stressed_word)}</code> "
            f"и пересобираю только звук с time-warp{'' if live else ' [MOCK $0]'}…",
            parse_mode="HTML",
        )
        payload = {
            "stress_spec": stress_spec,
            "tts_model": job.tts_model or DEFAULT_TTS_MODEL,
            "voice_key": _resolve_job_voice_key(job),
            "voice_profile": "clone_clean",
            "pad_rel_db": PAD_REL_DB,
            "job_overrides": job.job_overrides(),
            "overrides_path": str(self.overrides_path) if self.overrides_path else None,
        }
        try:
            async with GLOBAL_WORKER_SEM:
                await self.runner.launch(
                    unit_name=unit_name,
                    step="revoice",
                    work_dir=wd,
                    request_payload=payload,
                    result_path=res_path,
                    private_network=False,
                    live_tts=live,
                    memory_max="768M",
                    runtime_max_sec=180,
                )
        except Exception as exc:
            await self.st.update_video_job(job_id, state="preview_ready", unit_name="", error_text=str(exc)[:350])
            await bot.send_message(chat_id, f"⚠️ Видео #{job_id}: не удалось запустить revoice — {exc}")
            return False

        _track_task(self._await_revoice(bot, chat_id, job_id, unit_name, res_path))
        return True

    async def start_reroll_voice_step(
        self,
        bot: Bot,
        chat_id: int,
        job_id: int,
        *,
        seed: int | None = None,
    ) -> bool:
        """Синтезирует новый дубль голоса с другим `seed` + time-warp (БЕЗ перезапуска Opus)."""
        pre_rv_job = await self.st.get_video_job(job_id)
        if pre_rv_job is not None and not self._is_superadmin(pre_rv_job.user_id):
            ov_rv_chk = pre_rv_job.job_overrides()
            used_rv = int(ov_rv_chk.get("__reroll_count") or "0") if str(ov_rv_chk.get("__reroll_count") or "0").isdigit() else 0
            if used_rv >= MAX_TESTER_VOICE_REROLLS_PER_JOB:
                await bot.send_message(
                    chat_id,
                    f"⏳ Достигнут лимит дублей озвучки для одного тестового ролика ({MAX_TESTER_VOICE_REROLLS_PER_JOB}/{MAX_TESTER_VOICE_REROLLS_PER_JOB}).",
                )
                return False

        async def _notify(txt: str) -> None:
            await bot.send_message(chat_id, txt)

        ok, att, unit_name, res_path = await self._claim_or_notify(
            job_id, ("preview_ready",), "revoicing", "revoice", _notify
        )
        if not ok:
            return False

        job = await self.st.get_video_job(job_id)
        assert job is not None
        if not self._is_superadmin(job.user_id):
            ov_rv_inc = job.job_overrides()
            cur_rv_i = int(ov_rv_inc.get("__reroll_count") or "0") if str(ov_rv_inc.get("__reroll_count") or "0").isdigit() else 0
            ov_rv_inc["__reroll_count"] = str(cur_rv_i + 1)
            await self.st.update_video_job(job_id, job_overrides_json=json.dumps(ov_rv_inc, ensure_ascii=False))
            job = await self.st.get_video_job(job_id) or job
        wd = Path(job.work_dir)
        live = _is_live_tts_enabled()
        picked_seed = int(seed) if seed is not None else random.SystemRandom().randint(1, 2_147_483_647)
        await bot.send_message(
            chat_id,
            f"🎲 Видео #{job_id}: пишу другой дубль голоса (<code>seed={picked_seed}</code>) "
            f"и подгоняю тайминг через time-warp без пересборки сцены{'' if live else ' [MOCK $0]'}…",
            parse_mode="HTML",
        )
        payload = {
            "stress_spec": "",
            "seed": picked_seed,
            "tts_model": job.tts_model or DEFAULT_TTS_MODEL,
            "voice_key": _resolve_job_voice_key(job),
            "voice_profile": "clone_clean",
            "pad_rel_db": PAD_REL_DB,
            "job_overrides": job.job_overrides(),
            "overrides_path": str(self.overrides_path) if self.overrides_path else None,
        }
        try:
            async with GLOBAL_WORKER_SEM:
                await self.runner.launch(
                    unit_name=unit_name,
                    step="revoice",
                    work_dir=wd,
                    request_payload=payload,
                    result_path=res_path,
                    private_network=False,
                    live_tts=live,
                    memory_max="768M",
                    runtime_max_sec=180,
                )
        except Exception as exc:
            await self.st.update_video_job(job_id, state="preview_ready", unit_name="", error_text=str(exc)[:350])
            await bot.send_message(chat_id, f"⚠️ Видео #{job_id}: не удалось запустить новый дубль — {exc}")
            return False

        _track_task(self._await_revoice(bot, chat_id, job_id, unit_name, res_path))
        return True

    def _infer_previous_render_animation(self, job: store.VideoJob) -> tuple[bool, list[int]]:
        """Определяет `(no_veo, animate_scenes)` готового MP4, чтобы пересобрать его с новым голосом за $0.00 I2V из кэша."""
        wd = Path(job.work_dir) if job.work_dir else None
        cur_mp4 = str(getattr(job, "mp4_path", "") or "").strip()
        if wd is not None and (wd / "story_data.json").is_file():
            sd = _try_read_json(wd / "story_data.json") or {}
            cplan = sd.get("cartoon_plan") if isinstance(sd.get("cartoon_plan"), dict) else {}
            shots = [s for s in (cplan.get("shots") or []) if isinstance(s, dict)]
            last_mode = str(cplan.get("last_render_mode") or "").strip()
            if last_mode.startswith("anim:"):
                idxs = sorted({int(x) for x in last_mode.split(":", 1)[1].split(",") if x.strip().isdigit() and int(x) > 0})
                if idxs:
                    return False, idxs
                return True, []
            if last_mode == "veo" and shots:
                return False, [int(s.get("index") or (i + 1)) for i, s in enumerate(shots)]
            if last_mode in ("noveo", "no_veo", "static", "none"):
                return True, []
            if cur_mp4 and not cur_mp4.endswith("_noveo.mp4") and shots:
                if "_rhythm" in Path(cur_mp4).name:
                    return False, _compute_preset_indices_local(len(shots), "rhythm")
                if "_anim14" in Path(cur_mp4).name:
                    return False, sorted({1, len(shots)})
                if (wd / "veo_clips").is_dir() and any((wd / "veo_clips").glob("*.mp4")):
                    return False, [int(s.get("index") or (i + 1)) for i, s in enumerate(shots)]
        return True, []

    def _build_revoice_rollback_kb(self, job_id: int, job: Any, rollback_state: str) -> InlineKeyboardMarkup:
        cur_vk = _resolve_job_voice_key(job)
        rev_rb = _get_card_rev(job)
        if rollback_state == "done":
            has_en_rb = bool(job.work_dir and (Path(job.work_dir) / "final_en.mp4").is_file())
            no_veo_rb, anim_rb = self._infer_previous_render_animation(job)
            already_rb = set() if no_veo_rb else set(anim_rb)
            allow_i2v_rb = self._allow_paid_i2v_for_user(job.user_id)
            cur_th_rb = _norm_theme(getattr(job, "theme", "cartoon"))
            can_full_rb = False
            can_rhy_rb = False
            full_est_rb = 0.0
            rhy_est_rb = 0.0
            n_shots_rb = 4
            rhy_k_rb = 3
            n_cards_rb = 0
            if allow_i2v_rb and cur_th_rb in _ACTIVE_NB_THEMES and job.work_dir:
                sum_rb = _load_job_motion_plan_summary(job, already_animated=already_rb)
                n_shots_rb = int(sum_rb.get("n_shots") or 4)
                n_cards_rb = int(sum_rb.get("n_cards") or 0)
                rhy_k_rb = len(sum_rb.get("rhythm_indices") or [])
                if sum_rb.get("full_missing_indices"):
                    can_full_rb = True
                    full_est_rb = float(sum_rb.get("full_uncached_cost_usd") or 0.0)
                if sum_rb.get("rhythm_missing_indices"):
                    can_rhy_rb = True
                    rhy_est_rb = float(sum_rb.get("rhythm_uncached_cost_usd") or 0.0)
            return _kb_done(
                job_id,
                has_en=has_en_rb,
                lang=getattr(job, "lang", "ru"),
                can_upgrade_full=can_full_rb,
                full_upgrade_cost_usd=full_est_rb,
                can_upgrade_rhythm=can_rhy_rb,
                rhythm_upgrade_cost_usd=rhy_est_rb,
                n_shots=n_shots_rb,
                rhythm_count=rhy_k_rb,
                rev=rev_rb,
                voice_key=cur_vk,
                n_cards=n_cards_rb,
                has_cover=_job_cover_path(job) is not None,
                allow_youtube_upload=self._is_superadmin(job.user_id),
                evidence_media=_load_evidence_media(job),
                media_scenes=_media_scene_numbers(job.script_dict()),
            )
        rv_sum_rb = _load_job_motion_plan_summary(job)
        return _kb_preview_ready(
            job_id,
            theme=getattr(job, "theme", "dark"),
            veo_est_cost_usd=float(rv_sum_rb.get("full_uncached_cost_usd") or 0.0),
            rhythm_est_cost_usd=float(rv_sum_rb.get("rhythm_uncached_cost_usd") or 0.0),
            n_shots=int(rv_sum_rb.get("n_shots") or 4),
            rhythm_count=len(rv_sum_rb.get("rhythm_indices") or []),
            vlm_fail=_vlm_gate_state(job)[0],
            rev=rev_rb,
            allow_paid_i2v=self._allow_paid_i2v_for_user(job.user_id),
            voice_key=cur_vk,
            n_cards=int(rv_sum_rb.get("n_cards") or 0),
            evidence_media=_load_evidence_media(job),
            media_scenes=_media_scene_numbers(job.script_dict()),
            stale_scenes=_job_stale_frames(job),
        )

    @staticmethod
    def _strip_pending_swap_meta(ov: dict[str, Any]) -> dict[str, Any]:
        cleaned = dict(ov)
        for k in (
            "__pending_swap_voice",
            "__pending_swap_uid",
            "__pending_swap_uname",
            "__pending_swap_from_done",
            "__pending_swap_no_veo",
            "__pending_swap_anim",
        ):
            cleaned.pop(k, None)
        return cleaned

    async def start_swap_voice_step(
        self,
        bot: Bot,
        chat_id: int,
        job_id: int,
        target_voice_key: str,
        *,
        caller_uid: int | None = None,
        caller_username: str = "",
        seed: int | None = None,
    ) -> bool:
        """Меняет голос озвучки (`author_male` <-> `sister_female`) на `preview_ready` или готовом MP4 (`done`) за $0 кадров/I2V."""
        ib_sw = _get_image_backend()
        if not ib_sw.has_dual_voices_configured():
            await bot.send_message(chat_id, "⚠️ Второй голосовой профиль не настроен в окружении.")
            return False
        vp_target = ib_sw.get_voice_profile(target_voice_key)
        new_vk = str(vp_target["key"])
        if new_vk not in ("author_male", "sister_female"):
            return False

        pre_job = await self.st.get_video_job(job_id)
        if pre_job is None:
            await bot.send_message(chat_id, f"⚠️ Задача #{job_id} не найдена.")
            return False
        if not self._is_superadmin(pre_job.user_id):
            ov_chk = pre_job.job_overrides()
            used_rv = int(ov_chk.get("__reroll_count") or "0") if str(ov_chk.get("__reroll_count") or "0").isdigit() else 0
            if used_rv >= MAX_TESTER_VOICE_REROLLS_PER_JOB:
                await bot.send_message(
                    chat_id,
                    f"⏳ Достигнут лимит переозвучек для одного тестового ролика ({MAX_TESTER_VOICE_REROLLS_PER_JOB}/{MAX_TESTER_VOICE_REROLLS_PER_JOB}).",
                )
                return False

        was_done = pre_job.state == "done"
        auto_no_veo, auto_anim_scenes = self._infer_previous_render_animation(pre_job) if was_done else (True, [])
        rollback_state = "done" if was_done else "preview_ready"

        async def _notify(txt: str) -> None:
            await bot.send_message(chat_id, txt)

        ok, _att, unit_name, res_path = await self._claim_or_notify(
            job_id, ("preview_ready", "done"), "revoicing", "revoice", _notify
        )
        if not ok:
            return False

        job = await self.st.get_video_job(job_id)
        assert job is not None
        pref_uid = int(caller_uid or job.user_id)
        # НЕ мутируем `voice_key` в `script_json` / `wd/script.json` / `user_prefs` до успешного завершения `revoice`,
        # чтобы при сбое откат к старому MP4 / превью сохранял актуальный старый голос!
        ov_pending = self._strip_pending_swap_meta(job.job_overrides())
        ov_pending["__pending_swap_voice"] = new_vk
        ov_pending["__pending_swap_uid"] = str(pref_uid)
        ov_pending["__pending_swap_uname"] = str(caller_username or "")
        ov_pending["__pending_swap_from_done"] = "1" if was_done else "0"
        ov_pending["__pending_swap_no_veo"] = "1" if auto_no_veo else "0"
        ov_pending["__pending_swap_anim"] = ",".join(str(x) for x in (auto_anim_scenes or []))
        await self.st.update_video_job(
            job_id,
            job_overrides_json=json.dumps(ov_pending, ensure_ascii=False),
        )

        wd = Path(job.work_dir)
        wd.mkdir(parents=True, exist_ok=True)
        if not (wd / "script.json").is_file() and job.script_dict():
            (wd / "script.json").write_text(json.dumps(job.script_dict(), ensure_ascii=False, indent=2), encoding="utf-8")

        live = _is_live_tts_enabled()
        tail_action = " и автоматически пересобираю финальный MP4 поверх готовых кадров ($0.00 медиа)" if was_done else ""
        await bot.send_message(
            chat_id,
            f"🎙 Видео #{job_id}: меняю озвучку на <b>{html.escape(str(vp_target['label']))}</b>"
            f"{tail_action}{'' if live else ' [MOCK $0]'}…",
            parse_mode="HTML",
        )
        worker_ov = self._strip_pending_swap_meta(ov_pending)
        worker_ov["voice_key"] = new_vk
        payload: dict[str, Any] = {
            "stress_spec": "",
            "revoice_mode": "voice_swap",
            "tts_model": job.tts_model or DEFAULT_TTS_MODEL,
            "voice_key": new_vk,
            "voice_profile": "clone_clean",
            "pad_rel_db": PAD_REL_DB,
            "job_overrides": worker_ov,
            "overrides_path": str(self.overrides_path) if self.overrides_path else None,
        }
        if seed is not None:
            payload["seed"] = int(seed)
        try:
            async with GLOBAL_WORKER_SEM:
                await self.runner.launch(
                    unit_name=unit_name,
                    step="revoice",
                    work_dir=wd,
                    request_payload=payload,
                    result_path=res_path,
                    private_network=False,
                    live_tts=live,
                    memory_max="768M",
                    runtime_max_sec=180,
                )
        except Exception as exc:
            clean_ov_err = self._strip_pending_swap_meta(ov_pending)
            await self.st.update_video_job(
                job_id,
                state=rollback_state,
                unit_name="",
                error_text=str(exc)[:350],
                job_overrides_json=json.dumps(clean_ov_err, ensure_ascii=False),
            )
            rb_job = await self.st.get_video_job(job_id) or job
            await bot.send_message(
                chat_id,
                f"⚠️ Видео #{job_id}: не удалось запустить смену голоса — {exc}",
                reply_markup=self._build_revoice_rollback_kb(job_id, rb_job, rollback_state),
            )
            return False

        _track_task(
            self._await_revoice(
                bot,
                chat_id,
                job_id,
                unit_name,
                res_path,
                auto_render_after=was_done,
                auto_render_no_veo=auto_no_veo,
                auto_render_animate_scenes=auto_anim_scenes,
                rollback_state=rollback_state,
                requested_voice_key=new_vk,
                caller_uid=pref_uid,
                caller_username=caller_username,
            )
        )
        return True

    async def _await_revoice(
        self,
        bot: Bot,
        chat_id: int,
        job_id: int,
        unit_name: str,
        res_path: Path,
        *,
        auto_render_after: bool = False,
        auto_render_no_veo: bool = True,
        auto_render_animate_scenes: list[int] | None = None,
        rollback_state: str = "preview_ready",
        requested_voice_key: str = "",
        caller_uid: int | None = None,
        caller_username: str = "",
    ) -> None:
        try:
            res = await self.runner.wait_result(unit_name, res_path, max_wait_s=210.0)
            job = await self.st.get_video_job(job_id)
            if not job:
                return
            cur_ov_meta = job.job_overrides()
            pend_vk = requested_voice_key or str(cur_ov_meta.get("__pending_swap_voice") or "").strip()
            pend_uid = caller_uid or (int(cur_ov_meta["__pending_swap_uid"]) if str(cur_ov_meta.get("__pending_swap_uid") or "").isdigit() else job.user_id)
            pend_uname = caller_username or str(cur_ov_meta.get("__pending_swap_uname") or "")

            tts_cost = float(res.get("cost_usd") or 0.0)
            tts_chars = int(res.get("tts_chars") or 0)
            if tts_cost > 0 or tts_chars > 0:
                await self.st.record_cost(
                    job.channel_id or 0,
                    job.user_id,
                    bool(res.get("ok")),
                    0, 0, 0,
                    cost_usd=tts_cost,
                    kind="video_tts",
                    chars=tts_chars,
                )
                await self.st.add_video_job_cost(job_id, tts_cost)
            if job.state != "revoicing":
                return

            if not res.get("ok"):
                err = str(res.get("error") or "Сбой revoice")[:350]
                clean_ov_fail = self._strip_pending_swap_meta(cur_ov_meta)
                if await self.st.update_video_job_if_state(
                    job_id,
                    ("revoicing",),
                    state=rollback_state,
                    unit_name="",
                    error_text=err,
                    job_overrides_json=json.dumps(clean_ov_fail, ensure_ascii=False),
                ):
                    rb_job = await self.st.get_video_job(job_id) or job
                    await bot.send_message(
                        chat_id,
                        f"⚠️ Видео #{job_id}: сбой переозвучки — {err}",
                        reply_markup=self._build_revoice_rollback_kb(job_id, rb_job, rollback_state),
                    )
                return

            raw_res_ov = dict(res.get("job_overrides") if isinstance(res.get("job_overrides"), dict) else cur_ov_meta)
            new_overrides = self._strip_pending_swap_meta(raw_res_ov)
            prev_rev_rv = int(str(new_overrides.get("__card_rev") or "0")) if str(new_overrides.get("__card_rev") or "0").isdigit() else 0
            rev_rv = prev_rev_rv + 1
            new_overrides["__card_rev"] = str(rev_rv)

            updated_sc_json: str | None = None
            committed_vk = str(res.get("voice_key") or pend_vk or "").strip()
            if pend_vk or res.get("mode") == "voice_swap":
                ib_ok = _get_image_backend()
                vp_ok = ib_ok.get_voice_profile(committed_vk or pend_vk, theme=getattr(job, "theme", "cartoon"))
                committed_vk = str(vp_ok["key"])
                new_overrides["voice_key"] = committed_vk
                if not self._is_superadmin(job.user_id):
                    cur_rv_i = int(cur_ov_meta.get("__reroll_count") or "0") if str(cur_ov_meta.get("__reroll_count") or "0").isdigit() else 0
                    new_overrides["__reroll_count"] = str(cur_rv_i + 1)
                sc_disk = (_try_read_json(Path(job.work_dir) / "script.json") if job.work_dir else None) or job.script_dict() or {}
                sc_disk["voice_key"] = committed_vk
                sc_disk["narrator_gender"] = str(vp_ok["gender"])
                updated_sc_json = json.dumps(sc_disk, ensure_ascii=False)
                if job.work_dir:
                    wd_ok = Path(job.work_dir)
                    if (wd_ok / "script.json").is_file() or sc_disk:
                        (wd_ok / "script.json").write_text(json.dumps(sc_disk, ensure_ascii=False, indent=2), encoding="utf-8")
                    # Инвалидируем устаревший EN-дубль со старым голосом (`P2 #1`)
                    stale_en = wd_ok / "final_en.mp4"
                    if stale_en.is_file():
                        try:
                            stale_en.unlink()
                        except OSError:
                            pass

            upd_kwargs: dict[str, Any] = {
                "state": "preview_ready",
                "tts_path": str(res.get("tts_path") or job.tts_path),
                "align_path": str(res.get("align_path") or job.align_path),
                "preview_mp3_path": str(res.get("preview_mp3") or job.preview_mp3_path),
                "job_overrides_json": json.dumps(new_overrides, ensure_ascii=False),
                "unit_name": "",
                "error_text": "",
            }
            if updated_sc_json is not None:
                upd_kwargs["script_json"] = updated_sc_json

            if not await self.st.update_video_job_if_state(
                job_id,
                ("revoicing",),
                **upd_kwargs,
            ):
                return

            if (pend_vk or res.get("mode") == "voice_swap") and committed_vk in ("author_male", "sister_female"):
                await self.st.set_video_user_prefs(int(pend_uid), preferred_voice=committed_vk, username=pend_uname)

            if auto_render_after:
                # После смены голоса на готовом ролике сразу собираем новый финальный MP4 поверх кэшированных кадров/I2V ($0.00 медиа)
                if await self.start_render_step(
                    bot,
                    chat_id,
                    job_id,
                    no_veo=auto_render_no_veo,
                    animate_scenes=auto_render_animate_scenes,
                    force_vlm_override=True,
                ):
                    return

            ov = res.get("override_result") or {}
            is_voice_swap = res.get("mode") == "voice_swap"
            is_reroll = (res.get("mode") == "reroll") or (not ov and res.get("seed") is not None and not is_voice_swap)
            cur_vk_lbl = _resolve_job_voice_key(await self.st.get_video_job(job_id) or job)
            if is_voice_swap:
                try:
                    vp_lbl_s = str(_get_image_backend().get_voice_profile(cur_vk_lbl)["label"])
                except Exception:
                    vp_lbl_s = cur_vk_lbl
                scope_note = f"🎙 Голос изменён на <b>{html.escape(vp_lbl_s)}</b> — кадры сохранены ($0.00)."
                audio_title = f"Превью #{job_id} ({cur_vk_lbl})"
                head_lbl = f"🎙 <b>Новый голос #{job_id}</b>"
            elif is_reroll:
                seed_lbl = res.get("seed")
                scope_note = f"🎲 Новый дубль голоса (<code>seed={html.escape(str(seed_lbl))}</code>) — словарь ударений не менялся."
                audio_title = f"Превью #{job_id} (дубль seed={seed_lbl})"
                head_lbl = f"🎲 <b>Новый дубль аудио #{job_id}</b>"
            else:
                if ov.get("scope") == "job_only":
                    scope_note = f"🛡 Слово <code>{html.escape(str(ov.get('key', ''))[:40])}</code> — омограф: применено <b>только к задаче #{job_id}</b> (глобальный YAML не тронут)."
                elif ov.get("written"):
                    scope_note = f"💾 Записано в <code>ru_stress_overrides.yaml</code>: <code>{html.escape(str(ov.get('spec', ''))[:40])}</code>."
                else:
                    scope_note = f"ℹ️ Словарь уже содержал <code>{html.escape(str(ov.get('spec', ''))[:40])}</code>."
                audio_title = f"Превью #{job_id} (revoice)"
                head_lbl = f"🎙 <b>Обновлённое аудио #{job_id}</b>"

            ratio = float(res.get("warp_match_ratio") or 1.0)
            warp_note = (
                f"\n⚠️ Совпадение слов {ratio:.0%} (&lt;55%): рекомендую нажать «📝 Править текст» и пересобрать превью целиком."
                if res.get("needs_full_preview")
                else f" · time-warp sync: {ratio:.0%}"
            )
            mp3_p = Path(str(res.get("preview_mp3") or ""))
            job_fresh = await self.st.get_video_job(job_id)
            tot_cost = job_fresh.cost_usd if job_fresh else tts_cost
            cap = (
                f"{head_lbl} ({float(res.get('duration_s') or 0):.1f}с{warp_note})\n"
                f"{scope_note}\n"
                f"Суммарный расход: <b>${tot_cost:.4f}</b>"
            )
            cur_rv_job = job_fresh or job
            rv_sum = _load_job_motion_plan_summary(cur_rv_job)
            kb_rv = _kb_preview_ready(
                job_id,
                theme=getattr(cur_rv_job, "theme", "dark"),
                veo_est_cost_usd=float(rv_sum.get("full_uncached_cost_usd") or 0.0),
                rhythm_est_cost_usd=float(rv_sum.get("rhythm_uncached_cost_usd") or 0.0),
                n_shots=int(rv_sum.get("n_shots") or 4),
                rhythm_count=len(rv_sum.get("rhythm_indices") or []),
                vlm_fail=_vlm_gate_state(cur_rv_job)[0],
                rev=rev_rv,
                allow_paid_i2v=self._allow_paid_i2v_for_user(cur_rv_job.user_id),
                voice_key=_resolve_job_voice_key(cur_rv_job),
                n_cards=int(rv_sum.get("n_cards") or 0),
                evidence_media=_load_evidence_media(cur_rv_job),
                media_scenes=_media_scene_numbers(cur_rv_job.script_dict()),
                stale_scenes=_job_stale_frames(cur_rv_job),
            )
            if mp3_p.is_file():
                sent = await bot.send_audio(
                    chat_id,
                    audio=FSInputFile(str(mp3_p)),
                    title=audio_title,
                    performer=f"{_resolve_job_voice_key(cur_rv_job)} · {job.tts_model}",
                    caption=cap,
                    parse_mode="HTML",
                    reply_markup=kb_rv,
                )
            else:
                sent = await bot.send_message(
                    chat_id,
                    cap,
                    parse_mode="HTML",
                    reply_markup=kb_rv,
                )
            await self.st.update_video_job_if_state(job_id, ("preview_ready",), card_msg_id=sent.message_id)
        except Exception as exc:
            log.exception("_await_revoice failed for job #%d", job_id)
            err_job = await self.st.get_video_job(job_id)
            clean_ov_exc = self._strip_pending_swap_meta(err_job.job_overrides()) if err_job else {}
            await self.st.update_video_job_if_state(
                job_id,
                ("revoicing",),
                state=rollback_state,
                unit_name="",
                error_text=str(exc)[:350],
                job_overrides_json=json.dumps(clean_ov_exc, ensure_ascii=False),
            )
            try:
                rb_job_exc = await self.st.get_video_job(job_id) or err_job
                rb_kb_exc = self._build_revoice_rollback_kb(job_id, rb_job_exc, rollback_state) if rb_job_exc else None
                await bot.send_message(
                    chat_id,
                    f"⚠️ Видео #{job_id}: внутренний сбой переозвучки — {str(exc)[:200]}",
                    reply_markup=rb_kb_exc,
                )
            except Exception:
                pass

    async def start_render_step(
        self,
        bot: Bot,
        chat_id: int,
        job_id: int,
        *,
        no_veo: bool = True,
        animate_scenes: list[int] | None = None,
        force_vlm_override: bool = False,
    ) -> bool:
        async def _notify(txt: str) -> None:
            try:
                await bot.send_message(chat_id, txt)
            except Exception:
                pass

        vlm_blocked = False
        pre_j = await self.st.get_video_job(job_id)
        anim_req_chk = [int(x) for x in (animate_scenes or []) if int(x) > 0] if animate_scenes is not None else None
        wants_paid_i2v = bool(anim_req_chk) if anim_req_chk is not None else (not bool(no_veo))
        if pre_j is not None and wants_paid_i2v and not self._is_superadmin(pre_j.user_id):
            # Сначала считаем `needed_sec` (некэшированные секунды fal.ai I2V): если все I2V-клипы уже лежат в `cartoon_veo`
            # (`needed_sec == 0`, $0.00 при переозвучке готового MP4!), суточные лимиты платного I2V не должны блокировать пересборку!
            plan_chk = _load_job_motion_plan_summary(pre_j)
            n_chk = int(plan_chk.get("n_shots") or 4)
            req_targets = anim_req_chk if anim_req_chk else list(range(1, n_chk + 1))
            shots_chk = list(plan_chk.get("shots") or [])
            if shots_chk:
                try:
                    _ensure_twidgest_on_sys_path()
                    from core.cartoon_video_engine import estimate_preset_upgrade_cost  # type: ignore[import-not-found]

                    cp_chk = plan_chk.get("cartoon_plan") or {}
                    est_chk = estimate_preset_upgrade_cost(
                        shots_chk,
                        Path(pre_j.work_dir) if pre_j.work_dir else None,
                        req_targets,
                        model_id=str(cp_chk.get("i2v_model") or "") or None,
                        generate_audio=bool(cp_chk.get("generate_audio", False)),
                        live_fal=_is_live_cartoon_fal_enabled(),
                    )
                    needed_sec = int(est_chk["uncached_sec"])
                except Exception:
                    needed_sec = len(req_targets) * 4
            else:
                needed_sec = len(req_targets) * 4

            if needed_sec > 0:
                if not self._allow_paid_i2v_for_user(pre_j.user_id):
                    await bot.send_message(
                        chat_id,
                        "ℹ️ В тестовом доступе платное I2V-оживление отключено — собери MP4 за $0.00 на статике (Ken Burns).",
                    )
                    return False
                usage_i2v = await self.st.get_tester_daily_usage(pre_j.user_id)
                i2v_cap = _get_tester_daily_i2v_renders_cap()
                if i2v_cap > 0 and int(usage_i2v.get("i2v_renders_used") or 0) >= i2v_cap:
                    await bot.send_message(
                        chat_id,
                        f"⏳ Достигнут суточный лимит платных I2V-оживлений ({usage_i2v['i2v_renders_used']}/{i2v_cap}) — "
                        f"черновик на статике ($0.00 · Ken Burns) по-прежнему доступен.",
                    )
                    return False
                i2v_sec_cap = _get_tester_daily_i2v_sec_cap()
                if i2v_sec_cap > 0:
                    used_sec = int(usage_i2v.get("i2v_sec_used") or 0)
                    if used_sec + needed_sec > i2v_sec_cap:
                        await bot.send_message(
                            chat_id,
                            f"⏳ Достигнут суточный лимит живого видео I2V ({used_sec}/{i2v_sec_cap}с, запрос +{needed_sec}с) — "
                            f"черновик на статике ($0.00 · Ken Burns) по-прежнему доступен.",
                        )
                        return False
        if pre_j is not None:
            vlm_blocked, vlm_issues = _vlm_gate_state(pre_j)
            if vlm_blocked and not force_vlm_override:
                iss_s = "; ".join(vlm_issues[:3]) or "VLM QC failed"
                pre_theme = _norm_theme(getattr(pre_j, "theme", "cartoon"))
                v_sum = _load_job_motion_plan_summary(pre_j) if pre_theme in _ACTIVE_NB_THEMES else {}
                await bot.send_message(
                    chat_id,
                    f"🔴 <b>Видео #{job_id}: рендер заблокирован (VLM FAIL)</b>\n"
                    f"<i>{html.escape(iss_s[:240])}</i>\n\n"
                    f"Пересобери сцену/кадры или нажми явное подтверждение ниже.",
                    parse_mode="HTML",
                    reply_markup=_kb_preview_ready(
                        job_id,
                        theme=pre_theme,
                        veo_est_cost_usd=float(v_sum.get("full_uncached_cost_usd") or 0.0),
                        rhythm_est_cost_usd=float(v_sum.get("rhythm_uncached_cost_usd") or 0.0),
                        n_shots=int(v_sum.get("n_shots") or 4),
                        rhythm_count=len(v_sum.get("rhythm_indices") or []),
                        vlm_fail=True,
                        rev=_get_card_rev(pre_j),
                        allow_paid_i2v=self._allow_paid_i2v_for_user(pre_j.user_id),
                    ),
                )
                return False

        ok, att, unit_name, res_path = await self._claim_or_notify(
            job_id, ("preview_ready", "done"), "rendering", "render", _notify
        )
        if not ok:
            return False

        job = await self.st.get_video_job(job_id)
        assert job is not None
        if force_vlm_override and vlm_blocked:
            if hasattr(self.st, "patch_video_job_overrides_atomic"):
                await self.st.patch_video_job_overrides_atomic(job_id, {"__vlm_override": "1"})
            else:
                ov_m = job.job_overrides()
                ov_m["__vlm_override"] = "1"
                await self.st.update_video_job_if_state(
                    job_id, ("rendering",), job_overrides_json=json.dumps(ov_m, ensure_ascii=False)
                )
        wd = Path(job.work_dir)
        ren_theme = _norm_theme(getattr(job, "theme", "cartoon"))
        is_nb_ren = ren_theme in _ACTIVE_NB_THEMES
        anim_list = [int(x) for x in (animate_scenes or []) if int(x) > 0] if animate_scenes is not None else None
        is_static_kb = (anim_list == []) if anim_list is not None else bool(no_veo)
        if is_nb_ren and is_static_kb:
            out_mp4 = wd / f"essayist_video_{job_id}_{ren_theme}_noveo.mp4"
            _swap_cached_en_mp4_for_theme(wd, ren_theme, f"{ren_theme}_noveo")
            try:
                await bot.send_message(
                    chat_id,
                    f"🎞 Видео #{job_id} ({_theme_badge(ren_theme)}): собираю MP4 <code>1080×1920 @ 30fps</code> "
                    f"с плавным движением камеры Ken Burns <b>на статике ($0.00)</b>… ~20–30с.",
                    parse_mode="HTML",
                )
            except Exception as tg_exc:
                log.warning("Telegram progress message failed in start_render_step #%d: %s", job_id, tg_exc)
            r_kwargs: dict[str, Any] = dict(
                unit_name=unit_name,
                step="render",
                work_dir=wd,
                request_payload={
                    "out_mp4": str(out_mp4),
                    "no_veo": True,
                    "animate_scenes": [],
                    "live_veo": False,
                    "captions_mode": _active_captions_mode(),
                    "clean_hud": _active_clean_hud(),
                },
                result_path=res_path,
                private_network=True,
                memory_max="1536M",
                runtime_max_sec=360,
            )
        elif is_nb_ren:
            plan_r = _load_job_motion_plan_summary(job)
            cp_r = plan_r.get("cartoon_plan") or {}
            shots_r = list(plan_r.get("shots") or [])
            n_shots_r = len(shots_r) if shots_r else max(4, int(plan_r.get("n_shots") or 4))
            eff_anim_list = sorted({int(x) for x in anim_list if 1 <= int(x) <= n_shots_r}) if anim_list else (
                sorted({1, n_shots_r}) if animate_scenes is not None else list(range(1, n_shots_r + 1))
            )
            is_partial_i2v = bool(eff_anim_list) and len(eff_anim_list) < n_shots_r
            if not is_partial_i2v:
                suffix_mp4 = ren_theme
            elif len(eff_anim_list) == 2 and eff_anim_list[0] == 1:
                suffix_mp4 = f"{ren_theme}_anim14"
            else:
                suffix_mp4 = f"{ren_theme}_rhythm"
            out_mp4 = wd / f"essayist_video_{job_id}_{suffix_mp4}.mp4"
            _swap_cached_en_mp4_for_theme(wd, f"{ren_theme}_noveo", suffix_mp4)
            live_veo_flag = _is_live_cartoon_fal_enabled()
            veo_est_r = 0.0
            veo_sec_r = 0
            if shots_r:
                try:
                    _ensure_twidgest_on_sys_path()
                    from core.cartoon_video_engine import estimate_preset_upgrade_cost  # type: ignore[import-not-found]

                    est_r = estimate_preset_upgrade_cost(
                        shots_r,
                        wd,
                        eff_anim_list,
                        model_id=str(cp_r.get("i2v_model") or "") or None,
                        generate_audio=bool(cp_r.get("generate_audio", False)),
                        live_fal=live_veo_flag,
                    )
                    veo_est_r = float(est_r["uncached_cost_usd"])
                    veo_sec_r = int(est_r["uncached_sec"])
                except Exception:
                    pass
            if veo_sec_r <= 0 and not shots_r:
                veo_sec_r = len(eff_anim_list) * 4
                veo_est_r = round(float(veo_sec_r) * _default_i2v_rate_usd_per_sec(), 2)
            scenes_lbl = (
                f"все {n_shots_r}/{n_shots_r} сцен"
                if len(eff_anim_list) == n_shots_r
                else f"сцены {', '.join(f'#{x}' for x in eff_anim_list)} ({len(eff_anim_list)}/{n_shots_r})"
            )
            try:
                await bot.send_message(
                    chat_id,
                    f"✨ Видео #{job_id} ({_theme_badge(ren_theme)}): оживляю {scenes_lbl} через <code>fal.ai I2V 9:16</code> "
                    f"(+{veo_sec_r}с из API, +~${veo_est_r:.2f}{'' if live_veo_flag else ' [MOCK $0]'}) и монтирую MP4… ~1–2 мин.",
                    parse_mode="HTML",
                )
            except Exception as tg_exc:
                log.warning("Telegram progress message failed in start_render_step #%d: %s", job_id, tg_exc)
            req_payload_v: dict[str, Any] = {
                "out_mp4": str(out_mp4),
                "no_veo": False,
                "live_veo": live_veo_flag,
                "captions_mode": _active_captions_mode(),
                "clean_hud": _active_clean_hud(),
            }
            if eff_anim_list:
                req_payload_v["animate_scenes"] = eff_anim_list
            r_kwargs = dict(
                unit_name=unit_name,
                step="render",
                work_dir=wd,
                request_payload=req_payload_v,
                result_path=res_path,
                private_network=False,
                memory_max="1536M",
                runtime_max_sec=600,
            )
            if live_veo_flag:
                r_kwargs["live_veo"] = True
        else:
            out_mp4 = wd / f"essayist_video_{job_id}_{ren_theme}.mp4"
            is_3d_ren = _norm_theme(getattr(job, "theme", "dark")) == "three3d"
            fps_lbl = "24fps · Three.js 3D" if is_3d_ren else "30fps"
            mem_lbl = "1650M" if is_3d_ren else "1024M"
            try:
                await bot.send_message(
                    chat_id,
                    f"🚀 Видео #{job_id}: рендерю финальный MP4 <code>1080×1920 @ {fps_lbl}</code> "
                    f"(<code>{unit_name}</code>, <code>PrivateNetwork=yes</code>, <code>MemoryMax={mem_lbl}</code>)… ~90–120с.",
                    parse_mode="HTML",
                )
            except Exception as tg_exc:
                log.warning("Telegram progress message failed in start_render_step #%d: %s", job_id, tg_exc)
            r_kwargs = dict(
                unit_name=unit_name,
                step="render",
                work_dir=wd,
                request_payload={"out_mp4": str(out_mp4)},
                result_path=res_path,
                private_network=True,
                memory_max=mem_lbl,
                runtime_max_sec=720 if _norm_theme(getattr(job, "theme", "dark")) in ("story", "three3d") else 600,
            )
        try:
            async with GLOBAL_WORKER_SEM:
                await self.runner.launch(**r_kwargs)
        except Exception as exc:
            await self._mark_pitch_auto_failed(job_id)
            rolled_ren = await self.st.update_video_job_if_state(
                job_id, ("rendering",), state="preview_ready", unit_name="", error_text=str(exc)[:350]
            )
            if rolled_ren:
                try:
                    await bot.send_message(chat_id, f"⚠️ Видео #{job_id}: не удалось запустить рендер — {exc}")
                except Exception:
                    pass
            return False

        post_ren_j = await self.st.get_video_job(job_id)
        if not post_ren_j or post_ren_j.state == "cancelled":
            await self.runner.stop(unit_name)
            return False

        _track_task(self._await_render(bot, chat_id, job_id, unit_name, res_path))
        return True

    async def _await_render(self, bot: Bot, chat_id: int, job_id: int, unit_name: str, res_path: Path) -> None:
        try:
            res = await self.runner.wait_result(unit_name, res_path, max_wait_s=750.0)
            job = await self.st.get_video_job(job_id)
            if not job or job.state != "rendering":
                return

            if not res.get("ok"):
                err = str(res.get("error") or "Сбой финального рендера")[:350]
                await self._mark_pitch_auto_failed(job_id)
                if await self.st.update_video_job_if_state(
                    job_id, ("rendering",), state="preview_ready", unit_name="", error_text=err
                ):
                    await bot.send_message(
                        chat_id,
                        f"⚠️ Видео #{job_id}: сбой рендера — {err}\nМожно повторить нажатием кнопки ниже.",
                        reply_markup=_kb_preview_ready(
                            job_id,
                            theme=getattr(job, "theme", "dark"),
                            vlm_fail=_vlm_gate_state(job)[0],
                            rev=_get_card_rev(job),
                            allow_paid_i2v=self._allow_paid_i2v_for_user(job.user_id),
                        ),
                    )
                return

            veo_cost = float(res.get("veo_cost_usd") or res.get("cost_usd") or 0.0)
            info = res.get("render") or {}
            veo_billable_sec = int(
                res.get("veo_billable_sec")
                or (info.get("veo_billable_sec") if isinstance(info, dict) else 0)
                or 0
            )
            if veo_billable_sec <= 0 and veo_cost > 0:
                veo_billable_sec = max(1, int(round(veo_cost / max(0.01, _default_i2v_rate_usd_per_sec()))))
            if veo_cost > 0 or veo_billable_sec > 0:
                await self.st.record_cost(
                    job.channel_id or 0,
                    job.user_id,
                    True,
                    0, 0, 0,
                    cost_usd=veo_cost,
                    kind="video_veo",
                    chars=veo_billable_sec,
                )
                if veo_cost > 0:
                    await self.st.add_video_job_cost(job_id, veo_cost)
                    job = await self.st.get_video_job(job_id) or job

            mp4_path = str(res.get("mp4_path") or "")
            mp4_p = Path(mp4_path)
            if not mp4_p.is_file():
                await self._mark_pitch_auto_failed(job_id)
                if await self.st.update_video_job_if_state(
                    job_id, ("rendering",), state="preview_ready", unit_name="", error_text="MP4 file missing"
                ):
                    await bot.send_message(chat_id, f"⚠️ Видео #{job_id}: файл MP4 не найден после рендера.")
                return

            loud = info.get("loudness") or {}
            is_no_veo_done = bool(res.get("no_veo") or info.get("no_veo"))
            anim_idxs_done = list(res.get("animated_indices") or info.get("animated_indices") or [])
            failed_i2v_done = list(res.get("failed_i2v_shots") or info.get("failed_i2v_shots") or [])
            cur_done_theme = _norm_theme(getattr(job, "theme", "cartoon"))
            if cur_done_theme in _ACTIVE_NB_THEMES:
                if is_no_veo_done:
                    veo_line = "• Анимация: камера Ken Burns на статике (<b>$0.00</b>)\n"
                else:
                    sc_s = (", ".join(f"#{x}" for x in anim_idxs_done)) if anim_idxs_done else "все сцены"
                    veo_line = (
                        f"• Оживление I2V ({sc_s}): {int(info.get('veo_total_sec') or 0)}с · "
                        f"${float(info.get('veo_cost_usd') or veo_cost):.2f} (кэш: {int(info.get('veo_cache_hits') or 0)})\n"
                    )
                if failed_i2v_done:
                    f_nums = ", ".join(f"#{x.get('index')}" for x in failed_i2v_done if isinstance(x, dict))
                    veo_line += f"• ⚠️ Сцены {f_nums} не оживились в fal.ai — собраны на Ken Burns (готовые клипы в кэше)\n"
            else:
                veo_line = ""
            done_theme_lbl = _theme_badge(getattr(job, "theme", "dark"))
            header_done_html = (
                f"🎬 <b>Видео #{job_id} готово ({done_theme_lbl}{' · статика' if is_no_veo_done else ''})</b>\n"
                f"• {float(info.get('duration_s') or 0):.2f}с · {float(info.get('size_mb') or 0):.2f} МБ · "
                f"1080×1920 @ {info.get('fps', 30)}fps\n"
                f"{veo_line}"
                f"• Звук: {loud.get('integrated_lufs', '-14.0')} LUFS · Итого: <b>${job.cost_usd:.4f}</b>"
            )
            # Сохраняем mp4_path заранее, но переводим в `done` ТОЛЬКО ПОСЛЕ успешной доставки!
            await self.st.update_video_job_if_state(job_id, ("rendering",), mp4_path=mp4_path)
            has_en_ready = bool(job.work_dir and (Path(job.work_dir) / "final_en.mp4").is_file())
            can_up_full = False
            can_up_rhythm = False
            full_up_est = 0.0
            rhy_up_est = 0.0
            n_shots_done = 4
            rhy_k_done = 3
            allow_i2v_done = self._allow_paid_i2v_for_user(job.user_id)
            failed_idx_set = {
                int(x.get("index"))
                for x in failed_i2v_done
                if isinstance(x, dict) and str(x.get("index") or "").isdigit()
            }
            sd_done_doc = _try_read_json(Path(job.work_dir) / "story_data.json") if job.work_dir else None
            cplan_done = (sd_done_doc or {}).get("cartoon_plan") if isinstance((sd_done_doc or {}).get("cartoon_plan"), dict) else {}
            n_cards_done = sum(
                1 for x in (cplan_done.get("shots") or []) if isinstance(x, dict) and x.get("media_mode") == "source"
            )
            total_shots_done = len(cplan_done.get("shots") or []) or len((job.script_dict() or {}).get("beats") or []) or 4
            if cur_done_theme in _ACTIVE_NB_THEMES and not is_no_veo_done:
                raw_anim_done = (
                    {int(x) for x in anim_idxs_done if str(x).isdigit()}
                    if anim_idxs_done
                    else set(range(1, total_shots_done + 1))
                )
                rendered_anim_set = raw_anim_done - failed_idx_set
            else:
                rendered_anim_set = set()
            if allow_i2v_done and cur_done_theme in _ACTIVE_NB_THEMES and job.work_dir:
                sum_done = _load_job_motion_plan_summary(job, already_animated=rendered_anim_set)
                n_shots_done = int(sum_done.get("n_shots") or total_shots_done)
                rhy_k_done = len(sum_done.get("rhythm_indices") or [])
                if sum_done.get("full_missing_indices"):
                    can_up_full = True
                    full_up_est = float(sum_done.get("full_uncached_cost_usd") or 0.0)
                if sum_done.get("rhythm_missing_indices"):
                    can_up_rhythm = True
                    rhy_up_est = float(sum_done.get("rhythm_uncached_cost_usd") or 0.0)
            else:
                n_shots_done = total_shots_done

            done_scene_lines = _build_scene_voiceover_breakdown(
                job.script_dict() or {},
                story_data=sd_done_doc,
                animated_indices=rendered_anim_set,
                show_mode_icons=(cur_done_theme in _ACTIVE_NB_THEMES),
                actual_timings=True,
            )
            done_breakdown_block = "\n".join(done_scene_lines)
            full_done_cap = (
                f"{header_done_html}\n\n{done_breakdown_block}"
                if done_breakdown_block
                else header_done_html
            )
            need_done_overflow = bool(done_breakdown_block) and not _fits_telegram_html_caption(full_done_cap)
            cap = (
                f"{header_done_html}\n\n<i>📋 Полная посценовая раскладка (1..{len(done_scene_lines)}) — в сообщении ниже 👇</i>"[:1020]
                if need_done_overflow
                else full_done_cap
            )
            sent_vid = await bot.send_video(
                chat_id,
                video=FSInputFile(str(mp4_p)),
                width=1080,
                height=1920,
                duration=int(round(float(info.get("duration_s") or 0))),
                supports_streaming=True,
                caption=cap,
                parse_mode="HTML",
                reply_markup=_kb_done(
                    job_id,
                    has_en=has_en_ready,
                    lang=getattr(job, "lang", "ru"),
                    can_upgrade_full=can_up_full,
                    full_upgrade_cost_usd=full_up_est,
                    can_upgrade_rhythm=can_up_rhythm,
                    rhythm_upgrade_cost_usd=rhy_up_est,
                    n_shots=n_shots_done,
                    rhythm_count=rhy_k_done,
                    rev=_get_card_rev(job),
                    allow_paid_i2v=allow_i2v_done,
                    voice_key=_resolve_job_voice_key(job),
                    n_cards=n_cards_done,
                    has_cover=_job_cover_path(job) is not None,
                    allow_youtube_upload=self._is_superadmin(job.user_id),
                    evidence_media=_load_evidence_media(job) if cur_done_theme in _ACTIVE_NB_THEMES else None,
                    media_scenes=_media_scene_numbers(job.script_dict()),
                ),
            )
            await self.st.update_video_job_if_state(
                job_id,
                ("rendering",),
                state="done",
                mp4_path=mp4_path,
                card_msg_id=sent_vid.message_id,
                unit_name="",
                error_text="",
            )
            if need_done_overflow:
                fresh_done_j = await self.st.get_video_job(job_id) or job
                overflow_done_html = (
                    f"📋 <b>Посценовая раскладка видео #{job_id} ({done_theme_lbl}):</b>\n\n"
                    f"{done_breakdown_block}"
                )
                await _upsert_overflow_breakdown_message(
                    bot,
                    self.st,
                    fresh_done_j,
                    chat_id,
                    overflow_done_html,
                    override_key="__done_breakdown_msg_id",
                    force_new_below_media=True,
                )
            if cur_done_theme in _ACTIVE_NB_THEMES:
                if is_no_veo_done:
                    done_motion_mode = "kb_static"
                elif anim_idxs_done and len(anim_idxs_done) < n_shots_done - n_cards_done:
                    done_motion_mode = "i2v_rhythm"
                else:
                    done_motion_mode = "i2v_full"
            else:
                done_motion_mode = "canvas"
            try:
                await self.st.sync_job_export_attribution(
                    job_id,
                    motion_mode=done_motion_mode,
                    voice_id=_resolve_job_voice_key(job),
                    visual_style=cur_done_theme,
                    scenes_count=n_shots_done,
                )
            except Exception as attr_exc:
                log.warning("sync_job_export_attribution skipped for #%d: %s", job_id, attr_exc)
            if self.on_job_rendered_cb is not None:
                _track_task(self.on_job_rendered_cb(job_id))
        except Exception as exc:
            log.exception("_await_render failed for job #%d", job_id)
            await self._mark_pitch_auto_failed(job_id)
            await self.st.update_video_job_if_state(
                job_id, ("rendering",), state="preview_ready", unit_name="", error_text=str(exc)[:350]
            )
            try:
                await bot.send_message(
                    chat_id,
                    f"⚠️ Видео #{job_id}: ошибка отправки/рендера ({str(exc)[:200]}). Можно повторить.",
                    reply_markup=_kb_preview_ready(job_id, rev=max(1, _get_card_rev(job))),
                )
            except Exception:
                pass
            return

        # Автозалив вызываем ВНЕ try/except рендера (M5), чтобы сетевой сбой не слал ложную ошибку рендера
        try:
            await self._continue_pitch_auto_after_render(bot, chat_id, job_id)
        except Exception as auto_ren_exc:
            log.warning("_continue_pitch_auto_after_render error for #%d: %s", job_id, auto_ren_exc)

    async def _mark_pitch_auto_failed(self, job_id: int) -> None:
        """Сбрасывает активный Zero-HIL статус при любом сбое, чтобы ручной повтор не залил ролик без ведома владельца (H2)."""
        if hasattr(self.st, "set_pitch_auto_status_atomic"):
            try:
                await self.st.set_pitch_auto_status_atomic(
                    job_id,
                    "auto_failed",
                    allowed_from_statuses=("waiting_script", "armed", "running_preview", "running_render"),
                )
                return
            except Exception:
                pass

    async def _disarm_pitch_auto_for_manual(self, job_id: int) -> tuple[bool, str]:
        """Переводит Zero-HIL задачу в `manual_takeover` при любом ручном запуске шага (H2, L3, L4)."""
        if hasattr(self.st, "set_pitch_auto_status_atomic"):
            try:
                return await self.st.set_pitch_auto_status_atomic(
                    job_id,
                    "manual_takeover",
                    allowed_from_statuses=("waiting_script", "armed", "running_preview", "running_render", "auto_failed"),
                )
            except Exception:
                return False, ""
        return False, ""

    async def _notify_pitch_batch_sync(self, bot: Bot, chat_id: int, batch_id_raw: Any) -> None:
        if self.on_pitch_batch_sync_cb is None:
            return
        s = str(batch_id_raw or "").strip()
        if not s.isdigit():
            return
        try:
            await self.on_pitch_batch_sync_cb(bot, int(chat_id), int(s))
        except Exception as exc:
            log.debug("on_pitch_batch_sync_cb skipped: %s", exc)

    async def _record_auto_retry_or_fail(
        self,
        bot: Bot,
        chat_id: int,
        job: store.VideoJob,
        *,
        restore_status: str,
        allowed_from_statuses: tuple[str, ...],
        step_label: str,
        now_utc: datetime | None = None,
    ) -> str:
        """Инкрементирует счётчик автоповторов с backoff 120с; после 3 неудач переводит в `auto_failed` без спама (M4).
        Не трогает задачу, если за время старта она уже перешла в `cancelled`, `disarmed` или `manual_takeover`.
        """
        now = now_utc or datetime.now(timezone.utc)
        ov = job.job_overrides()
        cur_tries = int(ov.get("__pitch_auto_retries") or 0) if str(ov.get("__pitch_auto_retries") or "").isdigit() else 0
        next_tries = cur_tries + 1
        if next_tries >= MAX_PITCH_AUTO_START_RETRIES:
            changed_f = False
            if hasattr(self.st, "set_pitch_auto_status_atomic"):
                changed_f, _ = await self.st.set_pitch_auto_status_atomic(
                    job.id,
                    "auto_failed",
                    allowed_from_statuses=allowed_from_statuses,
                    extra_overrides={"__pitch_auto_retries": str(next_tries), "__pitch_auto_next_retry_utc": None},
                )
            if changed_f:
                try:
                    await bot.send_message(
                        chat_id,
                        f"⚠️ <b>Zero-HIL Видео #{job.id}:</b> не удалось запустить шаг «{html.escape(step_label)}» "
                        f"после {next_tries} попыток — автосборка остановлена.",
                        parse_mode="HTML",
                    )
                except Exception:
                    pass
            return "auto_failed"

        next_iso = (now + timedelta(seconds=PITCH_AUTO_RETRY_BACKOFF_SEC)).strftime("%Y-%m-%dT%H:%M:%SZ")
        if hasattr(self.st, "set_pitch_auto_status_atomic"):
            await self.st.set_pitch_auto_status_atomic(
                job.id,
                restore_status,
                allowed_from_statuses=allowed_from_statuses,
                extra_overrides={
                    "__pitch_auto_retries": str(next_tries),
                    "__pitch_auto_next_retry_utc": next_iso,
                },
            )
        return restore_status

    async def _continue_pitch_auto_after_preview(self, bot: Bot, chat_id: int, job_id: int) -> bool:
        """После авто-превью по истечении 90 мин автоматически запускает рендер «✨ Живой ритм» (оживление части кадров)."""
        job = await self.st.get_video_job(job_id)
        if not job or job.state != "preview_ready":
            return False
        ov = job.job_overrides()
        if str(ov.get("__pitch_auto_mode") or "") != "rhythm_yt":
            return False
        if str(ov.get("__pitch_auto_status") or "") != "running_preview":
            return False
        if _is_job_claim_disputed(ov, job.script_dict()):
            if hasattr(self.st, "set_pitch_auto_status_atomic"):
                await self.st.set_pitch_auto_status_atomic(job_id, "paused_disputed")
            return False
        if hasattr(self.st, "get_setting"):
            if (await self.st.get_setting("video_pitch_auto_youtube", "1")).strip() == "0":
                return False

        vlm_blocked, vlm_issues = _vlm_gate_state(job)
        if vlm_blocked:
            if hasattr(self.st, "set_pitch_auto_status_atomic"):
                await self.st.set_pitch_auto_status_atomic(job_id, "paused_vlm_fail")
            iss_s = html.escape("; ".join(vlm_issues[:3])[:180])
            try:
                await bot.send_message(
                    chat_id,
                    f"🛑 <b>Автосборка Видео #{job_id} остановлена перед рендером</b> из-за VLM FAIL: <i>{iss_s}</i>.\n"
                    "Поправь кадры или запусти рендер вручную на карточке выше.",
                    parse_mode="HTML",
                )
            except Exception:
                pass
            return False

        sum_act = _load_job_motion_plan_summary(job)
        rhythm_targets = [int(x) for x in (sum_act.get("rhythm_indices") or []) if int(x) > 0]
        n_shots_auto = max(1, int(sum_act.get("n_shots") or 4))
        n_cards_auto = int(sum_act.get("n_cards") or 0)
        all_source_media = n_cards_auto >= n_shots_auto
        can_i2v = bool(rhythm_targets) and self._allow_paid_i2v_for_user(job.user_id)

        # M7: не выпускаем тихо статику Ken Burns вместо «✨ Живой ритм», если в ролике есть ИИ-кадры
        if not can_i2v and not all_source_media:
            if hasattr(self.st, "set_pitch_auto_status_atomic"):
                await self.st.set_pitch_auto_status_atomic(job_id, "paused_no_i2v")
            try:
                await bot.send_message(
                    chat_id,
                    f"⚠️ <b>Автосборка Видео #{job_id} поставлена на паузу:</b> частичное оживление «✨ Живой ритм» "
                    "сейчас недоступно (нет сцен ритма или отключён платный I2V). Запусти рендер вручную на карточке выше.",
                    parse_mode="HTML",
                )
            except Exception:
                pass
            return False

        claimed, _prev_st = await self.st.set_pitch_auto_status_atomic(
            job_id,
            "running_render",
            allowed_from_statuses=("running_preview",),
            expected_states=("preview_ready",),
        )
        if not claimed:
            return False

        started = await self.start_render_step(
            bot,
            chat_id,
            job_id,
            no_veo=not can_i2v,
            animate_scenes=(rhythm_targets if can_i2v else []),
        )
        if not started:
            fresh_rb = await self.st.get_video_job(job_id)
            if fresh_rb and fresh_rb.state == "preview_ready":
                await self._record_auto_retry_or_fail(
                    bot,
                    chat_id,
                    fresh_rb,
                    restore_status="running_preview",
                    allowed_from_statuses=("running_render", "auto_failed"),
                    step_label="рендер Живой ритм",
                )
            return False

        if hasattr(self.st, "patch_video_job_overrides_atomic"):
            await self.st.patch_video_job_overrides_atomic(
                job_id, {"__pitch_auto_retries": "0", "__pitch_auto_next_retry_utc": None}
            )
        after_r_j = await self.st.get_video_job(job_id)
        after_r_st = str((after_r_j.job_overrides() if after_r_j else {}).get("__pitch_auto_status") or "")
        if after_r_st in ("cancelled", "disarmed", "manual_takeover"):
            return True
        sc_lbl = (
            f"✨ Живой ритм ({len(rhythm_targets)}/{n_shots_auto} сцен: {', '.join('#' + str(x) for x in rhythm_targets)})"
            if can_i2v
            else "100% реальное медиа источника ($0.00)"
        )
        try:
            await bot.send_message(
                chat_id,
                f"🤖 <b>Видео #{job_id}:</b> превью готово — запускаю рендер <b>{sc_lbl}</b> с последующей автозагрузкой в YouTube Shorts…",
                parse_mode="HTML",
                reply_markup=InlineKeyboardMarkup(
                    inline_keyboard=[[InlineKeyboardButton(text="🛑 Отмена автозалива", callback_data=f"vid:cancel:{job_id}")]]
                ),
            )
        except Exception as tg_exc:
            log.warning("Telegram notify after auto render launch failed for #%d: %s", job_id, tg_exc)
        return True

    async def _continue_pitch_auto_after_render(self, bot: Bot, chat_id: int, job_id: int) -> bool:
        """После авто-рендера «✨ Живой ритм» автоматически заливает готовый MP4 в YouTube Shorts."""
        job = await self.st.get_video_job(job_id)
        if not job or job.state != "done":
            return False
        ov = job.job_overrides()
        if str(ov.get("__pitch_auto_mode") or "") != "rhythm_yt":
            return False
        if str(ov.get("__pitch_auto_status") or "") != "running_render":
            return False
        if hasattr(self.st, "get_setting"):
            if (await self.st.get_setting("video_pitch_auto_youtube", "1")).strip() == "0":
                return False
        res = await self.auto_upload_job_to_youtube(bot, chat_id, job_id, privacy_status="public")
        return bool(res.get("ok"))

    async def auto_upload_job_to_youtube(
        self,
        bot: Bot,
        chat_id: int,
        job_id: int,
        *,
        privacy_status: str = "public",
    ) -> dict[str, Any]:
        """Идемпотентная автозагрузка готового ролика на YouTube Shorts (Zero-HIL контур питчера)."""
        # M1: синхронный захват in-process замка ДО первого await!
        if job_id in _YT_UPLOADING_JOBS:
            return {"ok": False, "reason": "already_uploading"}
        _YT_UPLOADING_JOBS.add(job_id)
        try:
            job = await self.st.get_video_job(job_id)
            if not job or job.state != "done":
                return {"ok": False, "reason": "not_done"}
            if not self._is_superadmin(job.user_id):
                return {"ok": False, "reason": "not_admin"}
            ov = job.job_overrides()
            if str(ov.get("__pitch_auto_status") or "") == "cancelled":
                return {"ok": False, "reason": "cancelled"}
            if _is_job_claim_disputed(ov, job.script_dict()):
                await self.st.set_pitch_auto_status_atomic(job_id, "paused_disputed")
                return {"ok": False, "reason": "disputed"}

            existing_yt = await _find_existing_yt_upload(self.st, job)
            if existing_yt is not None:
                await self.st.set_pitch_auto_status_atomic(job_id, "uploaded_yt")
                return {"ok": True, "already_uploaded": True, **existing_yt}

            mp4_p = _job_mp4_path(job)
            if mp4_p is None:
                await self.st.set_pitch_auto_status_atomic(job_id, "upload_failed")
                try:
                    await bot.send_message(chat_id, f"⚠️ Автозагрузка Видео #{job_id}: MP4 не найден на диске.")
                except Exception:
                    pass
                return {"ok": False, "reason": "mp4_missing"}

            # M1 + H3: атомарный CAS `running_render -> uploading_yt` в SQLite под BEGIN IMMEDIATE
            claimed_up, claim_reason = await self.st.set_pitch_auto_status_atomic(
                job_id,
                "uploading_yt",
                allowed_from_statuses=("running_render",),
                expected_states=("done",),
            )
            if not claimed_up:
                return {"ok": False, "reason": claim_reason}

            latest_pre = await self.st.get_video_job(job_id) or job
            meta_yt = _resolve_job_yt_meta(latest_pre)
            eff_priv = privacy_status if privacy_status in ("public", "private", "unlisted") else "public"
            try:
                up_res = await asyncio.to_thread(
                    youtube_upload.upload_video_to_youtube,
                    mp4_p,
                    title=meta_yt["title"],
                    description=meta_yt["description"],
                    tags=meta_yt["tags"],
                    privacy_status=eff_priv,
                    category_id=meta_yt["category_id"],
                    default_language=meta_yt["default_language"],
                )
            except Exception as exc:
                log.warning("Zero-HIL YouTube auto-upload failed for job #%s: %s", job_id, exc)
                await self.st.set_pitch_auto_status_atomic(job_id, "upload_failed")
                try:
                    await bot.send_message(
                        chat_id,
                        f"❌ <b>Автозагрузка Видео #{job_id} в YouTube не удалась:</b>\n"
                        f"<code>{html.escape(str(exc)[:320])}</code>\n"
                        "Можно залить вручную кнопкой ниже:",
                        parse_mode="HTML",
                        reply_markup=_kb_youtube_upload_preview(job_id),
                    )
                except Exception:
                    pass
                return {"ok": False, "reason": "upload_error", "error": str(exc)}

            await self.st.set_pitch_auto_status_atomic(
                job_id,
                "uploaded_yt",
                extra_overrides={"__yt_video_id": str(up_res["video_id"]), "__yt_card_msg_id": None},
            )
            try:
                await self.st.upsert_video_publication(
                    job_id,
                    "shorts",
                    url=str(up_res["url"]),
                )
            except Exception as pub_exc:
                log.warning("upsert_video_publication after auto YT upload failed for #%s: %s", job_id, pub_exc)

            await self._notify_pitch_batch_sync(bot, chat_id, ov.get("__pitch_batch_id"))

            audit_note = (
                "\nℹ️ <i>Google поставил статус <b>private</b> (ограничение неаудированного OAuth) — открой YouTube Studio по ссылке ниже.</i>"
                if up_res.get("locked_private_by_audit")
                else ""
            )
            try:
                await bot.send_message(
                    chat_id,
                    f"🤖✅ <b>Zero-HIL: Видео #{job_id} автоматически загружено в YouTube Shorts!</b>\n\n"
                    f"📌 <b>{html.escape(str(up_res['title']))}</b>\n"
                    f"🔒 Статус: <code>{html.escape(str(up_res['privacy_status']))}</code>\n"
                    f"▶️ <a href=\"{html.escape(str(up_res['url']))}\">Открыть Shorts</a> · "
                    f"🛠 <a href=\"{html.escape(str(up_res['studio_url']))}\">YouTube Studio</a>\n"
                    f"🔁 Связано с <code>/vloop</code> автоматически.{audit_note}",
                    parse_mode="HTML",
                    disable_web_page_preview=True,
                )
            except Exception as tg_exc:
                log.warning("Telegram notify after YouTube auto-upload failed for #%d: %s", job_id, tg_exc)
            return {"ok": True, **up_res}
        finally:
            _YT_UPLOADING_JOBS.discard(job_id)

    async def trigger_due_pitch_auto_jobs(
        self,
        bot: Bot,
        *,
        now_utc: datetime | None = None,
    ) -> list[dict[str, Any]]:
        """Проверяет питч-черновики с истёкшим 90-минутным окном отмены (а также доводит прерванные рестартом шаги)."""
        now = now_utc or datetime.now(timezone.utc)
        if await self.st.list_busy_video_jobs():
            return []
        if hasattr(self.st, "list_due_pitch_auto_jobs"):
            candidates = await self.st.list_due_pitch_auto_jobs(limit=25)
        elif hasattr(self.st, "list_video_jobs_in_states"):
            candidates = await self.st.list_video_jobs_in_states(("done", "preview_ready", "script_edit"), limit=25)
        else:
            return []

        triggered: list[dict[str, Any]] = []
        runnable: list[store.VideoJob] = []
        # Быстрый проход без запуска воркеров: снимаем `disputed`, просроченные `expired` и зависшие после рестарта `uploading_yt`
        for job in candidates:
            ov = job.job_overrides()
            if str(ov.get("__pitch_auto_mode") or "") != "rhythm_yt":
                continue
            status = str(ov.get("__pitch_auto_status") or "").strip()
            raw_chat = ov.get("__pitch_auto_chat_id")
            target_chat = int(raw_chat) if str(raw_chat or "").lstrip("-").isdigit() else int(job.user_id or self.admin_id)

            if _is_job_claim_disputed(ov, job.script_dict()) and status in ("armed", "running_preview", "running_render"):
                await self.st.set_pitch_auto_status_atomic(
                    job.id, "paused_disputed", allowed_from_statuses=("armed", "running_preview", "running_render")
                )
                await self._notify_pitch_batch_sync(bot, target_chat, ov.get("__pitch_batch_id"))
                continue

            # M6: если рестарт сервиса застал задачу ровно в `uploading_yt`, вслепую НЕ дублируем на YouTube!
            if job.state == "done" and status == "uploading_yt":
                if job.id in _YT_UPLOADING_JOBS:
                    continue
                existing_yt = await _find_existing_yt_upload(self.st, job)
                if existing_yt is not None:
                    await self.st.set_pitch_auto_status_atomic(job.id, "uploaded_yt")
                    continue
                changed_int, _ = await self.st.set_pitch_auto_status_atomic(
                    job.id, "upload_interrupted", allowed_from_statuses=("uploading_yt",)
                )
                if changed_int:
                    try:
                        await bot.send_message(
                            target_chat,
                            f"⚠️ <b>Видео #{job.id}:</b> сервис перезапустился во время загрузки в YouTube. "
                            "Автоповтор отключён, чтобы не создать дубль — проверь YouTube Studio или залей кнопкой ниже:",
                            parse_mode="HTML",
                            reply_markup=_kb_youtube_upload_preview(job.id),
                        )
                    except Exception:
                        pass
                continue

            if job.state == "script_edit" and status == "armed":
                dl_dt = _parse_iso_utc(ov.get("__pitch_auto_deadline_utc"))
                if dl_dt is not None and (now - dl_dt) > timedelta(minutes=MAX_PITCH_AUTO_OVERDUE_MINUTES):
                    await self.st.set_pitch_auto_status_atomic(
                        job.id, "expired", allowed_from_statuses=("armed",)
                    )
                    continue

            runnable.append(job)

        for job in runnable:
            ov = job.job_overrides()
            status = str(ov.get("__pitch_auto_status") or "").strip()
            raw_chat = ov.get("__pitch_auto_chat_id")
            target_chat = int(raw_chat) if str(raw_chat or "").lstrip("-").isdigit() else int(job.user_id or self.admin_id)

            next_retry_dt = _parse_iso_utc(ov.get("__pitch_auto_next_retry_utc"))
            if next_retry_dt is not None and now < next_retry_dt:
                continue

            # 1. Доводка после рестарта сервиса: готовый рендер -> YouTube upload
            if job.state == "done" and status == "running_render":
                up_res = await self.auto_upload_job_to_youtube(bot, target_chat, job.id, privacy_status="public")
                triggered.append({"job_id": job.id, "stage": "auto_upload_youtube", "ok": bool(up_res.get("ok"))})
                if up_res.get("ok"):
                    break
                continue

            # 2. Доводка после рестарта сервиса: готовое превью -> рендер «✨ Живой ритм»
            if job.state == "preview_ready" and status == "running_preview":
                ren_ok = await self._continue_pitch_auto_after_preview(bot, target_chat, job.id)
                triggered.append({"job_id": job.id, "stage": "auto_render_rhythm", "ok": ren_ok})
                if ren_ok:
                    break
                continue

            # 3. Истечение 90-минутного окна вето на Шаге 1 (`script_edit`) -> запуск превью!
            if job.state == "script_edit" and status == "armed":
                dl_dt = _parse_iso_utc(ov.get("__pitch_auto_deadline_utc"))
                if dl_dt is None or now < dl_dt:
                    continue
                # M2: защита от протухших черновиков (например, если бот был выключен дольше 3 часов после дедлайна)
                if (now - dl_dt) > timedelta(minutes=MAX_PITCH_AUTO_OVERDUE_MINUTES):
                    await self.st.set_pitch_auto_status_atomic(
                        job.id, "expired", allowed_from_statuses=("armed",)
                    )
                    continue

                veto_m = int(ov.get("__pitch_auto_veto_min") or DEFAULT_PITCH_AUTO_VETO_MINUTES)
                claimed_prev, _ = await self.st.set_pitch_auto_status_atomic(
                    job.id,
                    "running_preview",
                    allowed_from_statuses=("armed",),
                    expected_states=("script_edit",),
                )
                if not claimed_prev:
                    continue

                started_prev = await self.start_preview_step(bot, target_chat, job.id)
                if not started_prev:
                    fresh_fail_j = await self.st.get_video_job(job.id)
                    if fresh_fail_j and fresh_fail_j.state == "script_edit":
                        await self._record_auto_retry_or_fail(
                            bot,
                            target_chat,
                            fresh_fail_j,
                            restore_status="armed",
                            allowed_from_statuses=("running_preview", "auto_failed"),
                            step_label="превью (озвучка + кадры)",
                            now_utc=now,
                        )
                    triggered.append({"job_id": job.id, "stage": "auto_start_preview", "ok": False})
                    continue

                if hasattr(self.st, "patch_video_job_overrides_atomic"):
                    await self.st.patch_video_job_overrides_atomic(
                        job.id, {"__pitch_auto_retries": "0", "__pitch_auto_next_retry_utc": None}
                    )
                after_p_j = await self.st.get_video_job(job.id)
                after_p_st = str((after_p_j.job_overrides() if after_p_j else {}).get("__pitch_auto_status") or "")
                if after_p_st in ("cancelled", "disarmed", "manual_takeover"):
                    triggered.append({"job_id": job.id, "stage": "auto_start_preview", "ok": False})
                    continue
                if ov.get("__pitch_event_key") and hasattr(self.st, "record_video_pitch_decision"):
                    try:
                        raw_bid = str(ov.get("__pitch_batch_id") or "")
                        await self.st.record_video_pitch_decision(
                            batch_id=int(raw_bid) if raw_bid.isdigit() else None,
                            event_key=str(ov.get("__pitch_event_key") or ""),
                            decision="accepted",
                            tweet_id=str(ov.get("__pitch_tweet_id") or ""),
                            author=str(ov.get("__pitch_author") or ""),
                            url=str(ov.get("__pitch_url") or ""),
                            reason=f"auto_{veto_m}m_no_veto",
                            headline=str(ov.get("__pitch_headline") or "")[:180],
                            job_id=job.id,
                        )
                    except Exception:
                        pass

                if job.card_msg_id and hasattr(bot, "edit_message_reply_markup"):
                    try:
                        await bot.edit_message_reply_markup(
                            chat_id=target_chat,
                            message_id=int(job.card_msg_id),
                            reply_markup=None,
                        )
                    except Exception:
                        pass

                try:
                    await bot.send_message(
                        target_chat,
                        f"🤖 <b>Видео #{job.id}:</b> прошло {veto_m} мин без отмены — запускаю Zero-HIL сборку "
                        f"(озвучка + кадры → <b>✨ Живой ритм</b> → <b>YouTube Shorts</b>)…",
                        parse_mode="HTML",
                        reply_markup=InlineKeyboardMarkup(
                            inline_keyboard=[[InlineKeyboardButton(text="🛑 Отмена автосборки", callback_data=f"vid:cancel:{job.id}")]]
                        ),
                    )
                except Exception as tg_exc:
                    log.warning("Telegram notify after auto preview launch failed for #%d: %s", job.id, tg_exc)

                triggered.append({"job_id": job.id, "stage": "auto_start_preview", "ok": True})
                break

        return triggered

    async def start_dub_en_step(
        self,
        bot: Bot,
        chat_id: int,
        job_id: int,
        *,
        caller_uid: int | None = None,
        force_vlm_override: bool = False,
    ) -> bool:
        """Запускает EN-дубль готового RU-видео (`done -> dubbing_en -> done`, `$0.00` Flux / `$0.00` scene)."""
        job0 = await self.st.get_video_job(job_id)
        eff_uid = int(caller_uid if caller_uid is not None else chat_id)
        if not job0 or (job0.user_id != eff_uid and not (self.admin_id > 0 and eff_uid == self.admin_id)):
            await bot.send_message(chat_id, f"⚠️ Задача #{job_id} не найдена.")
            return False
        vlm_blocked_en, vlm_issues_en = _vlm_gate_state(job0)
        if vlm_blocked_en and not force_vlm_override:
            iss_en = "; ".join(vlm_issues_en[:3]) or "VLM QC failed"
            await bot.send_message(
                chat_id,
                f"🔴 <b>Видео #{job_id}: EN-дубль заблокирован (VLM FAIL на исходной сцене)</b>\n"
                f"<i>{html.escape(iss_en[:240])}</i>\n"
                f"Сначала пересобери сцену или явно подтверди сборку.",
                parse_mode="HTML",
                reply_markup=_kb_preview_ready(job_id, theme=getattr(job0, "theme", "dark"), vlm_fail=True, rev=max(1, _get_card_rev(job0))),
            )
            return False
        wd0 = Path(job0.work_dir) if job0.work_dir else None
        cached_en_mp4 = (wd0 / "final_en.mp4") if wd0 else None
        if job0.state == "done" and cached_en_mp4 and cached_en_mp4.is_file() and cached_en_mp4.stat().st_size > 10_000:
            meta_p = wd0 / "en" / "dub_en_meta.json"
            meta = _try_read_json(meta_p) or {}
            xc = str(meta.get("x_caption_en") or "").strip()
            cap = (
                f"🇬🇧 <b>EN-дубль #{job_id} (из кэша · $0.00)</b>\n"
                f"• {float(meta.get('duration_s') or 0):.2f}с · "
                f"{cached_en_mp4.stat().st_size / (1024 * 1024):.2f} МБ · 1080×1920 @ 30fps"
            )
            if xc:
                cap += f"\n\n<b>X caption:</b>\n<code>{html.escape(xc[:260])}</code>"
            await bot.send_video(
                chat_id,
                video=FSInputFile(str(cached_en_mp4)),
                width=1080,
                height=1920,
                duration=int(round(float(meta.get("duration_s") or 22))),
                supports_streaming=True,
                caption=cap,
                parse_mode="HTML",
            )
            return True

        async def _notify(txt: str) -> None:
            await bot.send_message(chat_id, txt)

        ok, att, unit_name, res_path = await self._claim_or_notify(
            job_id, ("done",), "dubbing_en", "duben", _notify
        )
        if not ok:
            return False

        job = await self.st.get_video_job(job_id)
        assert job is not None
        wd = Path(job.work_dir)
        live = _is_live_tts_enabled()
        await bot.send_message(
            chat_id,
            f"🇬🇧 Видео #{job_id}: перевожу сценарий в EN, озвучиваю <code>clone_clean</code>"
            f"{'' if live else ' [MOCK $0]'} (<b>$0.00 Flux, $0.00 scene</b>) и рендерю <code>final_en.mp4</code>…",
            parse_mode="HTML",
        )
        payload = {
            "tts_model": job.tts_model or DEFAULT_TTS_MODEL,
            "voice_key": _resolve_job_voice_key(job),
            "voice_profile": "clone_clean",
            "pad_rel_db": PAD_REL_DB,
            "use_opus": self.use_opus,
            "timeout_s": 120,
        }
        try:
            async with GLOBAL_WORKER_SEM:
                await self.runner.launch(
                    unit_name=unit_name,
                    step="dub-en",
                    work_dir=wd,
                    request_payload=payload,
                    result_path=res_path,
                    private_network=False,
                    live_tts=live,
                    memory_max="768M",
                    runtime_max_sec=360,
                )
        except Exception as exc:
            await self.st.update_video_job_if_state(
                job_id, ("dubbing_en",), state="done", unit_name="", error_text=str(exc)[:350]
            )
            await bot.send_message(
                chat_id,
                f"⚠️ EN-дубль #{job_id}: не удалось запустить шаг <code>dub-en</code> ({html.escape(str(exc)[:200])}).",
                parse_mode="HTML",
                reply_markup=_kb_done(job_id, has_en=False, has_cover=_job_cover_path(job) is not None),
            )
            return False

        _track_task(self._await_dub_en(bot, chat_id, job_id, att, unit_name, res_path, stage="dub"))
        return True

    async def _await_dub_en(
        self,
        bot: Bot,
        chat_id: int,
        job_id: int,
        attempt: int,
        unit_name: str,
        res_path: Path,
        *,
        stage: str = "dub",
        dub_meta: dict[str, Any] | None = None,
    ) -> None:
        try:
            job = await self.st.get_video_job(job_id)
            if not job or job.state != "dubbing_en":
                return
            wd = Path(job.work_dir)
            en_dir = wd / "en"
            meta = dict(dub_meta or (_try_read_json(en_dir / "dub_en_meta.json") or {}))

            if stage == "dub":
                res = await self.runner.wait_result(unit_name, res_path, max_wait_s=420.0)
                tts_cost = float(res.get("cost_usd") or 0.0)
                tts_chars = int(res.get("tts_chars") or 0)
                if tts_cost > 0 or (tts_chars > 0 and not res.get("tts_cached")):
                    await self.st.record_cost(
                        job.channel_id or 0,
                        job.user_id,
                        bool(res.get("ok")),
                        0, 0, 0,
                        cost_usd=tts_cost,
                        kind="video_tts_en",
                        chars=tts_chars,
                    )
                    if tts_cost > 0:
                        await self.st.add_video_job_cost(job_id, tts_cost)
                job = await self.st.get_video_job(job_id)
                if not job or job.state != "dubbing_en":
                    return
                if not res.get("ok"):
                    err = str(res.get("error") or "Сбой EN-дубля")[:350]
                    await self.st.update_video_job_if_state(
                        job_id, ("dubbing_en",), state="done", unit_name="", error_text=err
                    )
                    await bot.send_message(
                        chat_id,
                        f"⚠️ EN-дубль #{job_id}: {html.escape(err)}",
                        parse_mode="HTML",
                        reply_markup=_kb_done(
                            job_id, has_en=(wd / "final_en.mp4").is_file(), has_cover=_job_cover_path(job) is not None
                        ),
                    )
                    return
                meta = dict(res)
                # Шаг 2 (офлайн Chromium, PrivateNetwork=yes, ReadWritePaths=wd/en): preflight-sheet
                pf_unit = f"essvid-{job_id}-dubensh-{attempt}"
                pf_res_p = en_dir / f"res_{pf_unit}.json"
                await self.st.update_video_job_if_state(
                    job_id, ("dubbing_en",), unit_name=pf_unit, result_path=str(pf_res_p)
                )
                async with GLOBAL_WORKER_SEM:
                    await self.runner.launch(
                        unit_name=pf_unit,
                        step="preflight-sheet",
                        work_dir=en_dir,
                        request_payload={"scene_source": "sonnet_dub_en", "out_image": str(en_dir / "contact_sheet_12_en.jpg")},
                        result_path=pf_res_p,
                        private_network=True,
                        memory_max="1024M",
                        runtime_max_sec=300,
                    )
                unit_name, res_path, stage = pf_unit, pf_res_p, "sheet"

            if stage == "sheet":
                sh_res = await self.runner.wait_result(unit_name, res_path, max_wait_s=340.0)
                job = await self.st.get_video_job(job_id)
                if not job or job.state != "dubbing_en":
                    return
                if not sh_res.get("ok"):
                    pf_info = sh_res.get("preflight") or {}
                    errs = "; ".join(str(x) for x in (pf_info.get("errors") or [sh_res.get("error") or "preflight failed"]))[:320]
                    await self.st.update_video_job_if_state(
                        job_id, ("dubbing_en",), state="done", unit_name="", error_text=errs
                    )
                    await bot.send_message(
                        chat_id,
                        f"⚠️ EN-дубль #{job_id}: preflight не прошёл (озвучка EN сохранена в кэше, повтор $0.00): <code>{html.escape(errs)}</code>",
                        parse_mode="HTML",
                        reply_markup=_kb_done(job_id, has_en=False, has_cover=_job_cover_path(job) is not None),
                    )
                    return
                # Шаг 3 (офлайн Chromium, PrivateNetwork=yes, ReadWritePaths=wd/en): render en/final_en.mp4
                r_unit = f"essvid-{job_id}-dubenr-{attempt}"
                r_res_p = en_dir / f"res_{r_unit}.json"
                en_out_mp4 = en_dir / "final_en.mp4"
                await self.st.update_video_job_if_state(
                    job_id, ("dubbing_en",), unit_name=r_unit, result_path=str(r_res_p)
                )
                async with GLOBAL_WORKER_SEM:
                    await self.runner.launch(
                        unit_name=r_unit,
                        step="render",
                        work_dir=en_dir,
                        request_payload={"out_mp4": str(en_out_mp4), "crf": 18, "preset": "medium"},
                        result_path=r_res_p,
                        private_network=True,
                        memory_max="1024M",
                        runtime_max_sec=540,
                    )
                unit_name, res_path, stage = r_unit, r_res_p, "render"

            if stage == "render":
                r_res = await self.runner.wait_result(unit_name, res_path, max_wait_s=750.0)
                job = await self.st.get_video_job(job_id)
                if not job or job.state != "dubbing_en":
                    return
                if not r_res.get("ok"):
                    err = str(r_res.get("error") or "Сбой рендера EN MP4")[:320]
                    await self.st.update_video_job_if_state(
                        job_id, ("dubbing_en",), state="done", unit_name="", error_text=err
                    )
                    await bot.send_message(
                        chat_id,
                        f"⚠️ EN-дубль #{job_id}: сбой рендера (TTS в кэше, повтор $0.00): {html.escape(err)}",
                        parse_mode="HTML",
                        reply_markup=_kb_done(job_id, has_en=False, has_cover=_job_cover_path(job) is not None),
                    )
                    return
                src_mp4 = Path(str(r_res.get("mp4_path") or (en_dir / "final_en.mp4")))
                final_en = wd / "final_en.mp4"
                if src_mp4.is_file() and src_mp4.resolve() != final_en.resolve():
                    tmp_dst = wd / f".final_en.tmp.{os.getpid()}.mp4"
                    shutil.copy2(src_mp4, tmp_dst)
                    os.replace(tmp_dst, final_en)
                if not final_en.is_file():
                    raise FileNotFoundError("final_en.mp4 missing after render")
                info = r_res.get("render") or {}
                loud = info.get("loudness") or {}
                en_cost = float(meta.get("cost_usd") or 0.0)
                xc = str(meta.get("x_caption_en") or "").strip()
                cap = (
                    f"🇬🇧 <b>EN-дубль #{job_id} готов</b>\n"
                    f"• {float(info.get('duration_s') or meta.get('duration_s') or 0):.2f}с · "
                    f"{final_en.stat().st_size / (1024 * 1024):.2f} МБ · 1080×1920 @ {info.get('fps', 30)}fps\n"
                    f"• Звук: {loud.get('integrated_lufs', '-14.0')} LUFS / TP {loud.get('true_peak_dbfs', '-1.5')} dBFS\n"
                    f"• Расход EN: TTS <b>${en_cost:.4f}</b>{' (кэш)' if meta.get('tts_cached') else ''} · Flux <b>$0.00</b> · Scene <b>$0.00</b>"
                )
                if xc:
                    cap += f"\n\n<b>X caption:</b>\n<code>{html.escape(xc[:260])}</code>"
                await bot.send_video(
                    chat_id,
                    video=FSInputFile(str(final_en)),
                    width=1080,
                    height=1920,
                    duration=int(round(float(info.get("duration_s") or meta.get("duration_s") or 22))),
                    supports_streaming=True,
                    caption=cap,
                    parse_mode="HTML",
                )
                await self.st.update_video_job_if_state(
                    job_id, ("dubbing_en",), state="done", unit_name="", error_text=""
                )
        except Exception as exc:
            log.exception("_await_dub_en failed for job #%d", job_id)
            await self.st.update_video_job_if_state(
                job_id, ("dubbing_en",), state="done", unit_name="", error_text=str(exc)[:350]
            )
            try:
                has_en_f = bool(job and job.work_dir and (Path(job.work_dir) / "final_en.mp4").is_file())
                await bot.send_message(
                    chat_id,
                    f"⚠️ EN-дубль #{job_id}: ошибка ({html.escape(str(exc)[:200])}). Можно повторить (TTS кэшируется).",
                    parse_mode="HTML",
                    reply_markup=_kb_done(job_id, has_en=has_en_f, has_cover=_job_cover_path(job) is not None),
                )
            except Exception:
                pass

    async def start_essay_branch(self, message: Message, uid: int, job_id: int) -> None:
        job = await self.st.get_video_job(job_id)
        if not job:
            await message.answer("⚠️ Задача не найдена.")
            return
        chans = await self.list_channels_cb(uid)
        if not chans:
            await self.st.update_video_job(job_id, state="choose_format")
            await message.answer(
                "У тебя нет подключённых каналов для разбора-эссе — можно собрать 🎬 Видеоролик:",
                reply_markup=_kb_choose_format(job_id),
            )
            return
        if len(chans) == 1:
            ch = chans[0]
            await self.st.update_video_job(job_id, state="routed_essay", channel_id=ch.channel_id)
            await self.run_essay_cb(message, uid, ch.channel_id, job.source_text)
            return
        rows = [
            [InlineKeyboardButton(
                text=f"📝 {c.title} ({c.niche})"[:50],
                callback_data=f"vid:ech:{job_id}:{c.channel_id}",
            )]
            for c in chans[:12]
        ]
        rows.append([InlineKeyboardButton(text="✖ Отмена", callback_data=f"vid:cancel:{job_id}")])
        await message.answer(
            f"📝 Выбери канал для разбора по теме #{job_id}:\n<i>{html.escape(_safe_excerpt(job.source_text, 160))}</i>",
            parse_mode="HTML",
            reply_markup=InlineKeyboardMarkup(inline_keyboard=rows),
        )

    async def handle_grouped_input(self, messages: list[Message]) -> None:
        """Единая точка маршрутизации после `media_group_id` debounce."""
        if not messages:
            return
        primary = messages[0]
        user_obj = primary.from_user
        uid = int(user_obj.id) if user_obj and getattr(user_obj, "id", None) else 0
        if not user_obj or not self.is_video_user(user_obj) or primary.chat.type != "private":
            return
        if uid != self.admin_id and getattr(user_obj, "username", None):
            await self.st.bind_video_tester_uid(user_obj.username, uid)
        if getattr(user_obj, "username", None):
            await self.st.set_video_user_prefs(uid, username=user_obj.username)

        texts = [
            (m.text or m.caption or "").strip()
            for m in messages
            if (m.text or m.caption or "").strip()
        ]
        raw_text = "\n\n".join(texts).strip()
        has_photos = any(bool(m.photo) for m in messages)
        is_forwarded = any(getattr(m, "forward_origin", None) is not None for m in messages)
        if self._is_superadmin(uid) and hasattr(self.st, "register_pitch_sources_from_text"):
            entity_urls: list[str] = []
            for m_ent in messages:
                for ent in (*(getattr(m_ent, "entities", None) or ()), *(getattr(m_ent, "caption_entities", None) or ())):
                    u_ent = str(getattr(ent, "url", "") or "").strip()
                    if u_ent:
                        entity_urls.append(u_ent)
            owner_url_blob = f"{raw_text}\n" + "\n".join(entity_urls) if entity_urls else raw_text
            if owner_url_blob and re.search(r"(?<![A-Za-z0-9-])(?:x|twitter|fxtwitter|vxtwitter|fixupx)\.com/", owner_url_blob, re.I):
                try:
                    await self.st.register_pitch_sources_from_text(owner_url_blob, added_by="owner_link")
                except Exception as exc_ps:
                    log.warning("register_pitch_sources_from_text failed: %s", exc_ps)

        # 1. Явные префиксы `/v` и `/e` (включая подпись к первому фото альбома!)
        m_pref = _PREFIX_CMD_RE.match(raw_text)
        if m_pref:
            cmd_name = m_pref.group(1).lower()
            rest = (m_pref.group(2) or "").strip()
            if not rest and not has_photos:
                usage = "/v <новость или идея>" if cmd_name == "v" else "/e <новость или идея>"
                await primary.answer(f"Укажи текст или приложи фото с подписью: <code>{usage}</code>", parse_mode="HTML")
                return
            jid = await self.st.create_video_job(
                user_id=uid,
                source_msg_id=primary.message_id,
                source_text=rest or "[Пересланное фото без подписи]",
                state="choose_format",
            )
            wd = self.make_work_dir(jid)
            saved = await self.download_photos(primary.bot, messages, wd) if has_photos else []
            await self.st.update_video_job(jid, work_dir=str(wd), media_json=json.dumps(saved, ensure_ascii=False))
            created_v_job = await self.st.get_video_job(jid)
            if created_v_job is not None:
                await self._ensure_job_user_defaults(
                    created_v_job,
                    username=getattr(user_obj, "username", None) or "",
                )
            if cmd_name == "v":
                await self.start_script_step(primary.bot, primary.chat.id, jid)
            else:
                await self.start_essay_branch(primary, uid, jid)
            return

        # Другие слэш-команды в общий обработчик не пускаем
        if raw_text.startswith("/"):
            return
        if not raw_text and not has_photos:
            return

        # 2. Пересланное сообщение / пересланный альбом -> ВСЕГДА новая задача (`choose_format`, $0.00)
        if is_forwarded:
            await self._create_choose_format_job(primary, messages, uid, raw_text, has_photos)
            return

        # 3. Reply на карточку задачи -> правка ИМЕННО этой задачи (фильтруя пустые «ок»/«👍»)
        reply_to = primary.reply_to_message
        if reply_to is not None:
            yt_job = await self._find_job_by_yt_card_msg(uid, reply_to.message_id)
            if yt_job is not None and raw_text and not has_photos:
                meta_cur = _resolve_job_yt_meta(yt_job)
                new_t, new_d = youtube_upload.parse_yt_meta_edit(raw_text, meta_cur["title"], meta_cur["description"])
                sent_yt = await primary.answer(
                    _format_youtube_upload_preview(yt_job.id, new_t, new_d, note="✅ Название и описание обновлены."),
                    parse_mode="HTML",
                    reply_markup=_kb_youtube_upload_preview(yt_job.id),
                )
                if hasattr(self.st, "patch_video_job_overrides_atomic"):
                    await self.st.patch_video_job_overrides_atomic(
                        yt_job.id,
                        {
                            "__yt_title": new_t,
                            "__yt_desc": new_d,
                            "__yt_card_msg_id": str(sent_yt.message_id),
                        },
                    )
                else:
                    ov_yt = yt_job.job_overrides()
                    ov_yt["__yt_title"] = new_t
                    ov_yt["__yt_desc"] = new_d
                    ov_yt["__yt_card_msg_id"] = str(sent_yt.message_id)
                    await self.st.update_video_job(yt_job.id, job_overrides_json=json.dumps(ov_yt, ensure_ascii=False))
                return
            replied_job = await self.st.get_video_job_by_card_msg(uid, reply_to.message_id)
            if replied_job is not None and replied_job.state == "needs_source_text":
                if raw_text and not has_photos and _ACK_NOISE_RE.match(raw_text):
                    await primary.answer(
                        f"🔒 Пришли текст поста или скриншот для задачи <b>#{replied_job.id}</b>.",
                        parse_mode="HTML",
                    )
                    return
                await self._supply_missing_source_and_retry(primary, messages, replied_job, raw_text, has_photos)
                return
            if replied_job is not None and replied_job.state in ("scripting", "previewing", "rendering", "revoicing", "dubbing_en"):
                await primary.answer(
                    f"⏳ Задача <b>#{replied_job.id}</b> сейчас в работе (<code>{replied_job.state}</code>) — дождись окончания текущего шага.",
                    parse_mode="HTML",
                )
                return
            if replied_job is not None and replied_job.state in ("script_edit", "preview_ready", "scene_failed", "done"):
                if _ACK_NOISE_RE.match(raw_text):
                    await primary.answer(
                        f"👍 Задача <b>#{replied_job.id}</b> ждёт кнопку или содержательную правку.",
                        parse_mode="HTML",
                    )
                    return
                await self._apply_text_edit_to_job(primary, replied_job, raw_text)
                return

        # 3b. Если у пользователя сейчас крутится активная генерация/рендер, а он прислал текстовую правку без reply и без URL — отбиваем без создания дубля задачи!
        if raw_text and not has_photos and not _URL_STRIP_RE.search(raw_text):
            busy_jobs = [bj for bj in await self.st.list_busy_video_jobs() if bj.user_id == uid]
            if busy_jobs:
                bj0 = busy_jobs[-1]
                await primary.answer(
                    f"⏳ Задача <b>#{bj0.id}</b> сейчас в работе (<code>{bj0.state}</code>) — дождись окончания перед правкой.",
                    parse_mode="HTML",
                )
                return

        # 4. Обычное сообщение БЕЗ reply (< 30 мин): дополняет `needs_source_text` (в т.ч. фото)
        #    или правит активную задачу `script_edit` / `preview_ready` (только текст без фото).
        active_job = await self.st.get_latest_active_video_job(uid, max_age_minutes=ACTIVE_EDIT_WINDOW_MIN)
        if active_job is not None and active_job.state == "needs_source_text":
            if raw_text and not has_photos and _ACK_NOISE_RE.match(raw_text):
                await primary.answer(
                    f"🔒 Задача <b>#{active_job.id}</b> ждёт текст/скриншот (или нажми ✖ Отмена).",
                    parse_mode="HTML",
                    reply_markup=_kb_retry_step(active_job.id, "script", label="🔄 Повторить"),
                )
                return
            await self._supply_missing_source_and_retry(primary, messages, active_job, raw_text, has_photos)
            return
        if raw_text and not has_photos and active_job is not None:
            if _ACK_NOISE_RE.match(raw_text):
                await primary.answer(
                    f"👍 Активная задача <b>#{active_job.id}</b> ({active_job.state}) ждёт кнопку "
                    f"или правку. Для новой темы — перешли пост или напиши <code>/v ...</code>.",
                    parse_mode="HTML",
                )
                return
            await self._apply_text_edit_to_job(primary, active_job, raw_text)
            return

        # 5. Иначе новая задача -> выбор формата ($0.00)
        await self._create_choose_format_job(primary, messages, uid, raw_text, has_photos)

    async def _find_job_by_yt_card_msg(self, user_id: int, msg_id: int) -> store.VideoJob | None:
        if not msg_id:
            return None
        try:
            recent = await self.st.list_recent_video_jobs(limit=25)
        except Exception:
            return None
        mid_s = str(int(msg_id))
        for j in recent:
            if j.user_id != user_id:
                continue
            ov = j.job_overrides()
            if str(ov.get("__yt_card_msg_id") or "") == mid_s:
                return j
        return None

    async def _supply_missing_source_and_retry(
        self,
        primary: Message,
        messages: list[Message],
        job: store.VideoJob,
        raw_text: str,
        has_photos: bool,
    ) -> None:
        wd = Path(job.work_dir) if job.work_dir else self.make_work_dir(job.id)
        existing_media = job.media_paths()
        if has_photos:
            added = await self.download_photos(primary.bot, messages, wd)
            for p in added:
                if p not in existing_media and len(existing_media) < MAX_ASSETS_PER_JOB:
                    existing_media.append(p)
        new_source = job.source_text
        if raw_text:
            new_source = f"{raw_text}\n\n{job.source_text}".strip() if job.source_text else raw_text
        await self.st.update_video_job(
            job.id,
            work_dir=str(wd),
            source_text=new_source,
            media_json=json.dumps(existing_media, ensure_ascii=False),
        )
        if has_photos and not raw_text:
            sent = await primary.answer(
                f"🖼 Скриншот сохранён в <code>ASSETS[]</code> для задачи <b>#{job.id}</b> "
                f"(всего фото: {len(existing_media)}). Пришли ещё 1–2 предложения текста/сути "
                f"ответом — и сразу соберём сценарий (сценарист не выдумывает факты с нуля).",
                parse_mode="HTML",
                reply_markup=_kb_retry_step(job.id, "script", label="🔄 Повторить"),
            )
            await self.st.update_video_job_if_state(job.id, ("needs_source_text",), card_msg_id=sent.message_id)
            return
        m_lit = _LITERAL_TEXT_RE.match(raw_text or "")
        await self.start_script_step(
            primary.bot,
            primary.chat.id,
            job.id,
            allowed_from=("needs_source_text", "choose_format", "failed"),
            literal_text=m_lit.group(1).strip() if m_lit else "",
            force_unfurl=True,
        )

    async def _create_choose_format_job(
        self,
        primary: Message,
        messages: list[Message],
        uid: int,
        raw_text: str,
        has_photos: bool,
    ) -> None:
        jid = await self.st.create_video_job(
            user_id=uid,
            source_msg_id=primary.message_id,
            source_text=raw_text or "[Фото без подписи]",
            state="choose_format",
        )
        wd = self.make_work_dir(jid)
        saved = await self.download_photos(primary.bot, messages, wd) if has_photos else []
        await self.st.update_video_job(jid, work_dir=str(wd), media_json=json.dumps(saved, ensure_ascii=False))
        created_cf_job = await self.st.get_video_job(jid)
        if created_cf_job is not None:
            await self._ensure_job_user_defaults(
                created_cf_job,
                username=getattr(primary.from_user, "username", None) or "",
            )
        photo_note = f" · 🖼 фото: {len(saved)}" if saved else ""
        sent = await primary.answer(
            f"📥 <b>Тема #{jid} сохранена</b> ($0.00{photo_note})\n"
            f"<i>{html.escape(_safe_excerpt(raw_text or '[фото]', 220))}</i>\n\n"
            f"Что собираем?",
            parse_mode="HTML",
            reply_markup=_kb_choose_format(jid),
        )
        await self.st.update_video_job(jid, card_msg_id=sent.message_id)

    async def _switch_job_media_modes(
        self,
        bot: Bot,
        chat_id: int,
        job: store.VideoJob,
        script: dict[str, Any],
        commands: list[tuple[int, str]],
        *,
        notify_err_cb: Any,
        on_noop_cb: Any = None,
    ) -> tuple[bool, dict[str, Any], list[int], bool]:
        """Единое ядро переключения сцен `Медиа N` / `ИИ N` (для текстовых команд и инлайн-кнопок).

        Возвращает `(ok, new_script, changed_nums, started_rebuild)`.
        """
        theme = _norm_theme(getattr(job, "theme", "") or script.get("theme") or "cartoon")
        if theme not in _ACTIVE_NB_THEMES:
            await notify_err_cb("ℹ️ Команды «Медиа N» и «ИИ N» работают в шаблонах " + _NB_THEME_LIST + ".")
            return False, script, [], False
        if any(mode == "source" for _, mode in commands) and _load_evidence_media(job) is None:
            await notify_err_cb(
                f"⚠️ У задачи #{job.id} нет подходящего фото, скриншота или видео источника — ставить в сцену нечего."
            )
            return False, script, [], False
        try:
            new_script, changed = _apply_scene_media_modes(script, commands)
        except IndexError as exc:
            await notify_err_cb(f"⚠️ {exc}. Напиши, например: Медиа 2")
            return False, script, [], False
        if not changed:
            nums = ", ".join(f"#{n}" for n in sorted({n for n, _ in commands}))
            if on_noop_cb is not None:
                await on_noop_cb(nums)
            else:
                await notify_err_cb(f"ℹ️ Сцена {nums} уже в этом режиме — менять нечего.")
            return False, script, [], False

        on_cards = set(_media_scene_numbers(new_script))
        rebuild_now = job.state in ("preview_ready", "scene_failed", "done") and bool(
            job.work_dir and (Path(job.work_dir) / "voice_clean_48k.wav").is_file()
        )
        to_draw: list[int] = []
        if rebuild_now:
            missing = [
                n
                for n in range(1, len(new_script["beats"]) + 1)
                if n not in on_cards and not _ai_frame_ready(job, theme, n)
            ]
            to_draw = [n for n in missing if n in changed]
            lost = [n for n in missing if n not in changed]
            if lost:
                await notify_err_cb(
                    f"⚠️ Кадры сцен {', '.join('#' + str(n) for n in lost)} уже удалены с диска. "
                    f"Сначала нажми «🔄 Кадры» на карточке #{job.id}, потом переключи медиа. Ничего не списано."
                )
                return False, script, [], False
            if job.state != "scene_failed":
                new_script.pop("last_edited_beats", None)

        _rev, ov_json = _bump_card_rev_overrides(job, script=new_script)
        edit_states = ("script_edit", "preview_ready", "scene_failed", "done")
        if not await self.st.update_video_job_if_state(
            job.id, edit_states, script_json=json.dumps(new_script, ensure_ascii=False), job_overrides_json=ov_json
        ):
            await notify_err_cb(f"⚠️ Задача #{job.id} сейчас занята — попробуй чуть позже.")
            return False, script, [], False
        _write_job_script(job, new_script)
        if rebuild_now:
            if await self.start_rebuild_scene_step(
                bot, chat_id, job.id, target_indices=to_draw, media_toggle=True
            ):
                for stale_en in Path(job.work_dir).glob("final_en*.mp4"):
                    stale_en.unlink(missing_ok=True)
                return True, new_script, changed, True
            if await self.st.update_video_job_if_state(
                job.id, edit_states, script_json=json.dumps(script, ensure_ascii=False)
            ):
                _write_job_script(job, script)
            return False, script, [], False
        return True, new_script, changed, False

    async def _apply_scene_media_commands(
        self, message: Message, job: store.VideoJob, script: dict[str, Any], commands: list[tuple[int, str]]
    ) -> None:
        """`Медиа N` ставит в сцену карточку реального медиа источника, `ИИ N` возвращает кадр Nano Banana."""
        async def _reply_err(txt: str) -> None:
            await message.answer(txt)

        ok, new_script, changed, started_rb = await self._switch_job_media_modes(
            message.bot,
            message.chat.id,
            job,
            script,
            commands,
            notify_err_cb=_reply_err,
        )
        if not ok or started_rb:
            return
        on_cards = set(_media_scene_numbers(new_script))
        ev_cur = _load_evidence_media(job)
        modes = [f"#{n} — {'медиа источника' if n in on_cards else 'ИИ-кадр'}" for n in changed]
        sent = await message.answer(
            f"✅ Сцена {', '.join(modes)} (<b>$0.00</b>, применится при сборке кадров).\n\n"
            + _format_script_card(
            job.id,
            new_script,
            assets_count=len(job.media_paths()),
            evidence_media=ev_cur,
            initial_script=job.initial_script_dict() if hasattr(job, "initial_script_dict") else None,
        ),
            parse_mode="HTML",
            reply_markup=_kb_script_edit(job.id, script=new_script, evidence_media=ev_cur),
        )
        await self.st.update_video_job_if_state(job.id, ("script_edit",), card_msg_id=sent.message_id)

    async def _apply_text_edit_to_job(self, message: Message, job: store.VideoJob, raw_text: str) -> None:
        if not raw_text:
            return
        script = job.script_dict() or {}
        init_sc_job = job.initial_script_dict() if hasattr(job, "initial_script_dict") else None
        if isinstance(script, dict) and isinstance(init_sc_job, dict):
            try:
                _ensure_twidgest_on_sys_path()
                from core.canvas_story_engine import seed_frame_provenance_from_initial  # type: ignore[import-not-found]

                seed_frame_provenance_from_initial(script, init_sc_job)
            except Exception:
                pass
        job_lang = "en" if str(getattr(job, "lang", "") or script.get("lang") or "ru").strip().lower() == "en" else "ru"

        # 1. Переключение сцены между реальным медиа источника и ИИ-кадром (`Медиа 2` / `ИИ 2`, $0.00)
        media_cmds = _parse_scene_media_commands(raw_text)
        if media_cmds and isinstance(script.get("beats"), list) and script["beats"]:
            await self._apply_scene_media_commands(message, job, script, media_cmds)
            return

        # 1a. Точные правки без модели: `Сцена N:`, `Кадр N:` и блоки, скопированные из карточки
        manual = _manual_edits().parse_manual_edits(raw_text)
        changes: dict[str, list[int]] = {}
        new_script = script
        if manual is not None and isinstance(script.get("beats"), list) and script["beats"]:
            try:
                new_script, changes = _manual_edits().apply_manual_edits(script, manual)
                if isinstance(script.get("__pitch_auto"), dict) and isinstance(new_script, dict):
                    new_script.setdefault("__pitch_auto", dict(script["__pitch_auto"]))
            except IndexError as exc:
                await message.answer(
                    f"⚠️ {html.escape(str(exc))}. Напиши, например: <code>Сцена 1: ...</code> или <code>Кадр 1: ...</code>",
                    parse_mode="HTML",
                )
                return
            # Просьбу рядом с правкой текста выполнит модель. Рядом с описанными кадрами — нет: она бы их переписала
            request = "" if manual.frames else manual.request
            skipped = " ".join(filter(None, (manual.lead, "" if request else manual.request)))
            if skipped:
                await message.answer(f"ℹ️ Беру только сами правки. Отдельно не выполнял: «{html.escape(skipped[:200])}»", parse_mode="HTML")
            if not any(changes.values()):
                if not request:
                    await message.answer(_edit_result_note(changes), parse_mode="HTML")
                    return
                raw_text = request
        else:
            request = ""

        # Изменились только кадры или заголовки (перерисовка только этих PNG за ~$0.04, $0.00 TTS!)
        if any(changes.values()) and not changes["text"]:
            edited_nums = changes["frames"]
            _new_rev, new_ov_json = _bump_card_rev_overrides(job, script=new_script)
            saved = await self.st.update_video_job_if_state(
                job.id,
                ("script_edit", "preview_ready", "scene_failed", "done"),
                script_json=json.dumps(new_script, ensure_ascii=False),
                job_overrides_json=new_ov_json,
            )
            if not saved:
                await message.answer(f"⚠️ Задача #{job.id} сейчас занята — попробуй чуть позже.")
                return
            if job.work_dir:
                wd_p = Path(job.work_dir)
                if wd_p.is_dir():
                    try:
                        tmp_sp = wd_p / "script.json.tmp"
                        tmp_sp.write_text(json.dumps(new_script, ensure_ascii=False, indent=2), encoding="utf-8")
                        os.replace(tmp_sp, wd_p / "script.json")
                    except OSError:
                        pass
            nums_s = _scene_nums(edited_nums)
            if not edited_nums:
                what = f"заголовки сцен {_scene_nums(changes['titles'])}"
                if job.state != "script_edit":
                    await message.answer(f"✅ Обновил {what} (<b>$0.00</b>).", parse_mode="HTML")
                    return
            else:
                what = f"описание кадра {nums_s}"
            has_cached_voice = bool(job.work_dir and (Path(job.work_dir) / "voice_clean_48k.wav").is_file())
            if job.state in ("preview_ready", "scene_failed", "done") and has_cached_voice:
                await message.answer(
                    f"🎨 Обновил визуал кадра {nums_s} задачи <b>#{job.id}</b> — перерисовываю только изменённые кадры "
                    f"(<b>$0.00 TTS</b>, остальные кадры сохранены)…",
                    parse_mode="HTML",
                )
                await self.start_rebuild_scene_step(
                    message.bot, message.chat.id, job.id, target_indices=list(edited_nums)
                )
                return
            ev_fe = _load_evidence_media(job)
            sent = await message.answer(
                f"✅ Обновил {what} (<b>$0.00</b>, озвучка не изменена).\n\n"
                + _format_script_card(
                    job.id,
                    new_script,
                    assets_count=len(job.media_paths()),
                    evidence_media=ev_fe,
                    initial_script=job.initial_script_dict() if hasattr(job, "initial_script_dict") else None,
                ),
                parse_mode="HTML",
                reply_markup=_kb_script_edit(job.id, script=new_script, evidence_media=ev_fe),
            )
            await self.st.update_video_job_if_state(job.id, ("script_edit",), card_msg_id=sent.message_id)
            return

        # 1b. Изменился текст озвучки: СОХРАНЯЕТ готовые PNG/JPG кадры Nano Banana ($0.00 на картинки!),
        #     инвалидируя только устаревший TTS/тайминги; кадры с новым описанием перерисует сборка
        if changes.get("text"):
            edited_nums = changes["text"]

            had_cached_keyframes = False
            invalidated_i2v: list[int] = []
            if job.work_dir:
                wd_p = Path(job.work_dir)
                if wd_p.is_dir():
                    kf_dir_v = wd_p / _get_image_backend().get_style_preset(new_script.get("theme"))["keyframes_subdir"]
                    had_cached_keyframes = bool(kf_dir_v.is_dir() and any(kf_dir_v.glob("*.jpg")))
                    if not had_cached_keyframes:
                        new_script.pop("preserve_cached_keyframes", None)
                    for n in changes["frames"]:  # клип снят со старой картинки
                        (wd_p / "veo_clips" / f"clip_{n:02d}.mp4").unlink(missing_ok=True)
                    # Если были готовые I2V-клипы в `veo_clips`, проверяем: вышла ли оценка длительности изменённой сцены за допуск растяжки `[0.75, 1.15]`
                    old_sd = _try_read_json(wd_p / "story_data.json") or {}
                    old_shots = ((old_sd.get("cartoon_plan") or {}).get("shots") or []) if isinstance(old_sd.get("cartoon_plan"), dict) else []
                    old_shot_by_idx = {int(s.get("index") or (i + 1)): s for i, s in enumerate(old_shots) if isinstance(s, dict)}
                    wps_est = 2.60 if job_lang == "en" else (2.05 if _norm_theme(new_script.get("theme") or "cartoon") == "true_crime" else 2.20)
                    new_wcs = list(new_script.get("beat_word_counts") or [])
                    for ed_idx in edited_nums:
                        old_s = old_shot_by_idx.get(ed_idx)
                        clip_p = wd_p / "veo_clips" / f"clip_{ed_idx:02d}.mp4"
                        if old_s and clip_p.is_file():
                            veo_s = float(old_s.get("veo_seconds") or 4.0)
                            est_new_s = max(1.2, (float(new_wcs[ed_idx - 1]) / wps_est)) if (ed_idx - 1) < len(new_wcs) else veo_s
                            if est_new_s > veo_s * 1.15 or est_new_s < veo_s * 0.65:
                                try:
                                    clip_p.unlink()
                                    invalidated_i2v.append(ed_idx)
                                except OSError:
                                    pass
                    # Инвалидируем ТОЛЬКО устаревшие аудиофайлы/тайминги (НЕ трогаем `keyframes/` и `cartoon_cache/`!)
                    for stale_fn in (
                        "voice_clean_48k.wav",
                        "preview_audio.mp3",
                        "master_48k.wav",
                        "tts_raw.mp3",
                        "tts_align.json",
                        "words_shifted.json",
                        "base_words.json",
                    ):
                        sp_f = wd_p / stale_fn
                        if sp_f.is_file():
                            try:
                                sp_f.unlink()
                            except OSError:
                                pass
                    try:
                        tmp_sp = wd_p / "script.json.tmp"
                        tmp_sp.write_text(json.dumps(new_script, ensure_ascii=False, indent=2), encoding="utf-8")
                        os.replace(tmp_sp, wd_p / "script.json")
                    except OSError:
                        pass

            _new_rev_v, new_ov_json_v = _bump_card_rev_overrides(job, script=new_script)
            was_post_preview = job.state in ("preview_ready", "scene_failed", "done")
            saved_v = await self.st.update_video_job_if_state(
                job.id,
                ("script_edit", "preview_ready", "scene_failed", "done"),
                state="script_edit",
                script_json=json.dumps(new_script, ensure_ascii=False),
                job_overrides_json=new_ov_json_v,
                tts_path="",
                align_path="",
                preview_mp3_path="",
            )
            if not saved_v:
                await message.answer(f"⚠️ Задача #{job.id} сейчас занята — попробуй чуть позже.")
                return

            # Если на Шаге 2 висело отдельное overflow-сообщение с раскладкой — обновляем его через editMessageText!
            ov_cur_v = job.job_overrides()
            if str(ov_cur_v.get("__preview_breakdown_msg_id") or "").isdigit():
                refreshed_lines = _build_scene_voiceover_breakdown(new_script, show_mode_icons=False, actual_timings=False)
                if refreshed_lines:
                    fresh_j_bd = await self.st.get_video_job(job.id) or job
                    await _upsert_overflow_breakdown_message(
                        message.bot,
                        self.st,
                        fresh_j_bd,
                        message.chat.id,
                        f"📋 <b>Посценовая раскладка #{job.id} (текст обновлён, требуется пересинтез TTS):</b>\n\n"
                        + "\n".join(refreshed_lines),
                        override_key="__preview_breakdown_msg_id",
                        force_new_below_media=False,
                    )

            if request:
                await message.answer(f"✅ Обновил текст озвучки сцен {_scene_nums(edited_nums)} (<b>$0.00</b>). Остальное передаю модели.", parse_mode="HTML")
                await self.start_script_step(message.bot, message.chat.id, job.id, allowed_from=("script_edit",), edit_instruction=request)
                return
            nums_s = _scene_nums(edited_nums)
            if changes["frames"]:
                nums_s += f" и описание кадров {_scene_nums(changes['frames'])}"
            kf_note = (
                (
                    f" При сборке перерисую только кадры {_scene_nums(changes['frames'])}, остальные возьму готовыми."
                    if changes["frames"]
                    else " Готовые кадры Nano Banana сохранены в кэше (<b>$0.00</b> на картинки) — нажми кнопку озвучки ниже, чтобы пересобрать только звук и тайминги."
                )
                if (was_post_preview or had_cached_keyframes)
                else ""
            )
            i2v_note = (
                f" (I2V-клип {', '.join('#' + str(x) for x in invalidated_i2v)} сброшен из-за смены хронометража)"
                if invalidated_i2v
                else ""
            )
            ev_ve = _load_evidence_media(job)
            sent = await message.answer(
                f"✅ Обновил текст озвучки сцен {nums_s} (<b>$0.00</b>).{kf_note}{i2v_note}\n\n"
                + _format_script_card(
                    job.id,
                    new_script,
                    assets_count=len(job.media_paths()),
                    evidence_media=ev_ve,
                    initial_script=job.initial_script_dict() if hasattr(job, "initial_script_dict") else None,
                ),
                parse_mode="HTML",
                reply_markup=_kb_script_edit(job.id, script=new_script, evidence_media=ev_ve),
            )
            await self.st.update_video_job_if_state(job.id, ("script_edit",), card_msg_id=sent.message_id)
            return

        if job.state == "preview_ready" and job_lang != "en":
            # Проверяем 1-словный фикс ударения (`винЯт` или `Аркхем -> А́ркхем`),
            # ТОЛЬКО если слово реально присутствует в voiceover_ru!
            parsed = _parse_stress_fix(raw_text, str(script.get("voiceover_ru") or ""))
            if parsed is not None:
                clean_w, stressed_w, canon_spec = parsed
                await self.start_revoice_step(
                    message.bot,
                    message.chat.id,
                    job.id,
                    stress_spec=canon_spec,
                    clean_word=clean_w,
                    stressed_word=stressed_w,
                )
                return

        m_lit = _LITERAL_TEXT_RE.match(raw_text)
        if m_lit:
            _, ov_lit_json = _bump_card_rev_overrides(job)
            await self.st.update_video_job(job.id, job_overrides_json=ov_lit_json)
            await self.start_script_step(
                message.bot,
                message.chat.id,
                job.id,
                allowed_from=("script_edit", "preview_ready", "scene_failed"),
                literal_text=m_lit.group(1).strip(),
            )
            return

        _, ov_ed_json = _bump_card_rev_overrides(job)
        await self.st.update_video_job(job.id, job_overrides_json=ov_ed_json)
        await self.start_script_step(
            message.bot,
            message.chat.id,
            job.id,
            allowed_from=("script_edit", "preview_ready", "scene_failed"),
            edit_instruction=raw_text,
            force_osint=_source_gate().is_osint_request(raw_text),  # «добери OSINT» текстом — такой же поиск, как по кнопке
        )

    async def recover_inflight_jobs(self, bot: Bot) -> list[dict[str, Any]]:
        """Сверка `state IN ('scripting','previewing','revoicing','rendering')` при старте бота."""
        busy = await self.st.list_busy_video_jobs()
        report: list[dict[str, Any]] = []
        for job in busy:
            unit = job.unit_name
            res_p = Path(job.result_path) if job.result_path else Path()
            has_res = bool(job.result_path) and _try_read_json(res_p) is not None
            active = (not has_res) and await self.runner.is_active(unit)

            if active or has_res:
                action = "reattached_active" if active else "finalized_ready_result"
                log.info("Восстанавливаю video_job #%d (state=%s, unit=%s, action=%s)", job.id, job.state, unit, action)
                if job.state == "rendering":
                    _track_task(self._await_render(bot, job.user_id, job.id, unit, res_p))
                elif job.state == "scripting":
                    _track_task(self._await_script(bot, job.user_id, job.id, unit, res_p))
                elif job.state == "revoicing":
                    rec_ov = job.job_overrides()
                    rec_from_done = str(rec_ov.get("__pending_swap_from_done") or "") == "1"
                    rec_no_veo = str(rec_ov.get("__pending_swap_no_veo") or "1") == "1"
                    rec_anim_raw = str(rec_ov.get("__pending_swap_anim") or "")
                    rec_anim = [int(x) for x in rec_anim_raw.split(",") if x.strip().isdigit() and int(x) > 0]
                    _track_task(
                        self._await_revoice(
                            bot,
                            job.user_id,
                            job.id,
                            unit,
                            res_p,
                            auto_render_after=rec_from_done,
                            auto_render_no_veo=rec_no_veo,
                            auto_render_animate_scenes=rec_anim if rec_from_done else None,
                            rollback_state="done" if rec_from_done else "preview_ready",
                        )
                    )
                elif job.state == "dubbing_en":
                    if "-dubenr-" in unit:
                        d_stage = "render"
                    elif "-dubensh-" in unit:
                        d_stage = "sheet"
                    else:
                        d_stage = "dub"
                    _track_task(self._await_dub_en(bot, job.user_id, job.id, job.attempt, unit, res_p, stage=d_stage))
                elif job.state == "previewing":
                    if "-rscene-" in unit:
                        stage = "rscene"
                    elif "-vlm-" in unit:
                        stage = "vlm"
                    elif "-repair-" in unit:
                        stage = "repair"
                    elif "-sheetr-" in unit:
                        stage = "sheet_r"
                    elif "-sheet-" in unit:
                        stage = "sheet"
                    else:
                        stage = "pgen"
                    _track_task(self._await_preview_pipeline(bot, job.user_id, job.id, job.attempt, unit, res_p, stage=stage))
                report.append({"job_id": job.id, "prev_state": job.state, "action": action, "unit": unit})
                continue

            # Юнит мёртв и result.json нет — мягкий откат в безопасное состояние
            has_cached_voice = bool(job.work_dir and (Path(job.work_dir) / "voice_clean_48k.wav").is_file())
            dead_ov = job.job_overrides()
            was_done_swap = (
                job.state == "revoicing"
                and str(dead_ov.get("__pending_swap_from_done") or "") == "1"
                and bool(job.mp4_path and Path(job.mp4_path).is_file())
            )
            if job.state == "dubbing_en" or was_done_swap:
                new_state = "done"
            elif job.state in ("rendering", "revoicing") and (job.sheet_path or job.preview_mp3_path):
                new_state = "preview_ready"
            elif job.state == "previewing" and has_cached_voice:
                new_state = "scene_failed"
            elif job.state == "previewing" and job.script_dict():
                new_state = "script_edit"
            else:
                new_state = "failed"
            err = f"Прервано после рестарта (юнит {unit or 'none'} не активен, result.json отсутствует)."
            clean_dead_ov = self._strip_pending_swap_meta(dead_ov)
            if str(clean_dead_ov.get("__pitch_auto_mode") or "") == "rhythm_yt" and str(clean_dead_ov.get("__pitch_auto_status") or "") in (
                "waiting_script", "armed", "running_preview", "running_render",
            ):
                clean_dead_ov["__pitch_auto_status"] = "auto_failed"
            await self.st.update_video_job(
                job.id,
                state=new_state,
                unit_name="",
                error_text=err,
                job_overrides_json=json.dumps(clean_dead_ov, ensure_ascii=False),
            )
            report.append({"job_id": job.id, "prev_state": job.state, "action": f"rolled_back:{new_state}", "unit": unit})
            try:
                if new_state == "done":
                    rb_done_j = await self.st.get_video_job(job.id) or job
                    await bot.send_message(
                        job.user_id,
                        f"⚠️ Видео #{job.id}: переозвучка была прервана рестартом — готовый ролик сохранён.",
                        reply_markup=self._build_revoice_rollback_kb(job.id, rb_done_j, "done"),
                    )
                elif new_state == "preview_ready":
                    kb = _kb_preview_ready(
                        job.id,
                        theme=getattr(job, "theme", "dark"),
                        vlm_fail=_vlm_gate_state(job)[0],
                        rev=_get_card_rev(job),
                        allow_paid_i2v=self._allow_paid_i2v_for_user(job.user_id),
                        voice_key=_resolve_job_voice_key(job),
                    )
                elif new_state == "scene_failed":
                    kb = _kb_scene_failed(job.id)
                elif new_state == "script_edit":
                    kb = _kb_script_edit(job.id, script=job.script_dict())
                elif new_state == "done":
                    kb = _kb_done(
                        job.id,
                        has_en=bool(job.work_dir and (Path(job.work_dir) / "final_en.mp4").is_file()),
                        lang=getattr(job, "lang", "ru"),
                        rev=_get_card_rev(job),
                        allow_paid_i2v=self._allow_paid_i2v_for_user(job.user_id),
                        voice_key=_resolve_job_voice_key(job),
                        has_cover=_job_cover_path(job) is not None,
                        allow_youtube_upload=self._is_superadmin(job.user_id),
                    )
                else:
                    kb = None
                await bot.send_message(
                    job.user_id,
                    f"♻️ После перезапуска задача <b>#{job.id}</b> переведена из <code>{job.state}</code> "
                    f"в <code>{new_state}</code> (юнит <code>{html.escape(unit or '—')}</code> завершился без результата).",
                    parse_mode="HTML",
                    reply_markup=kb,
                )
            except Exception as exc:
                log.warning("Не смог уведомить админа о восстановлении #%d: %s", job.id, exc)
        return report


def create_video_router(ctx: VideoFlowContext) -> Router:
    """Создаёт изолированный `aiogram.Router` (подключать ПОСЛЕ всех штатных хэндлеров `bot.py`)."""
    router = Router(name="essayist_video_flow")

    def _is_vid_msg(message: Message) -> bool:
        return bool(message.chat and message.chat.type == "private" and ctx.is_video_user(message.from_user))

    def _is_vid_cb(cq: CallbackQuery) -> bool:
        return bool(ctx.is_video_user(cq.from_user))

    async def _enqueue_message(message: Message) -> None:
        mg_id = message.media_group_id
        if not mg_id:
            await ctx.handle_grouped_input([message])
            return
        uid_key = message.from_user.id if message.from_user else 0
        buf_key = f"{uid_key}:{mg_id}"
        buf = ctx._mg_buffers.get(buf_key)
        if buf is None:
            buf = _MediaGroupBuffer()
            ctx._mg_buffers[buf_key] = buf
        buf.messages.append(message)
        if buf.task is not None and not buf.task.done():
            buf.task.cancel()

        async def _flush(group_key: str) -> None:
            try:
                await asyncio.sleep(ctx.debounce_s)
            except asyncio.CancelledError:
                return
            b = ctx._mg_buffers.pop(group_key, None)
            if b and b.messages:
                b.messages.sort(key=lambda m: m.message_id)
                await ctx.handle_grouped_input(b.messages)

        buf.task = _track_task(_flush(buf_key))

    @router.message(_is_vid_msg, Command("v", "e"))
    async def cmd_ve(message: Message) -> None:
        await _enqueue_message(message)

    @router.callback_query(_is_vid_cb, F.data.startswith("vid:"))
    async def cb_video(cq: CallbackQuery) -> None:
        if not cq.from_user or not ctx.is_video_user(cq.from_user):
            return
        if cq.from_user.id != ctx.admin_id and getattr(cq.from_user, "username", None):
            await ctx.st.bind_video_tester_uid(cq.from_user.username, cq.from_user.id)
        if getattr(cq.from_user, "username", None):
            await ctx.st.set_video_user_prefs(cq.from_user.id, username=cq.from_user.username)
        parts = (cq.data or "").split(":")
        if len(parts) < 3:
            await cq.answer("Некорректная кнопка", show_alert=True)
            return
        action = parts[1]
        try:
            job_id = int(parts[2])
        except ValueError:
            await cq.answer("Некорректный ID задачи", show_alert=True)
            return
        job = await ctx.st.get_video_job(job_id)
        if not ctx.can_manage_job(cq.from_user, job):
            await cq.answer("Задача не найдена", show_alert=True)
            return

        chat_id = cq.message.chat.id if cq.message else cq.from_user.id

        if action == "cancel":
            if job_id in _YT_UPLOADING_JOBS:
                await cq.answer(
                    "⏳ Ролик прямо сейчас догружается в YouTube — проверь статус в YouTube Studio после завершения.",
                    show_alert=True,
                )
                return
            if hasattr(ctx.st, "cancel_video_job_atomic"):
                c_res = await ctx.st.cancel_video_job_atomic(job_id)
                if not c_res.get("ok"):
                    rsn_c = str(c_res.get("reason") or "")
                    if rsn_c == "already_uploaded":
                        await cq.answer("⚠️ Ролик уже опубликован на YouTube — отмена недоступна.", show_alert=True)
                        await _safe_edit_markup(cq.message, kb=None)
                        return
                    if rsn_c == "uploading_yt":
                        await cq.answer(
                            "⏳ Ролик прямо сейчас догружается в YouTube — проверь статус в YouTube Studio.",
                            show_alert=True,
                        )
                        return
                old_unit = str(c_res.get("unit_name") or "")
                ov_cancel = dict(c_res.get("overrides") or job.job_overrides())
            else:
                old_unit = job.unit_name
                ov_cancel = job.job_overrides()
                await ctx.st.update_video_job(job_id, state="cancelled", unit_name="")
            if old_unit:
                await ctx.runner.stop(old_unit)
            raw_bid_c = str(ov_cancel.get("__pitch_batch_id") or "")
            if raw_bid_c.isdigit() and hasattr(ctx.st, "get_video_pitch_batch"):
                try:
                    b_cur = await ctx.st.get_video_pitch_batch(int(raw_bid_c))
                    if b_cur and int(b_cur.get("active_job_id") or 0) == job_id:
                        await ctx.st.update_video_pitch_batch(int(raw_bid_c), active_job_id=None)
                except Exception:
                    pass
                await ctx._notify_pitch_batch_sync(cq.bot, chat_id, raw_bid_c)
            cancel_reason_kb: InlineKeyboardMarkup | None = None
            if ov_cancel.get("__pitch_event_key") and hasattr(ctx.st, "record_video_pitch_decision"):
                try:
                    raw_bid = str(ov_cancel.get("__pitch_batch_id") or "")
                    await ctx.st.record_video_pitch_decision(
                        batch_id=int(raw_bid) if raw_bid.isdigit() else None,
                        event_key=str(ov_cancel.get("__pitch_event_key") or ""),
                        decision="rejected",
                        tweet_id=str(ov_cancel.get("__pitch_tweet_id") or ""),
                        author=str(ov_cancel.get("__pitch_author") or ""),
                        url=str(ov_cancel.get("__pitch_url") or ""),
                        job_id=job_id,
                        headline=str(ov_cancel.get("__pitch_headline") or "")[:180],
                    )
                    cancel_reason_kb = InlineKeyboardMarkup(
                        inline_keyboard=[
                            [
                                InlineKeyboardButton(text="✖ Нет героя", callback_data=f"vpitch:jreason:{job_id}:no_hero"),
                                InlineKeyboardButton(text="✖ Сухой релиз", callback_data=f"vpitch:jreason:{job_id}:dry_rel"),
                            ],
                            [
                                InlineKeyboardButton(text="✖ Слабый факт", callback_data=f"vpitch:jreason:{job_id}:weak_fact"),
                                InlineKeyboardButton(text="✖ Уже было", callback_data=f"vpitch:jreason:{job_id}:dup"),
                                InlineKeyboardButton(text="✖ Мимо темы", callback_data=f"vpitch:jreason:{job_id}:offtopic"),
                            ],
                        ]
                    )
                except Exception as exc_cr:
                    log.warning("Failed to record pitch rejection on cancel for job #%d: %s", job_id, exc_cr)
            await cq.answer("Отменено")
            cancel_note = (
                f"✖ Задача <b>#{job_id}</b> отменена. <i>Отметь причину для обучения питчера:</i>"
                if cancel_reason_kb is not None
                else f"✖ Задача <b>#{job_id}</b> отменена."
            )
            await _safe_edit_markup(cq.message, cancel_note, kb=cancel_reason_kb)
            return

        if action == "go":
            if job.state == "scripting":
                await _safe_edit_markup(cq.message, kb=None)
                await cq.answer("⏳ Сценарий уже пишется…")
                return
            ok, _, reason = await ctx.st.claim_video_job_transition(
                job_id,
                ("choose_format", "choose_lang", "choose_length", "failed"),
                "choose_lang",
                check_global_busy=False,
                bump_attempt=False,
            )
            if not ok:
                if reason == "scripting":
                    await _safe_edit_markup(cq.message, kb=None)
                    await cq.answer("⏳ Сценарий уже пишется…")
                    return
                await cq.answer(f"Уже обработано ({reason})", show_alert=True)
                return
            await cq.answer("Выбери язык сценария")
            await _safe_edit_markup(
                cq.message,
                _format_choose_lang_card(job_id, job.source_text),
                kb=_kb_choose_lang(job_id),
            )
            return

        if action == "lang" and len(parts) >= 4:
            lang_pick = parts[3].strip().lower()
            raw_t_pick = parts[4].strip().lower() if len(parts) >= 5 else "cartoon"
            theme_pick = _norm_theme(raw_t_pick if raw_t_pick in _ACTIVE_NB_THEMES else "cartoon")
            if lang_pick not in ("ru", "en"):
                await cq.answer("Неверный язык", show_alert=True)
                return
            if job.state == "scripting":
                await _safe_edit_markup(cq.message, kb=None)
                await cq.answer("⏳ Сценарий уже пишется…")
                return
            ok, _, reason = await ctx.st.claim_video_job_transition(
                job_id,
                ("choose_lang", "choose_length", "choose_format", "failed"),
                "choose_length",
                check_global_busy=False,
                bump_attempt=False,
            )
            if not ok:
                if reason == "scripting":
                    await _safe_edit_markup(cq.message, kb=None)
                    await cq.answer("⏳ Сценарий уже пишется…")
                    return
                await cq.answer(f"Выбор языка недоступен ({reason})", show_alert=True)
                return
            await ctx.st.update_video_job(job_id, lang=lang_pick, theme=theme_pick)
            prefs_len = await ctx.st.get_video_user_prefs(cq.from_user.id)
            pref_sc_ui = int(prefs_len.get("preferred_scenes") or 0)
            lang_lbl = "🇬🇧 English" if lang_pick == "en" else "🇷🇺 Русский"
            await cq.answer(f"{lang_lbl} — выбери длину ролика")
            await _safe_edit_markup(
                cq.message,
                _format_choose_length_card(
                    job_id,
                    lang=lang_pick,
                    source_text=job.source_text,
                    preferred_scenes=pref_sc_ui,
                ),
                kb=_kb_choose_length(job_id, preferred_scenes=pref_sc_ui),
            )
            return

        if action in ("len", "length") and len(parts) >= 4:
            parsed_len = _parse_format_scenes_token(parts[3])
            if parsed_len not in (4, 5, 6):
                await cq.answer("Неверный формат длины", show_alert=True)
                return
            if job.state == "scripting":
                await _safe_edit_markup(cq.message, kb=None)
                cur_sc_inflight = _resolve_job_target_scenes(job)
                if int(parsed_len) == cur_sc_inflight:
                    await cq.answer("⏳ Сценарий выбранной длины уже пишется…")
                else:
                    await cq.answer("⏳ Сценарий уже пишется — сменить длину можно будет на карточке Шага 1")
                return
            if job.state not in ("choose_length", "choose_lang", "choose_format", "failed"):
                await cq.answer(f"Выбор длины недоступен ({job.state})", show_alert=True)
                return
            want_len_scenes = int(parsed_len)
            await ctx.st.set_video_user_prefs(
                cq.from_user.id,
                preferred_scenes=want_len_scenes,
                username=getattr(cq.from_user, "username", None) or "",
            )
            ov_len = job.job_overrides()
            ov_len["target_scenes"] = want_len_scenes
            ov_len["pinned_scenes"] = str(want_len_scenes)
            ov_len.pop("prose_flexible_scenes", None)
            len_lang = "en" if str(getattr(job, "lang", "ru") or "ru").strip().lower() == "en" else "ru"
            len_theme = _norm_theme(getattr(job, "theme", "cartoon") or "cartoon")
            v5_eligible_len = (len_lang == "ru" and len_theme not in ("three3d", "story"))
            prefer_v5_len = (
                ""
                if (not v5_eligible_len or os.environ.get("SCRIPT_PROMPT_VERSION", "").strip() or os.environ.get("SCRIPT_AB_SPLIT", "").strip())
                else "v5_prose_first"
            )
            pver_len = _resolve_job_prompt_version(job_id, existing=prefer_v5_len, n_scenes=want_len_scenes)
            ov_len["prompt_version"] = pver_len
            await ctx.st.update_video_job(
                job_id,
                prompt_version=pver_len,
                job_overrides_json=json.dumps(ov_len, ensure_ascii=False),
            )
            len_lbl = (
                "📖 История ~33с (6 сцен)"
                if want_len_scenes == 6
                else ("📐 ~27с (5 сцен)" if want_len_scenes == 5 else "⚡ ~20с (4 сцены)")
            )
            await cq.answer(f"{len_lbl} — пишу сценарий…")
            await ctx.start_script_step(
                cq.bot,
                chat_id,
                job_id,
                allowed_from=("choose_length", "choose_lang", "choose_format", "failed"),
                on_claimed=lambda: _safe_edit_markup(cq.message, kb=None),
            )
            return

        if action == "back_lang":
            ok, _, reason = await ctx.st.claim_video_job_transition(
                job_id,
                ("choose_length",),
                "choose_lang",
                check_global_busy=False,
                bump_attempt=False,
            )
            if not ok:
                await cq.answer(f"Сейчас недоступно ({reason})", show_alert=True)
                return
            await cq.answer("Назад к выбору языка")
            await _safe_edit_markup(
                cq.message,
                _format_choose_lang_card(job_id, job.source_text),
                kb=_kb_choose_lang(job_id),
            )
            return

        if action == "tmenu":
            origin = parts[3].strip().lower() if len(parts) >= 4 else "prev"
            if job.state not in ("preview_ready", "scene_failed", "done"):
                await cq.answer(f"Выбор шаблона сейчас недоступен ({job.state})", show_alert=True)
                return
            cur_sc = job.script_dict() or {}
            cur_theme = _norm_theme(getattr(job, "theme", "") or cur_sc.get("theme") or "paper")
            await cq.answer("Выбери визуальный шаблон ($0.00 TTS)")
            await _safe_edit_markup(
                cq.message,
                kb=_kb_theme_picker(job_id, cur_theme=cur_theme, origin=origin, script=cur_sc),
            )
            return

        def _restore_card_kb(origin_tok: str) -> InlineKeyboardMarkup:
            cur_sc_r = job.script_dict() or {}
            cur_th_r = _norm_theme(getattr(job, "theme", "") or cur_sc_r.get("theme") or "cartoon")
            ev_r = _load_evidence_media(job) if cur_th_r in _ACTIVE_NB_THEMES else None
            ms_r = _media_scene_numbers(cur_sc_r)
            if job.state == "script_edit" or origin_tok == "script":
                return _kb_script_edit(job_id, script=cur_sc_r, evidence_media=ev_r)
            cur_rev_r = _get_card_rev(job)
            allow_i2v_r = ctx._allow_paid_i2v_for_user(job.user_id)
            if job.state == "done" or origin_tok == "done":
                has_en_r = bool(job.work_dir and (Path(job.work_dir) / "final_en.mp4").is_file())
                is_nv_r = allow_i2v_r and cur_th_r in _ACTIVE_NB_THEMES and str(getattr(job, "mp4_path", "") or "").endswith("_noveo.mp4")
                anim_up_r = 0.0
                if is_nv_r and job.work_dir:
                    sd_r0 = _try_read_json(Path(job.work_dir) / "story_data.json") or {}
                    cp_r0 = sd_r0.get("cartoon_plan") if isinstance(sd_r0.get("cartoon_plan"), dict) else {}
                    anim_up_r = float(cp_r0.get("anim14_est_cost_usd") or _default_anim14_est_cost_usd())
                return _kb_done(
                    job_id,
                    has_en=has_en_r,
                    lang=getattr(job, "lang", "ru"),
                    can_upgrade_anim14=is_nv_r,
                    anim14_est_cost_usd=anim_up_r,
                    rev=cur_rev_r,
                    allow_paid_i2v=allow_i2v_r,
                    voice_key=_resolve_job_voice_key(job),
                    n_cards=len(ms_r),
                    has_cover=_job_cover_path(job) is not None,
                    allow_youtube_upload=ctx._is_superadmin(job.user_id),
                    evidence_media=ev_r,
                    media_scenes=ms_r,
                )
            if job.state == "scene_failed" or origin_tok == "fail":
                return _kb_scene_failed(job_id, evidence_media=ev_r, media_scenes=ms_r)
            b_sum_r = _load_job_motion_plan_summary(job) if cur_th_r in _ACTIVE_NB_THEMES else {}
            return _kb_preview_ready(
                job_id,
                theme=cur_th_r,
                veo_est_cost_usd=float(b_sum_r.get("full_uncached_cost_usd") or 0.0),
                rhythm_est_cost_usd=float(b_sum_r.get("rhythm_uncached_cost_usd") or 0.0),
                n_shots=int(b_sum_r.get("n_shots") or 4),
                rhythm_count=len(b_sum_r.get("rhythm_indices") or []),
                vlm_fail=_vlm_gate_state(job)[0],
                rev=cur_rev_r,
                allow_paid_i2v=allow_i2v_r,
                voice_key=_resolve_job_voice_key(job),
                n_cards=int(b_sum_r.get("n_cards") or len(ms_r)),
                evidence_media=ev_r,
                media_scenes=ms_r,
                stale_scenes=_job_stale_frames(job),
            )

        if action == "tback":
            origin = parts[3].strip().lower() if len(parts) >= 4 else "prev"
            await cq.answer("Назад")
            await _safe_edit_markup(cq.message, kb=_restore_card_kb(origin))
            return

        if action == "mmenu":
            origin = parts[3].strip().lower() if len(parts) >= 4 else ("script" if job.state == "script_edit" else "prev")
            if job.state not in ("script_edit", "preview_ready", "scene_failed", "done"):
                await cq.answer(f"Выбор сцены для медиа сейчас недоступен ({job.state})", show_alert=True)
                return
            cur_sc_m = job.script_dict() or {}
            active_m = _media_scene_numbers(cur_sc_m)
            ev_m = _load_evidence_media(job)
            if ev_m is None and not active_m:
                await cq.answer("У этой задачи нет фото, скриншота или видео из источника", show_alert=True)
                return
            beats_m = [b for b in (cur_sc_m.get("beats") or []) if isinstance(b, dict)]
            n_sc_m = len(beats_m) or _resolve_job_target_scenes(job, cur_sc_m)
            hint_m = (
                f"Сейчас в {_scene_nums(active_m)} — выбери сцену для замены или нажми Убрать"
                if active_m
                else "Выбери сцену для реального кадра/видео источника ($0.00)"
            )
            await cq.answer(hint_m)
            await _safe_edit_markup(
                cq.message,
                kb=_kb_media_scene_picker(job_id, n_scenes=n_sc_m, active_scenes=active_m, origin=origin),
            )
            return

        if action == "mback":
            origin = parts[3].strip().lower() if len(parts) >= 4 else ("script" if job.state == "script_edit" else "prev")
            await cq.answer("Назад")
            await _safe_edit_markup(cq.message, kb=_restore_card_kb(origin))
            return

        if action in ("mset", "mclear"):
            if job.state not in ("script_edit", "preview_ready", "scene_failed", "done"):
                await cq.answer(f"Переключение медиа сейчас недоступно ({job.state})", show_alert=True)
                return
            cur_sc_ms = job.script_dict() or {}
            cur_active_ms = _media_scene_numbers(cur_sc_ms)
            if action == "mclear":
                origin = parts[3].strip().lower() if len(parts) >= 4 else ("script" if job.state == "script_edit" else "prev")
                if not cur_active_ms:
                    await cq.answer("Медиа уже убрано (все сцены — ИИ)")
                    await _safe_edit_markup(cq.message, kb=_restore_card_kb(origin))
                    return
                cmds_ms: list[tuple[int, str]] = [(n, "ai") for n in cur_active_ms]
            else:
                if len(parts) < 4 or not parts[3].isdigit():
                    await cq.answer("Неверный номер сцены", show_alert=True)
                    return
                tgt_ms = int(parts[3])
                origin = parts[4].strip().lower() if len(parts) >= 5 else ("script" if job.state == "script_edit" else "prev")
                if tgt_ms in cur_active_ms and len(cur_active_ms) == 1:
                    cmds_ms = [(tgt_ms, "ai")]
                else:
                    # Атомарная замена/вставка за 1 шаг: снимаем со старой сцены и ставим в выбранную `tgt_ms`
                    cmds_ms = [(n, "ai") for n in cur_active_ms if n != tgt_ms] + [(tgt_ms, "source")]

            cb_answered = False

            async def _cb_err(txt: str) -> None:
                nonlocal cb_answered
                cb_answered = True
                clean_alert = re.sub(r"<[^>]+>", "", txt)[:195]
                await cq.answer(clean_alert, show_alert=True)

            ok_ms, new_sc_ms, _chg_ms, started_rb_ms = await ctx._switch_job_media_modes(
                cq.bot,
                chat_id,
                job,
                cur_sc_ms,
                cmds_ms,
                notify_err_cb=_cb_err,
            )
            if not ok_ms:
                return
            new_active_ms = _media_scene_numbers(new_sc_ms)
            if started_rb_ms:
                if not cb_answered:
                    toast_rb = (
                        f"📎 Ставлю медиа в сцену {_scene_nums(new_active_ms)} и пересобираю раскадровку…"
                        if new_active_ms
                        else "🖼 Возвращаю ИИ-кадр и пересобираю раскадровку…"
                    )
                    await cq.answer(toast_rb)
                await _safe_edit_markup(cq.message, kb=None)
                return
            ev_ms = _load_evidence_media(job)
            if not cb_answered:
                toast_s1 = (
                    f"📎 Медиа источника поставлено в сцену {_scene_nums(new_active_ms)} ($0.00)"
                    if new_active_ms
                    else "🖼 Медиа убрано — все сцены нарисует ИИ"
                )
                await cq.answer(toast_s1)
            await _safe_edit_markup(
                cq.message,
                _format_script_card(
                    job_id,
                    new_sc_ms,
                    assets_count=len(job.media_paths()),
                    evidence_media=ev_ms,
                    initial_script=job.initial_script_dict() if hasattr(job, "initial_script_dict") else None,
                ),
                kb=_kb_script_edit(job_id, script=new_sc_ms, evidence_media=ev_ms),
            )
            return

        if action == "voice" and len(parts) >= 4:
            if job.state != "script_edit":
                await cq.answer("Выбор голоса доступен на Шаге 1", show_alert=True)
                return
            ib_v = _get_image_backend()
            req_vk = parts[3].strip().lower()
            vp_sel = ib_v.get_voice_profile(req_vk)
            cur_sc_v = job.script_dict() or {}
            cur_sc_v["voice_key"] = vp_sel["key"]
            cur_sc_v["narrator_gender"] = vp_sel["gender"]
            ov_v = job.job_overrides()
            ov_v["voice_key"] = vp_sel["key"]
            _touch_pitch_auto_on_edit(ov_v, cur_sc_v)
            await ctx.st.update_video_job(
                job_id,
                script_json=json.dumps(cur_sc_v, ensure_ascii=False),
                job_overrides_json=json.dumps(ov_v, ensure_ascii=False),
            )
            if vp_sel["key"] == vp_sel.get("requested_key", vp_sel["key"]):
                await ctx.st.set_video_user_prefs(
                    cq.from_user.id,
                    preferred_voice=vp_sel["key"],
                    username=getattr(cq.from_user, "username", None) or "",
                )
            if job.work_dir:
                wd_v = Path(job.work_dir)
                wd_v.mkdir(parents=True, exist_ok=True)
                (wd_v / "script.json").write_text(json.dumps(cur_sc_v, ensure_ascii=False, indent=2), encoding="utf-8")
            ev_vc = _load_evidence_media(job)
            await cq.answer(f"Голос: {vp_sel['label']}")
            await _safe_edit_markup(
                cq.message,
                _format_script_card(
                    job_id,
                    cur_sc_v,
                    assets_count=len(job.media_paths()),
                    evidence_media=ev_vc,
                    initial_script=job.initial_script_dict() if hasattr(job, "initial_script_dict") else None,
                ),
                kb=_kb_script_edit(job_id, script=cur_sc_v, evidence_media=ev_vc),
            )
            return

        if action in ("scenes", "format_len") and len(parts) >= 4:
            if job.state == "scripting":
                await _safe_edit_markup(cq.message, kb=None)
                await cq.answer("⏳ Сценарий уже переписывается…")
                return
            if job.state != "script_edit":
                await cq.answer("Смена формата длины доступна на Шаге 1 (до озвучки и кадров)", show_alert=True)
                return
            raw_sc_tok = parts[3].strip().lower()
            is_auto_flex = raw_sc_tok in ("auto", "flex", "4-6")
            parsed_sc = 6 if is_auto_flex else _parse_format_scenes_token(raw_sc_tok)
            if parsed_sc not in (4, 5, 6):
                await cq.answer("Неверный формат сцен", show_alert=True)
                return
            want_scenes = int(parsed_sc)
            if not is_auto_flex:
                await ctx.st.set_video_user_prefs(
                    cq.from_user.id,
                    preferred_scenes=want_scenes,
                    username=getattr(cq.from_user, "username", None) or "",
                )
            cur_sc_len = job.script_dict() or {}
            cur_beats_len = len([b for b in (cur_sc_len.get("beats") or []) if isinstance(b, dict)])
            cur_job_scenes = _resolve_job_target_scenes(job, cur_sc_len)
            ov_sc_sw = job.job_overrides()
            had_flex_before = str(ov_sc_sw.get("prose_flexible_scenes") or "") == "1"
            if not is_auto_flex and not had_flex_before and cur_job_scenes == want_scenes and (cur_beats_len == want_scenes or cur_beats_len == 0):
                fmt_same = (
                    "📖 ~33с (6 сц.)"
                    if want_scenes == 6
                    else ("📐 ~27с (5 сц.)" if want_scenes == 5 else "⚡ ~20с (4 сц.)")
                )
                await cq.answer(f"Уже выбран формат {fmt_same}")
                return
            ov_sc_sw["target_scenes"] = want_scenes
            if is_auto_flex:
                ov_sc_sw["prose_flexible_scenes"] = "1"
                ov_sc_sw.pop("pinned_scenes", None)
            else:
                ov_sc_sw["pinned_scenes"] = str(want_scenes)
                ov_sc_sw.pop("prose_flexible_scenes", None)
            was_v5 = (
                is_auto_flex
                or had_flex_before
                or str(getattr(job, "prompt_version", "") or "").strip() == "v5_prose_first"
                or str(cur_sc_len.get("prompt_version") or "").strip() == "v5_prose_first"
                or str(ov_sc_sw.get("prompt_version") or "").strip() == "v5_prose_first"
            )
            sw_lang = "en" if str(getattr(job, "lang", "ru") or "ru").strip().lower() == "en" else "ru"
            sw_theme = _norm_theme(getattr(job, "theme", "cartoon") or "cartoon")
            v5_eligible_sw = (sw_lang == "ru" and sw_theme not in ("three3d", "story"))
            prefer_v5_sw = (
                ""
                if (not v5_eligible_sw or os.environ.get("SCRIPT_PROMPT_VERSION", "").strip() or os.environ.get("SCRIPT_AB_SPLIT", "").strip())
                else "v5_prose_first"
            )
            keep_v5 = "v5_prose_first" if (v5_eligible_sw and (was_v5 or bool(prefer_v5_sw))) else ""
            new_pver_sw = _resolve_job_prompt_version(job_id, existing=keep_v5, n_scenes=want_scenes)
            ov_sc_sw["prompt_version"] = new_pver_sw
            await ctx.st.update_video_job(
                job_id,
                prompt_version=new_pver_sw,
                job_overrides_json=json.dumps(ov_sc_sw, ensure_ascii=False),
            )
            fmt_sw_lbl = (
                "✨ Авто 4–6 сцен"
                if is_auto_flex
                else (
                    "📖 История ~33с (6 сцен)"
                    if want_scenes == 6
                    else ("📐 ~27с (5 сцен)" if want_scenes == 5 else "⚡ ~20с (4 сцены)")
                )
            )
            await cq.answer(f"{fmt_sw_lbl} — переписываю сценарий ($0.00 медиа)…")
            await ctx.start_script_step(
                cq.bot,
                chat_id,
                job_id,
                allowed_from=("script_edit",),
                fresh_format_regen=True,
                on_claimed=lambda: _safe_edit_markup(cq.message, kb=None),
            )
            return

        if action == "theme":
            cur_sc = job.script_dict() or {}
            cur_theme = _norm_theme(getattr(job, "theme", "") or cur_sc.get("theme") or "cartoon")
            if len(parts) >= 4 and parts[3].strip():
                raw_target = parts[3].strip().lower()
                if raw_target not in _ACTIVE_NB_THEMES:
                    await cq.answer(f"Доступны шаблоны: {_NB_THEME_LIST}", show_alert=True)
                    return
                new_theme = raw_target
            else:
                new_theme = "cinema" if cur_theme == "cartoon" else "cartoon"
            new_lbl = _theme_badge(new_theme)

            if job.state == "script_edit":
                if new_theme == cur_theme and cur_sc.get("theme") == new_theme:
                    await cq.answer(f"Уже выбран шаблон {new_lbl}")
                    return
                updated_sc = _apply_theme_to_script(cur_sc, new_theme)
                updated_sc.pop("last_edited_beats", None)
                ov_th_step1 = job.job_overrides()
                if not ov_th_step1.get("voice_key"):
                    try:
                        ib_th = _get_image_backend()
                        vp_th = ib_th.get_voice_profile(None, theme=new_theme)
                        updated_sc["voice_key"] = vp_th["key"]
                        updated_sc["narrator_gender"] = vp_th["gender"]
                    except Exception:
                        pass
                updated_sc = _revalidate_script_for_theme(updated_sc, new_theme)
                _touch_pitch_auto_on_edit(ov_th_step1, updated_sc)
                await ctx.st.update_video_job(
                    job_id,
                    theme=new_theme,
                    script_json=json.dumps(updated_sc, ensure_ascii=False),
                    job_overrides_json=json.dumps(ov_th_step1, ensure_ascii=False),
                )
                wd_t = Path(job.work_dir) if job.work_dir else ctx.make_work_dir(job_id)
                wd_t.mkdir(parents=True, exist_ok=True)
                (wd_t / "script.json").write_text(json.dumps(updated_sc, ensure_ascii=False, indent=2), encoding="utf-8")
                ev_th = _load_evidence_media(job)
                await cq.answer(f"Шаблон: {new_lbl} ($0.00)")
                await _safe_edit_markup(
                    cq.message,
                    _format_script_card(
                        job_id,
                        updated_sc,
                        assets_count=len(job.media_paths()),
                        evidence_media=ev_th,
                        initial_script=job.initial_script_dict() if hasattr(job, "initial_script_dict") else None,
                    ),
                    kb=_kb_script_edit(job_id, script=updated_sc, evidence_media=ev_th),
                )
                return

            if job.state in ("preview_ready", "scene_failed", "done"):
                if new_theme == cur_theme and job.state in ("preview_ready", "done") and len(parts) >= 4:
                    await cq.answer(f"Этот ролик уже собран в шаблоне {new_lbl} — выбери другой", show_alert=True)
                    return
                wd_t = Path(job.work_dir) if job.work_dir else ctx.make_work_dir(job_id)
                if not (wd_t / "voice_clean_48k.wav").is_file():
                    await cq.answer("Нет кэша озвучки — сначала запусти превью", show_alert=True)
                    return
                was_done = job.state == "done"
                updated_sc = _apply_theme_to_script(cur_sc, new_theme)
                _swap_cached_en_mp4_for_theme(wd_t, cur_theme, new_theme)
                _, ov_th_json = _bump_card_rev_overrides(job)
                await ctx.st.update_video_job(
                    job_id,
                    theme=new_theme,
                    script_json=json.dumps(updated_sc, ensure_ascii=False),
                    job_overrides_json=ov_th_json,
                )
                wd_t.mkdir(parents=True, exist_ok=True)
                (wd_t / "script.json").write_text(json.dumps(updated_sc, ensure_ascii=False, indent=2), encoding="utf-8")
                await cq.answer(f"Собираю превью в шаблоне {new_lbl} ($0.00 TTS)…")
                if await ctx.start_rebuild_scene_step(cq.bot, chat_id, job_id, theme_switch=True):
                    if was_done:
                        # Оставляем готовое MP4-видео предыдущего шаблона нетронутым в чате (только убираем открытую сетку пикера)
                        await _safe_edit_markup(cq.message, kb=None)
                    else:
                        await _safe_edit_markup(cq.message, kb=None)
                return
            await cq.answer(f"Смена шаблона недоступна ({job.state})", show_alert=True)
            return

        if action == "back_fmt":
            ok, _, reason = await ctx.st.claim_video_job_transition(
                job_id,
                ("choose_lang",),
                "choose_format",
                check_global_busy=False,
                bump_attempt=False,
            )
            if not ok:
                await cq.answer(f"Сейчас недоступно ({reason})", show_alert=True)
                return
            await cq.answer("Назад к выбору формата")
            await _safe_edit_markup(
                cq.message,
                f"📥 <b>Тема #{job_id} сохранена</b> ($0.00)\n"
                f"<i>{html.escape(_safe_excerpt(job.source_text or '[фото]', 220))}</i>\n\n"
                f"Что собираем?",
                kb=_kb_choose_format(job_id),
            )
            return

        if action == "essay":
            ok, _, reason = await ctx.st.claim_video_job_transition(
                job_id, ("choose_format", "choose_lang", "choose_length", "script_edit"), "choose_essay_channel",
                check_global_busy=False, bump_attempt=False,
            )
            if not ok:
                await cq.answer(f"Уже обработано ({reason})", show_alert=True)
                return
            await cq.answer("Ветка разбора-эссе")
            await ctx._disarm_pitch_auto_for_manual(job_id)
            await _safe_edit_markup(cq.message, kb=None)
            if cq.message is not None:
                await ctx.start_essay_branch(cq.message, cq.from_user.id, job_id)
            return

        if action == "ech" and len(parts) >= 4:
            try:
                ch_id = int(parts[3])
            except ValueError:
                await cq.answer("Неверный канал", show_alert=True)
                return
            ok, _, reason = await ctx.st.claim_video_job_transition(
                job_id, ("choose_format", "choose_essay_channel"), "routed_essay",
                check_global_busy=False, bump_attempt=False,
            )
            if not ok:
                await cq.answer(f"Уже запущено ({reason})", show_alert=True)
                return
            await ctx.st.update_video_job(job_id, channel_id=ch_id)
            await cq.answer("Запускаю разбор-эссе…")
            await _safe_edit_markup(cq.message, f"📝 Задача <b>#{job_id}</b> отправлена в разбор-эссе (канал {ch_id}).", kb=None)
            if cq.message is not None:
                await ctx.run_essay_cb(cq.message, cq.from_user.id, ch_id, job.source_text)
            return

        if action == "var" and len(parts) >= 4:
            if job.state not in ("script_edit", "preview_ready", "scene_failed"):
                await cq.answer(f"Переключение недоступно ({job.state})", show_alert=True)
                return
            try:
                var_idx = int(parts[3])
            except ValueError:
                await cq.answer("Неверный вариант", show_alert=True)
                return
            cur_script = job.script_dict()
            if not cur_script:
                await cq.answer("Сценарий не найден", show_alert=True)
                return
            try:
                new_script = _apply_script_variant(cur_script, var_idx)
            except (ValueError, IndexError):
                await cq.answer("Вариант недоступен", show_alert=True)
                return
            ov_vr = job.job_overrides()
            if job.state == "script_edit":
                _touch_pitch_auto_on_edit(ov_vr, new_script)
            saved = await ctx.st.update_video_job_if_state(
                job_id,
                ("script_edit", "preview_ready", "scene_failed"),
                script_json=json.dumps(new_script, ensure_ascii=False),
                job_overrides_json=json.dumps(ov_vr, ensure_ascii=False),
            )
            if not saved:
                await cq.answer("Задача занята, попробуй позже", show_alert=True)
                return
            if job.work_dir:
                wd_p = Path(job.work_dir)
                if wd_p.is_dir():
                    try:
                        tmp_sp = wd_p / "script.json.tmp"
                        tmp_sp.write_text(json.dumps(new_script, ensure_ascii=False, indent=2), encoding="utf-8")
                        os.replace(tmp_sp, wd_p / "script.json")
                    except OSError:
                        pass
            v_list = new_script.get("variants") or []
            v_lbl = str((v_list[var_idx] or {}).get("angle_label") or f"#{var_idx + 1}") if var_idx < len(v_list) else f"#{var_idx + 1}"
            ev_vr = _load_evidence_media(job)
            await cq.answer(f"Вариант {var_idx + 1}: {v_lbl} ($0.00)")
            await _safe_edit_markup(
                cq.message,
                _format_script_card(
                    job_id,
                    new_script,
                    assets_count=len(job.media_paths()),
                    evidence_media=ev_vr,
                    initial_script=job.initial_script_dict() if hasattr(job, "initial_script_dict") else None,
                ),
                kb=_kb_script_edit(job_id, script=new_script, evidence_media=ev_vr),
            )
            return

        if action == "osint":
            await cq.answer("Добираю проверенную фактуру (OSINT)…")
            await ctx.start_script_step(
                cq.bot,
                chat_id,
                job_id,
                allowed_from=("script_edit", "preview_ready", "failed"),
                force_osint=True,
                on_claimed=lambda: _safe_edit_markup(cq.message, kb=None),
            )
            return

        if action == "fresh":
            await cq.answer("Обновляю старые кадры…")
            await ctx.start_refresh_frames_step(
                cq.bot, chat_id, job_id, on_claimed=lambda: _safe_edit_markup(cq.message, kb=None)
            )
            return

        if action == "angle":
            await cq.answer("Меняю угол…")
            await ctx.start_script_step(
                cq.bot, chat_id, job_id,
                allowed_from=("script_edit", "preview_ready"),
                angle_hint="Предложи свежий, более острый и неожиданный угол подачи с другой первой фразой и новым финальным панчлайном.",
                on_claimed=lambda: _safe_edit_markup(cq.message, kb=None),
            )
            return

        if action == "prev":
            await cq.answer("Запускаю озвучку и 12 кадров…")
            disarmed_ok, prev_auto_st = await ctx._disarm_pitch_auto_for_manual(job_id)
            if await ctx.start_preview_step(cq.bot, chat_id, job_id):
                ov_prev = job.job_overrides()
                if ov_prev.get("__pitch_event_key") and hasattr(ctx.st, "record_video_pitch_decision"):
                    try:
                        raw_bid = str(ov_prev.get("__pitch_batch_id") or "")
                        await ctx.st.record_video_pitch_decision(
                            batch_id=int(raw_bid) if raw_bid.isdigit() else None,
                            event_key=str(ov_prev.get("__pitch_event_key") or ""),
                            decision="accepted",
                            tweet_id=str(ov_prev.get("__pitch_tweet_id") or ""),
                            author=str(ov_prev.get("__pitch_author") or ""),
                            url=str(ov_prev.get("__pitch_url") or ""),
                            job_id=job_id,
                        )
                    except Exception:
                        pass
                await _safe_edit_markup(cq.message, kb=None)
            elif disarmed_ok and prev_auto_st == "armed" and hasattr(ctx.st, "set_pitch_auto_status_atomic"):
                await ctx.st.set_pitch_auto_status_atomic(job_id, "armed", allowed_from_statuses=("manual_takeover",))
            return

        # Проверка ревизии карточки `rev` на платных/рендер-кнопках (все живые карточки несут `:rev >= 1`)
        if action in (
            "rebuild_scene",
            "rscene",
            "reroll",
            "force_render_noveo",
            "force_render_full",
            "force_render_rhythm",
            "force_render_anim14",
            "force_render",
            "render_noveo",
            "render_full",
            "render_rhythm",
            "render_anim14",
            "upgrade_veo",
            "render",
        ) and len(parts) >= 4 and parts[3].isdigit():
            clicked_rev = int(parts[3])
            cur_job_rev = _get_card_rev(job)
            if clicked_rev != cur_job_rev:
                await cq.answer("⚠️ Карточка устарела после правки — нажми кнопку на свежей карточке", show_alert=True)
                return

        if action in ("rebuild_scene", "rscene"):
            await cq.answer("Перерисовываю кадры ($0.00 TTS)…")
            await ctx._disarm_pitch_auto_for_manual(job_id)
            if await ctx.start_rebuild_scene_step(cq.bot, chat_id, job_id, reroll_all=True):
                await _safe_edit_markup(cq.message, kb=None)
            return

        if action == "reroll":
            await cq.answer("Пишу другой дубль голоса…")
            await ctx._disarm_pitch_auto_for_manual(job_id)
            if await ctx.start_reroll_voice_step(cq.bot, chat_id, job_id):
                await _safe_edit_markup(cq.message, kb=None)
            return

        if action == "swapvoice" and len(parts) >= 4:
            target_vk_cb = parts[3].strip().lower()
            if len(parts) >= 5 and parts[4].isdigit():
                if int(parts[4]) != _get_card_rev(job):
                    await cq.answer("⚠️ Карточка устарела после правки — нажми кнопку на свежей карточке", show_alert=True)
                    return
            if job.state not in ("preview_ready", "done"):
                await cq.answer(f"Смена голоса сейчас недоступна ({job.state})", show_alert=True)
                return
            was_done_sw = job.state == "done"
            ans_sw = (
                "Меняю голос и пересобираю финальный MP4 ($0 кадры)…"
                if was_done_sw
                else "Меняю голос превью ($0 кадры)…"
            )
            await cq.answer(ans_sw)
            await ctx._disarm_pitch_auto_for_manual(job_id)
            if await ctx.start_swap_voice_step(
                cq.bot,
                chat_id,
                job_id,
                target_vk_cb,
                caller_uid=cq.from_user.id,
                caller_username=getattr(cq.from_user, "username", None) or "",
            ):
                # Готовое MP4 предыдущего голоса остаётся в чате для сравнения (убираем только старую клавиатуру)
                await _safe_edit_markup(cq.message, kb=None)
            return

        if action == "edit":
            # Атомарный CAS: нельзя сбрасывать активный `rendering`/`revoicing` или воскрешать `done`/`cancelled`!
            ok, _, reason = await ctx.st.claim_video_job_transition(
                job_id,
                ("script_edit", "preview_ready", "scene_failed", "failed"),
                "script_edit",
                check_global_busy=False,
                bump_attempt=False,
            )
            if not ok:
                await cq.answer(f"Сейчас недоступно ({reason})", show_alert=True)
                return
            await cq.answer("Режим правки текста")
            await _safe_edit_markup(cq.message, kb=None)
            script = job.script_dict()
            if script:
                ev_ed = _load_evidence_media(job)
                sent = await cq.bot.send_message(
                    chat_id,
                    _format_script_card(
                        job_id,
                        script,
                        assets_count=len(job.media_paths()),
                        evidence_media=ev_ed,
                        initial_script=job.initial_script_dict() if hasattr(job, "initial_script_dict") else None,
                    ),
                    parse_mode="HTML",
                    reply_markup=_kb_script_edit(job_id, script=script, evidence_media=ev_ed),
                )
                await ctx.st.update_video_job_if_state(job_id, ("script_edit",), card_msg_id=sent.message_id)
            else:
                await cq.bot.send_message(
                    chat_id,
                    f"Ответь новым текстом (<code>Текст: ...</code>) для задачи #{job_id}.",
                    parse_mode="HTML",
                )
            return

        if action == "force_render_noveo":
            await cq.answer("Подтверждено — собираю MP4 без Veo ($0.00)…")
            await ctx._disarm_pitch_auto_for_manual(job_id)
            if await ctx.start_render_step(cq.bot, chat_id, job_id, no_veo=True, force_vlm_override=True):
                await _safe_edit_markup(cq.message, kb=None)
            return

        if action == "force_render":
            await cq.answer("Подтверждено — запускаю финальный рендер MP4…")
            await ctx._disarm_pitch_auto_for_manual(job_id)
            if await ctx.start_render_step(cq.bot, chat_id, job_id, no_veo=True, force_vlm_override=True):
                await _safe_edit_markup(cq.message, kb=None)
            return

        if action == "render_noveo":
            await cq.answer("Собираю MP4 на статике ($0.00)…")
            await ctx._disarm_pitch_auto_for_manual(job_id)
            if await ctx.start_render_step(cq.bot, chat_id, job_id, no_veo=True, animate_scenes=[]):
                await _safe_edit_markup(cq.message, kb=None)
            return

        if action in ("render_full", "force_render_full", "render_rhythm", "force_render_rhythm", "render_anim14", "force_render_anim14"):
            await ctx._disarm_pitch_auto_for_manual(job_id)
            sum_act = _load_job_motion_plan_summary(job)
            n_beats_a = max(1, int(sum_act.get("n_shots") or 4))
            if action in ("render_full", "force_render_full"):
                anim_targets_cb = list(sum_act["full_indices"])
                ans_lbl = f"Оживляю все {len(anim_targets_cb)}/{n_beats_a} сцен + собираю MP4…"
            elif action in ("render_rhythm", "force_render_rhythm"):
                anim_targets_cb = list(sum_act["rhythm_indices"])
                ans_lbl = f"Оживляю ритм ({len(anim_targets_cb)}/{n_beats_a} сцен) + собираю MP4…"
            else:
                n_leg = len(sum_act.get("shots") or []) or max(2, len((job.script_dict() or {}).get("beats") or []) or 4)
                anim_targets_cb = sorted({1, n_leg})
                ans_lbl = "Оживляю крайние сцены + собираю MP4…"
            await cq.answer(ans_lbl)
            if await ctx.start_render_step(
                cq.bot,
                chat_id,
                job_id,
                no_veo=False,
                animate_scenes=anim_targets_cb,
                force_vlm_override=action.startswith("force_"),
            ):
                await _safe_edit_markup(cq.message, kb=None)
            return

        if action == "upgrade_veo":
            await cq.answer("Запускаю апгрейд анимации через Veo 3.1 Lite…")
            await ctx._disarm_pitch_auto_for_manual(job_id)
            if await ctx.start_render_step(cq.bot, chat_id, job_id, no_veo=False):
                await _safe_edit_markup(cq.message, kb=None)
            return

        if action == "render":
            await cq.answer("Запускаю финальный рендер MP4…")
            await ctx._disarm_pitch_auto_for_manual(job_id)
            if await ctx.start_render_step(cq.bot, chat_id, job_id, no_veo=True):
                await _safe_edit_markup(cq.message, kb=None)
            return

        if action == "ytmenu":
            if not ctx._is_superadmin(cq.from_user.id):
                await cq.answer("Загрузка на YouTube доступна только владельцу канала", show_alert=True)
                return
            if job_id in _YT_UPLOADING_JOBS:
                await cq.answer("⏳ Этот ролик уже заливается в YouTube, подожди окончания.", show_alert=True)
                return
            existing_yt = await _find_existing_yt_upload(ctx.st, job)
            if existing_yt is not None:
                await cq.answer("Уже загружено в YouTube Shorts", show_alert=False)
                await cq.bot.send_message(
                    chat_id,
                    f"✅ <b>Видео #{job_id} уже загружено в YouTube Shorts</b> (дубль предотвращён).\n"
                    f"▶️ <a href=\"{html.escape(existing_yt['url'])}\">Открыть Shorts</a> · "
                    f"🛠 <a href=\"{html.escape(existing_yt['studio_url'])}\">YouTube Studio</a>",
                    parse_mode="HTML",
                )
                return
            mp4_p = _job_mp4_path(job)
            if mp4_p is None:
                await cq.answer("Готовый MP4 не найден на диске", show_alert=True)
                return
            await ctx._disarm_pitch_auto_for_manual(job_id)
            meta_yt = _resolve_job_yt_meta(job)
            await cq.answer("Подготовил название и описание")
            sent_yt = await cq.bot.send_message(
                chat_id,
                _format_youtube_upload_preview(job_id, meta_yt["title"], meta_yt["description"]),
                parse_mode="HTML",
                reply_markup=_kb_youtube_upload_preview(job_id),
            )
            if hasattr(ctx.st, "patch_video_job_overrides_atomic"):
                await ctx.st.patch_video_job_overrides_atomic(
                    job_id,
                    {
                        "__yt_title": meta_yt["title"],
                        "__yt_desc": meta_yt["description"],
                        "__yt_card_msg_id": str(sent_yt.message_id),
                    },
                )
            else:
                latest_ytm = await ctx.st.get_video_job(job_id) or job
                ov_yt = latest_ytm.job_overrides()
                ov_yt["__yt_title"] = meta_yt["title"]
                ov_yt["__yt_desc"] = meta_yt["description"]
                ov_yt["__yt_card_msg_id"] = str(sent_yt.message_id)
                await ctx.st.update_video_job(job_id, job_overrides_json=json.dumps(ov_yt, ensure_ascii=False))
            return

        if action == "ytcancel":
            if hasattr(ctx.st, "patch_video_job_overrides_atomic"):
                await ctx.st.patch_video_job_overrides_atomic(job_id, {"__yt_card_msg_id": None})
            else:
                latest_ytc = await ctx.st.get_video_job(job_id) or job
                ov_yt = latest_ytc.job_overrides()
                ov_yt.pop("__yt_card_msg_id", None)
                await ctx.st.update_video_job(job_id, job_overrides_json=json.dumps(ov_yt, ensure_ascii=False))
            await cq.answer("Отменено")
            await _safe_edit_markup(cq.message, f"✖ Загрузка Видео #{job_id} в YouTube отменена.", kb=None)
            return

        if action == "ytgo":
            if not ctx._is_superadmin(cq.from_user.id):
                await cq.answer("Загрузка на YouTube доступна только владельцу канала", show_alert=True)
                return
            if job_id in _YT_UPLOADING_JOBS:
                await cq.answer("⏳ Загрузка этого ролика в YouTube уже идёт…", show_alert=True)
                return
            _YT_UPLOADING_JOBS.add(job_id)
            try:
                fresh_yt_job = await ctx.st.get_video_job(job_id) or job
                existing_yt = await _find_existing_yt_upload(ctx.st, fresh_yt_job)
                if existing_yt is not None:
                    await cq.answer("Уже загружено — повторная загрузка отменена", show_alert=True)
                    await _safe_edit_markup(
                        cq.message,
                        f"✅ <b>Видео #{job_id} уже загружено в YouTube Shorts</b> (дубль предотвращён).\n"
                        f"▶️ <a href=\"{html.escape(existing_yt['url'])}\">Открыть Shorts</a> · "
                        f"🛠 <a href=\"{html.escape(existing_yt['studio_url'])}\">YouTube Studio</a>",
                        kb=None,
                    )
                    return
                privacy_req = parts[3].strip().lower() if len(parts) >= 4 else "private"
                if privacy_req not in ("private", "public", "unlisted"):
                    privacy_req = "private"
                mp4_p = _job_mp4_path(fresh_yt_job)
                if mp4_p is None:
                    await cq.answer("Готовый MP4 не найден на диске", show_alert=True)
                    return
                meta_yt = _resolve_job_yt_meta(fresh_yt_job)
                await cq.answer("Заливаю ролик в YouTube Shorts…")
                await _safe_edit_markup(
                    cq.message,
                    f"⏳ Заливаю <b>Видео #{job_id}</b> в YouTube Shorts (<code>{html.escape(privacy_req)}</code>)…\n"
                    f"📌 {html.escape(meta_yt['title'])}",
                    kb=None,
                )
                try:
                    up_res = await asyncio.to_thread(
                        youtube_upload.upload_video_to_youtube,
                        mp4_p,
                        title=meta_yt["title"],
                        description=meta_yt["description"],
                        tags=meta_yt["tags"],
                        privacy_status=privacy_req,
                        category_id=meta_yt["category_id"],
                        default_language=meta_yt["default_language"],
                    )
                except youtube_upload.YouTubeUploadPermissionError as exc:
                    await _safe_edit_markup(
                        cq.message,
                        f"🔑 <b>Нет прав на загрузку в YouTube</b>\n\n"
                        f"{html.escape(str(exc))}\n\n"
                        "После обновления токена перезапусти <code>essayist-bot.service</code> и нажми кнопку снова.",
                        kb=_kb_youtube_upload_preview(job_id),
                    )
                    return
                except Exception as exc:
                    log.warning("YouTube upload failed for job #%s: %s", job_id, exc)
                    await _safe_edit_markup(
                        cq.message,
                        f"❌ <b>Не удалось залить Видео #{job_id} в YouTube:</b>\n<code>{html.escape(str(exc)[:350])}</code>",
                        kb=_kb_youtube_upload_preview(job_id),
                    )
                    return

                # Сначала фиксируем video_id в БД атомарно, чтобы даже при сетевом обрыве Telegram не допустить дубль.
                if hasattr(ctx.st, "patch_video_job_overrides_atomic"):
                    ov_yt = await ctx.st.patch_video_job_overrides_atomic(
                        job_id,
                        {"__yt_video_id": str(up_res["video_id"]), "__yt_card_msg_id": None},
                    )
                    if str(ov_yt.get("__pitch_auto_mode") or "") == "rhythm_yt" and hasattr(ctx.st, "set_pitch_auto_status_atomic"):
                        await ctx.st.set_pitch_auto_status_atomic(job_id, "uploaded_yt")
                else:
                    latest_yt_job = await ctx.st.get_video_job(job_id) or fresh_yt_job
                    ov_yt = latest_yt_job.job_overrides()
                    ov_yt["__yt_video_id"] = str(up_res["video_id"])
                    ov_yt.pop("__yt_card_msg_id", None)
                    if str(ov_yt.get("__pitch_auto_mode") or "") == "rhythm_yt":
                        ov_yt["__pitch_auto_status"] = "uploaded_yt"
                    await ctx.st.update_video_job(job_id, job_overrides_json=json.dumps(ov_yt, ensure_ascii=False))
                try:
                    await ctx.st.upsert_video_publication(
                        job_id,
                        "shorts",
                        url=str(up_res["url"]),
                    )
                except Exception as pub_exc:
                    log.warning("upsert_video_publication after YT upload failed for #%s: %s", job_id, pub_exc)
                await ctx._notify_pitch_batch_sync(cq.bot, chat_id, ov_yt.get("__pitch_batch_id"))

                audit_note = (
                    "\nℹ️ <i>Google принудительно поставил статус <b>private</b> (приложение ещё не проходило YouTube API Audit) — "
                    "просто открой ссылку в YouTube Studio ниже и поставь отложку за 2 тапа.</i>"
                    if up_res.get("locked_private_by_audit")
                    else ""
                )
                await _safe_edit_markup(
                    cq.message,
                    f"✅ <b>Видео #{job_id} загружено в YouTube Shorts!</b>\n\n"
                    f"📌 <b>{html.escape(str(up_res['title']))}</b>\n"
                    f"🔒 Статус: <code>{html.escape(str(up_res['privacy_status']))}</code>\n"
                    f"▶️ <a href=\"{html.escape(str(up_res['url']))}\">Открыть Shorts</a> · "
                    f"🛠 <a href=\"{html.escape(str(up_res['studio_url']))}\">YouTube Studio (отложка / обложка)</a>\n"
                    f"🔁 Связано с <code>/vloop</code> автоматически.{audit_note}",
                    kb=None,
                )
            finally:
                _YT_UPLOADING_JOBS.discard(job_id)
            return

        if action == "cover":
            cover_p = _job_cover_path(job)
            if cover_p is None:
                await cq.answer("Обложки на диске нет — пересобери MP4 ($0.00 на статике)", show_alert=True)
                return
            await cq.answer("Отправляю обложку…")
            # Документом: Telegram не пережимает файл, в YouTube Studio уходит исходный 1080×1920
            await cq.bot.send_document(
                chat_id,
                document=FSInputFile(str(cover_p), filename=f"cover_{job_id}.jpg"),
                caption=f"🖼 Обложка видео #{job_id} · 1080×1920 · для YouTube Studio",
            )
            return

        if action == "duben":
            await cq.answer("Запускаю EN-дубль…")
            await ctx.start_dub_en_step(cq.bot, chat_id, job_id, caller_uid=cq.from_user.id)
            return

        if action == "retry" and len(parts) >= 4:
            step_name = parts[3]
            if step_name == "script":
                await cq.answer("Повторяю шаг сценария…")
                await ctx.start_script_step(
                    cq.bot,
                    chat_id,
                    job_id,
                    allowed_from=("choose_format", "choose_lang", "choose_length", "needs_source_text", "script_edit", "failed"),
                    force_unfurl=True,
                    on_claimed=lambda: _safe_edit_markup(cq.message, kb=None),
                )
                return
            if step_name == "preview":
                await cq.answer("Повторяю шаг превью…")
                if await ctx.start_preview_step(cq.bot, chat_id, job_id):
                    await _safe_edit_markup(cq.message, kb=None)
                return
            if step_name == "render":
                await cq.answer("Повторяю финальный рендер…")
                if await ctx.start_render_step(cq.bot, chat_id, job_id):
                    await _safe_edit_markup(cq.message, kb=None)
                return

        await cq.answer("Неизвестное действие", show_alert=True)

    # Catch-all входящих сообщений админа и тестеров в ЛС (НЕ трогает слэш-команды, кроме фото с подписью /v или /e!)
    @router.message(_is_vid_msg, (F.text & ~F.text.startswith("/")) | F.photo)
    async def on_admin_incoming(message: Message) -> None:
        await _enqueue_message(message)

    return router
