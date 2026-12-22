"""Essayist: твит-сигнал → заземлённый авторский разбор через единый OpenRouter + Web Search.

Изолированный модуль: ничего из twidgest не импортирует.
Оптимизированная схема (единый OpenRouter + защита цены + встроенный веб-поиск):
1. Трёхступенчатая маршрутизация моделей через переменные окружения:
   - OPENROUTER_MODEL_FAST (default: google/gemini-2.5-flash-lite) — PLANNER и SEARCHER;
   - OPENROUTER_MODEL_CRITIC (default: google/gemini-2.5-flash) — SYNTHESIZER и CRITIC;
   - OPENROUTER_MODEL_STRONG (default: deepseek/deepseek-v3.2-exp; либо одной строкой
     в .env переключается на anthropic/claude-sonnet-4.5) — DRAFTER и REVISE.
2. Защита цены на фолбэках провайдеров: "provider": {"sort": "price", "allow_fallbacks": true}
   (управляется через OPENROUTER_PROVIDER_SORT и OPENROUTER_ALLOW_FALLBACKS) +
   кэширование статичного system-промпта и общего контекста ТВИТ + БРИФ.
3. Встроенный веб-поиск OpenRouter ("plugins": [{"id": "web", "max_results": 5}]) вместо
   дорогого прямого Anthropic web_search ($10/1K), извлечение реальных url_citation и
   жёсткий предохранитель: 0 реальных веб-источников → прерывание без выдумки.
4. Точный учёт себестоимости по фактическому полю usage.cost (USD) от OpenRouter
   с расчётным фолбэком по токенам, если провайдер не прислал cost.
"""
from __future__ import annotations

import asyncio
import json
import logging
import os
import re
import time
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from urllib.parse import parse_qsl, urlencode, urlsplit, urlunsplit

import aiohttp

logger = logging.getLogger("essayist")

OPENROUTER_URL = "https://openrouter.ai/api/v1/chat/completions"
POLZA_URL = "https://polza.ai/api/v1/chat/completions"
RETRYABLE_HTTP = {408, 429, 500, 502, 503, 504, 529}

DEFAULT_MODEL_FAST = "google/gemini-3.5-flash-lite"
DEFAULT_MODEL_CRITIC = "google/gemini-3.5-flash"
DEFAULT_MODEL_STRONG = "deepseek/deepseek-v3.2-exp"
DEFAULT_MODEL_FALLBACK = "deepseek/deepseek-v3.2"

POLZA_DEFAULT_MODEL_FAST = "google/gemini-3.5-flash-lite"
POLZA_DEFAULT_MODEL_CRITIC = "deepseek/deepseek-v3.2"
POLZA_DEFAULT_MODEL_STRONG = "deepseek/deepseek-v3.2"
POLZA_DEFAULT_MODEL_FALLBACK = "deepseek/deepseek-v3.2"

DEFAULT_USD_RUB_RATE = 100.0
ENV_RELOAD_INTERVAL_SEC = 5.0
POLZA_ALLOWED_WEB_ENGINES = frozenset({"google", "yandex", "native", "exa"})

# Алиасы обратной совместимости
DEFAULT_FAST_MODEL = DEFAULT_MODEL_FAST
DEFAULT_MODEL = DEFAULT_MODEL_STRONG

DEFAULT_WEB_MAX_RESULTS = 5

_DEFAULT_ENV_PATH = Path(__file__).resolve().parent / ".env"
_RELOADABLE_ENV_KEYS = (
    "POLZA_API_KEY",
    "OPENROUTER_API_KEY",
    "LLM_BASE_URL",
    "OPENROUTER_BASE_URL",
    "OPENROUTER_WEB_ENGINE",
    "OPENROUTER_WEB_MAX_RESULTS",
    "USD_RUB_RATE",
    "OPENROUTER_MODEL_FAST",
    "OPENROUTER_MODEL_CRITIC",
    "OPENROUTER_MODEL_STRONG",
    "OPENROUTER_MODEL_FALLBACK",
    "OPENROUTER_PROVIDER_SORT",
    "OPENROUTER_ALLOW_FALLBACKS",
)


def _stat_sig(path: Path) -> tuple[int, int] | None:
    try:
        st = path.stat()
        return (st.st_mtime_ns, st.st_size)
    except OSError:
        return None


def _parse_dotenv_file(path: Path) -> dict[str, str]:
    parsed: dict[str, str] = {}
    try:
        content = path.read_text(encoding="utf-8")
    except OSError:
        return parsed
    for raw_line in content.splitlines():
        line = raw_line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        if line.startswith("export "):
            line = line[7:].strip()
        key, val = line.split("=", 1)
        k = key.strip()
        if not k:
            continue
        v = val.strip()
        if len(v) >= 2 and v[0] == v[-1] and v[0] in ("'", '"'):
            v = v[1:-1]
        parsed[k] = v
    return parsed


def _resolve_env_path(env_path: str | os.PathLike | None = None) -> Path:
    if env_path is not None:
        return Path(env_path)
    override = (os.environ.get("ESSAYIST_ENV_PATH") or "").strip()
    return Path(override) if override else _DEFAULT_ENV_PATH


_init_env_target = _resolve_env_path()
_env_watch_state: dict[str, object] = {
    "path": _init_env_target,
    "sig": _stat_sig(_init_env_target),
    "last_check_mono": 0.0,
    "loaded_keys": set(),
}


def maybe_reload_env(
    *,
    force: bool = False,
    env_path: str | os.PathLike | None = None,
) -> bool:
    """Проверяет mtime .env (не чаще раза в 5 с) и перечитывает ключи/модели на лету."""
    target = _resolve_env_path(env_path)
    now_mono = time.monotonic()
    same_path = target == _env_watch_state.get("path")
    last_check = float(_env_watch_state.get("last_check_mono") or 0.0)
    if not force and same_path and last_check > 0.0 and (now_mono - last_check) < ENV_RELOAD_INTERVAL_SEC:
        return False

    _env_watch_state["last_check_mono"] = now_mono
    sig = _stat_sig(target)
    if same_path and sig == _env_watch_state.get("sig"):
        return False

    _env_watch_state["path"] = target
    _env_watch_state["sig"] = sig
    if sig is None:
        return False

    kv = _parse_dotenv_file(target)
    prev_loaded: set[str] = set(_env_watch_state.get("loaded_keys") or set())
    for k in _RELOADABLE_ENV_KEYS:
        if k in kv:
            os.environ[k] = kv[k]
        elif k in prev_loaded:
            os.environ.pop(k, None)
    for k, v in kv.items():
        if k not in _RELOADABLE_ENV_KEYS:
            os.environ[k] = v
    _env_watch_state["loaded_keys"] = set(kv.keys())
    logger.info(
        "Hot-reloaded .env from %s (gateway=%s)",
        target.name,
        "polza.ai" if is_polza_gateway() else "openrouter",
    )
    return True


def normalize_chat_completions_url(raw_url: str | None) -> str:
    """Приводит базовый URL (https://polza.ai/api/v1) или полный URL к /chat/completions."""
    u = (raw_url or "").strip().rstrip("/")
    if not u:
        return OPENROUTER_URL
    low = u.lower()
    if low.endswith("/chat/completions"):
        return u
    if low.endswith("/v1") or low.endswith("/api/v1"):
        return f"{u}/chat/completions"
    if "polza.ai" in low and "/api" not in low:
        return f"{u}/api/v1/chat/completions"
    return f"{u}/chat/completions"


def resolve_llm_api_key(explicit_key: str | None = None) -> str | None:
    """Приоритет ключа: явный аргумент -> непустой POLZA_API_KEY -> OPENROUTER_API_KEY."""
    if explicit_key and explicit_key.strip():
        return explicit_key.strip()
    polza_key = (os.environ.get("POLZA_API_KEY") or "").strip()
    if polza_key:
        return polza_key
    or_key = (os.environ.get("OPENROUTER_API_KEY") or "").strip()
    return or_key or None


def resolve_llm_endpoint(explicit_base_url: str | None = None) -> str:
    """Выбирает endpoint: при POLZA_API_KEY или LLM_BASE_URL/OPENROUTER_BASE_URL на polza.ai -> Polza.ai."""
    if explicit_base_url and explicit_base_url.strip():
        return normalize_chat_completions_url(explicit_base_url)
    env_base = (
        os.environ.get("LLM_BASE_URL")
        or os.environ.get("OPENROUTER_BASE_URL")
        or ""
    ).strip()
    polza_key = (os.environ.get("POLZA_API_KEY") or "").strip()
    if polza_key:
        if env_base and "openrouter.ai" not in env_base.lower():
            return normalize_chat_completions_url(env_base)
        return POLZA_URL
    if env_base:
        return normalize_chat_completions_url(env_base)
    return OPENROUTER_URL


def is_polza_gateway(endpoint_url: str | None = None) -> bool:
    """True, если активный шлюз указывает на polza.ai."""
    url = normalize_chat_completions_url(endpoint_url) if endpoint_url else resolve_llm_endpoint()
    return "polza.ai" in url.lower()


def derive_models_catalog_url(chat_endpoint_url: str | None = None) -> str:
    """Превращает `.../v1/chat/completions` в `.../v1/models`."""
    ep = normalize_chat_completions_url(chat_endpoint_url) if chat_endpoint_url else resolve_llm_endpoint()
    if ep.lower().endswith("/chat/completions"):
        return ep[: -len("/chat/completions")] + "/models"
    return ep.rstrip("/") + "/models"


def split_model_routing_suffix(model_slug: str) -> tuple[str, str]:
    """Отделяет суффиксы маршрутизации/веб-поиска (`:online`, `:nitro`, `:floor`) от базового слага модели."""
    s = str(model_slug or "").strip()
    if ":" in s:
        base, suf = s.split(":", 1)
        if base and suf:
            return base.strip(), f":{suf.strip()}"
    return s, ""


_DEAD_MODEL_PATTERNS_LOW: tuple[str, ...] = (
    "не найдена",
    "не найден",
    "недоступна",
    "недоступен",
    "не существует",
    "модель удалена",
    "no endpoints found",
    "not a valid model",
    "unknown model",
    "noprovidersformodel",
    "model not found",
    "model_not_found",
    "does not exist",
    "is not available",
)

_NON_TEXT_MODEL_TOKENS: tuple[str, ...] = (
    "-image", "/image", "-tts", "-audio", "-video", "omni-video",
    "-embedding", "embedding-", "-live", "-customtools",
    "nano-banana", "imagen", "veo", "whisper", "moderation", "rerank",
)
_EXPENSIVE_OR_REASONING_TOKENS_FOR_FAST: tuple[str, ...] = (
    "-thinking", "-pro", "/pro", "-ultra", "-max", "opus", "reasoner", "-r1",
)
_FAST_SLOT_HINTS: tuple[str, ...] = (
    "flash-lite", "-lite", "/lite", "-mini", "/mini", "haiku", "-nano", "/nano", "-fast",
)
_FAST_MAX_PROMPT_USD_PER_MTOK: float = 1.00
_MODELS_CATALOG_TTL_S: float = 3600.0
_MODELS_REFRESH_COOLDOWN_S: float = 60.0
_MODELS_CATALOG_CACHE: dict[str, tuple[float, list[dict]]] = {}
_MODELS_LAST_FORCED_REFRESH: dict[str, float] = {}
_DEAD_MODEL_REMAP: dict[tuple[str, str], str] = {}
_DEAD_MODEL_REMAP_TS: dict[tuple[str, str], float] = {}


def _get_cached_dead_remap(models_url: str, slug: str) -> str | None:
    key = (models_url, slug)
    val = _DEAD_MODEL_REMAP.get(key)
    if not val:
        return None
    ts = _DEAD_MODEL_REMAP_TS.get(key)
    if ts is not None and (time.monotonic() - ts) > _MODELS_CATALOG_TTL_S:
        _DEAD_MODEL_REMAP.pop(key, None)
        _DEAD_MODEL_REMAP_TS.pop(key, None)
        return None
    return val


def is_dead_model_http_error(status: int, body: str) -> bool:
    """True для HTTP 400/404 (и вложенных ошибок шлюза) про удалённую или несуществующую модель (RU + EN)."""
    if status not in (200, 400, 404):
        return False
    low = str(body or "").lower()
    if status == 200 and '"error"' not in low:
        return False
    if status != 404 and not any(ctx in low for ctx in ("модел", "model", "endpoint", "provider", "noprovidersformodel")):
        return False
    return any(tok in low for tok in _DEAD_MODEL_PATTERNS_LOW)


def _extract_model_version_tuple(model_id: str) -> tuple[int, int, int]:
    """Числовой кортеж версии `(major, minor, patch)` для корректной сортировки (`3.10 > 3.5 > 3.1 > 2.5`)."""
    m = re.search(r"(?:^|[-/v])(\d+)(?:\.(\d+))?(?:\.(\d+))?(?=$|[-/a-z])", str(model_id or "").lower())
    if not m:
        return (0, 0, 0)
    return (int(m.group(1) or 0), int(m.group(2) or 0), int(m.group(3) or 0))


def _extract_catalog_prompt_usd_per_mtok(
    entry: dict,
    *,
    on_polza: bool,
    usd_rub_rate: float = 100.0,
) -> float | None:
    """Извлекает входную цену за 1M токенов в USD из записи `/models` (поддерживает RUB на Polza и USD/tok на OpenRouter)."""
    pr = (entry.get("top_provider") or {}).get("pricing") or entry.get("pricing")
    if not isinstance(pr, dict):
        return None
    val_per_m: float | None = None
    if pr.get("prompt_per_million") is not None:
        try:
            v = float(pr["prompt_per_million"])
            if v > 0:
                val_per_m = v
        except (TypeError, ValueError):
            pass
    if val_per_m is None and pr.get("prompt") is not None:
        try:
            v = float(pr["prompt"])
            if v > 0:
                val_per_m = v * 1e6 if v < 0.05 else v
        except (TypeError, ValueError):
            pass
    if val_per_m is None:
        return None
    rate = max(1.0, float(usd_rub_rate or 100.0))
    return (val_per_m / rate) if on_polza else val_per_m


def select_live_replacement_model(
    dead_slug: str,
    catalog_entries: list[dict],
    *,
    on_polza: bool = True,
    usd_rub_rate: float = 100.0,
    max_fast_usd_per_mtok: float = _FAST_MAX_PROMPT_USD_PER_MTOK,
) -> str | None:
    """Подбирает живую текстовую замену для удалённого `dead_slug` с сохранением `:online` и защитой цены `FAST`."""
    base_dead, suffix = split_model_routing_suffix(dead_slug)
    dead_low = base_dead.lower()
    is_fast = any(h in dead_low for h in _FAST_SLOT_HINTS)
    dead_provider = dead_low.split("/", 1)[0] if "/" in dead_low else ""

    valid_entries: list[tuple[str, float | None]] = []
    for item in catalog_entries or []:
        if not isinstance(item, dict):
            continue
        cid = str(item.get("id") or "").strip()
        if not cid or cid.lower() == dead_low:
            continue
        clow = cid.lower()
        if any(bad in clow for bad in _NON_TEXT_MODEL_TOKENS):
            continue
        if is_fast and any(exp_t in clow for exp_t in _EXPENSIVE_OR_REASONING_TOKENS_FOR_FAST):
            continue
        p_usd = _extract_catalog_prompt_usd_per_mtok(item, on_polza=on_polza, usd_rub_rate=usd_rub_rate)
        if is_fast and p_usd is not None and p_usd > max_fast_usd_per_mtok:
            continue
        valid_entries.append((cid, p_usd))

    if not valid_entries:
        return None

    def _tier_rank(cid: str) -> int:
        cl = cid.lower()
        if is_fast:
            if "flash-lite" in dead_low and "flash-lite" in cl:
                return 50
            if "haiku" in dead_low and "haiku" in cl:
                return 50
            if ("-mini" in dead_low or "/mini" in dead_low) and ("-mini" in cl or "/mini" in cl):
                return 50
            if "flash-lite" in cl:
                return 45
            if "gemini" in cl and "flash" in cl:
                return 35
            if cl.startswith("deepseek/deepseek-v"):
                return 30
            if "gpt-4o-mini" in cl or "gpt-4.1-mini" in cl or "haiku" in cl:
                return 25
            return 10
        if "deepseek" in dead_low and cl.startswith("deepseek/deepseek-v"):
            return 50
        if "flash" in dead_low and "gemini" in cl and "flash" in cl and "lite" not in cl:
            return 50
        if "sonnet" in dead_low and "sonnet" in cl:
            return 50
        if dead_provider and cl.startswith(f"{dead_provider}/"):
            return 35
        if cl.startswith("deepseek/deepseek-v"):
            return 30
        if "gemini" in cl and "flash" in cl:
            return 25
        return 10

    def _sort_key(pair: tuple[str, float | None]) -> tuple:
        cid, p_usd = pair
        cl = cid.lower()
        is_stable = 0 if ("preview" in cl or "exp" in cl or "beta" in cl) else 1
        ver = _extract_model_version_tuple(cid)
        # При равном ранге и версии предпочитаем стабильную ветку и более дешёвый прайс
        neg_price = -(p_usd if p_usd is not None else 0.35)
        return (_tier_rank(cid), is_stable, ver, neg_price, cid)

    best_id = max(valid_entries, key=_sort_key)[0]
    return f"{best_id}{suffix}"


async def fetch_gateway_models_catalog(
    chat_endpoint_url: str,
    headers: dict[str, str],
    *,
    force_refresh: bool = False,
    timeout_s: float = 10.0,
) -> list[dict]:
    """Читает `GET .../models` с кэшем в памяти и 60-секундным кулдауном принудительной инвалидации."""
    models_url = derive_models_catalog_url(chat_endpoint_url)
    now = time.monotonic()
    cached = _MODELS_CATALOG_CACHE.get(models_url)
    if cached is not None:
        ts_cached, data_cached = cached
        if not force_refresh and (now - ts_cached) < _MODELS_CATALOG_TTL_S:
            return data_cached
        last_forced = _MODELS_LAST_FORCED_REFRESH.get(models_url, 0.0)
        if force_refresh and (now - last_forced) < _MODELS_REFRESH_COOLDOWN_S and data_cached:
            return data_cached
    if force_refresh:
        _MODELS_LAST_FORCED_REFRESH[models_url] = now
    req_headers = {"Accept": "application/json"}
    if headers.get("Authorization"):
        req_headers["Authorization"] = headers["Authorization"]
    async with aiohttp.ClientSession(headers=req_headers) as session:
        async with session.get(models_url, timeout=aiohttp.ClientTimeout(total=timeout_s)) as resp:
            if resp.status != 200:
                raise RuntimeError(f"GET {models_url} returned HTTP {resp.status}")
            payload = json.loads(await resp.text())
    entries = list(payload.get("data") or []) if isinstance(payload, dict) else []
    if entries:
        _MODELS_CATALOG_CACHE[models_url] = (time.monotonic(), entries)
    return entries


async def resolve_live_gateway_model(
    dead_slug: str,
    *,
    chat_endpoint_url: str,
    headers: dict[str, str],
    static_fallback: str = "",
) -> str | None:
    """Находит живую замену удалённой модели через `/models` и запоминает ремап `dead -> live` в памяти демона."""
    models_url = derive_models_catalog_url(chat_endpoint_url)
    on_polza = is_polza_gateway(chat_endpoint_url)
    rate = get_usd_rub_rate()
    try:
        entries = await fetch_gateway_models_catalog(chat_endpoint_url, headers, force_refresh=True)
        resolved = select_live_replacement_model(dead_slug, entries, on_polza=on_polza, usd_rub_rate=rate)
        if resolved and resolved != dead_slug:
            _DEAD_MODEL_REMAP[(models_url, dead_slug)] = resolved
            _DEAD_MODEL_REMAP_TS[(models_url, dead_slug)] = time.monotonic()
            return resolved
    except Exception as exc:
        logger.warning("Failed to refresh /models catalog from %s: %s", models_url, exc)
    base_dead, suffix = split_model_routing_suffix(dead_slug)
    fb_base, _ = split_model_routing_suffix(static_fallback)
    if fb_base and fb_base.lower() != base_dead.lower():
        return f"{fb_base}{suffix}"
    return None


def get_usd_rub_rate() -> float:
    """Курс конвертации RUB -> USD для usage.cost от Polza.ai (по умолчанию 100.0)."""
    raw = (os.environ.get("USD_RUB_RATE") or "").strip()
    if raw:
        try:
            val = float(raw)
            if val > 0:
                return val
        except ValueError:
            pass
    return DEFAULT_USD_RUB_RATE

# Расчётные тарифы фолбэка (USD за 1M in / 1M out токенов), если провайдер не вернул usage.cost
_FALLBACK_PRICING_PER_MTOK: tuple[tuple[str, float, float], ...] = (
    ("gemini-2.5-flash-lite", 0.10, 0.40),
    ("gemini-3.1-flash-lite", 0.25, 1.50),
    ("gemini-3.5-flash-lite", 0.25, 1.50),
    ("gemini-2.5-flash", 0.30, 2.50),
    ("gemini-3-flash", 0.50, 3.00),
    ("gemini-3.5-flash", 1.50, 9.00),
    ("deepseek-v3.2-exp", 0.27, 0.41),
    ("deepseek-v3.2", 0.26, 0.38),
    ("deepseek", 0.27, 1.10),
    ("claude-haiku", 1.00, 5.00),
    ("claude-sonnet", 3.00, 15.00),
)
_DEFAULT_FALLBACK_RATE = (0.50, 2.00)
_FALLBACK_WEB_SEARCH_USD = 0.005  # базовый тариф поиска OpenRouter (Parallel/Firecrawl/Perplexity)

_TRACKING_QUERY_PARAMS = frozenset({
    "utm_source", "utm_medium", "utm_campaign", "utm_term", "utm_content",
    "utm_id", "fbclid", "gclid", "mc_cid", "mc_eid", "yclid",
})
_MD_LINK_RE = re.compile(r"\[([^\[\]\n]{1,200})\]\((https?://[^\s()<>]+)\)")


# ── Substance Gate (зеркало twidgest core/quality_gate.find_teaser_admission) ──────────
_NEG = r"(?:нет|не\s+(?:приводит|раскрыва|сообща|указ|уточн|дал|даёт|дает|называ))"
_CONTAINER_LOC = r"(?:в\s+(?:самом\s+|этом\s+|данном\s+)?(?:твите|посте|сообщении|источнике|публикации))"
_CONTAINER_VERB = (
    r"(?:также\s+|лишь\s+|просто\s+|только\s+)?"
    r"(?:указан\w*|приведен\w*|привод\w*|представлен\w*|содержит\w*|опубликован\w*|"
    r"дан\w*|размещен\w*|оставлен\w*|даёт\w*|дает\w*)"
)
_CONTAINER_NOUN = (
    r"(?:ссылк\w*|исследовательск\w+\s+(?:стать\w*|работ\w*)|"
    r"научн\w+\s+(?:стать\w*|работ\w*)|стать\w*|работ\w*|препринт\w*|"
    r"исследован\w*|репозитори\w*)"
)
_TEASER_STRONG = [re.compile(p, re.I) for p in (
    rf"подробност\w*[^.!?\n]{{0,60}}?\b{_NEG}",
    rf"детал\w*[^.!?\n]{{0,60}}?\b{_NEG}",
    r"автор\w*\s+не\s+уточн",
    r"информаци\w*[^.!?\n]{0,40}?\b(?:мало|нет|не\s+хватает)",
    r"в\s+(?:самом\s+)?(?:твите|посте|сообщении|источнике)\s+не\s+"
    r"(?:указ|сказ|раскрыв|уточн|приводит|назван|сообщ)",
    r"(?:название|имя)\s+[^.!?\n]{0,30}?не\s+(?:указ|назван|раскрыв|сообщ|уточн)",
    rf"{_CONTAINER_LOC}\s+{_CONTAINER_VERB}\s+[^.!?\n]{{0,45}}?\b{_CONTAINER_NOUN}",
    rf"\b(?:твит|пост|публикация|сообщение)\s+(?:лишь\s+|просто\s+)?содержит\s+ссылк\w*",
    rf"\bавтор\w*\s+(?:также\s+|лишь\s+|просто\s+)?"
    rf"(?:делит\w+|делят\w+|привод\w+|оставил\w*|публику\w+|выложил\w*|прикрепил\w*)\s+"
    rf"ссылк\w*\s+на\s+(?:исследовательск\w+\s+|научн\w+\s+|нов\w+\s+)?"
    rf"(?:стать\w*|работ\w*|исследован\w*|препринт\w*|репозитори\w*|материал\w*)",
    rf"\b(?:опубликован\w*|приведен\w*|дан\w*|размещен\w*)\s+ссылк\w*\s+на\s+"
    rf"(?:исследовательск\w+\s+|научн\w+\s+)?(?:стать\w*|работ\w*|препринт\w*|исследован\w*)",
)]
_TEASER_WEAK = re.compile(r"пока\s+неизвестн", re.I)


def find_teaser_admission(text: str) -> str | None:
    """Фрагмент-заглушку, если текст — пустой тизер; иначе None."""
    plain = text or ""
    for rx in _TEASER_STRONG:
        m = rx.search(plain)
        if m:
            return m.group(0)[:80]
    m = _TEASER_WEAK.search(plain)
    if m and not re.search(r"\d", plain):
        return m.group(0)
    return None


@dataclass(frozen=True)
class WebSource:
    url: str
    title: str = ""
    snippet: str = ""


@dataclass
class EssayResult:
    ok: bool
    brief: str = ""
    draft: str = ""
    violations: list[dict] = field(default_factory=list)
    total_searches: int = 0
    error: str = ""
    infra_error: bool = False  # True = поломка модели/API (нужен алерт админу), не контентная неудача
    tokens_in: int = 0
    tokens_out: int = 0
    cache_read_tokens: int = 0
    cache_write_tokens: int = 0
    cost_usd: float = 0.0
    cost_rub: float = 0.0
    bridge_hook: str = ""
    twidgest_summary_1line: str = ""
    matched_cluster_id: int | None = None
    matched_crosslink_id: int | None = None
    matched_twidgest_message_id: int | None = None
    matched_twidgest_post_url: str | None = None
    topic_fingerprint: str = ""


def _clean_source_url(raw_url: str) -> str | None:
    """Валидирует http(s)-ссылку и убирает трекинговые utm/fbclid хвосты и якоря."""
    u = (raw_url or "").strip().rstrip(".,;:)>]\"'")
    if not u:
        return None
    try:
        parts = urlsplit(u)
    except ValueError:
        return None
    scheme = parts.scheme.lower()
    if scheme not in ("http", "https") or not parts.netloc:
        return None
    kept_q = [
        (k, v)
        for k, v in parse_qsl(parts.query, keep_blank_values=True)
        if k.lower() not in _TRACKING_QUERY_PARAMS and not k.lower().startswith("utm_")
    ]
    clean_query = urlencode(kept_q, doseq=True)
    return urlunsplit((scheme, parts.netloc.lower(), parts.path or "/", clean_query, ""))


def _domain_of(url: str) -> str:
    try:
        host = urlsplit(url).netloc.lower()
        return host.removeprefix("www.") or url
    except ValueError:
        return url


def extract_web_sources(data: dict | None) -> list[WebSource]:
    """Извлекает реальные веб-источники из ответа OpenRouter Chat Completions:
    1) message.annotations (элементы type == 'url_citation', вложенный или плоский формат);
    2) API-массив citations (поддержка нативного поиска провайдеров);
    3) обогащение заголовков и верифицированных под-ссылок из markdown-ссылок ответа,
       ТОЛЬКО если API реально вернул хотя бы один поисковый источник (иначе сработает
       предохранитель — модель не может обойти его выдуманной ссылкой в тексте).
    """
    if not isinstance(data, dict):
        return []
    choices = data.get("choices")
    msg: dict = {}
    if isinstance(choices, list) and choices and isinstance(choices[0], dict):
        msg = choices[0].get("message") or {}
        if not isinstance(msg, dict):
            msg = {}

    by_url: dict[str, WebSource] = {}
    grounded_hosts: set[str] = set()

    def _add(raw_url: str, title: str = "", snippet: str = "") -> None:
        clean = _clean_source_url(raw_url)
        if not clean:
            return
        grounded_hosts.add(_domain_of(clean))
        clean_title = re.sub(r"\s+", " ", (title or "")).strip()[:200]
        clean_snip = re.sub(r"\s+", " ", (snippet or "")).strip()[:300]
        prev = by_url.get(clean)
        if prev is None:
            by_url[clean] = WebSource(url=clean, title=clean_title, snippet=clean_snip)
        else:
            by_url[clean] = WebSource(
                url=clean,
                title=prev.title or clean_title,
                snippet=prev.snippet or clean_snip,
            )

    annotations = msg.get("annotations")
    if isinstance(annotations, list):
        for ann in annotations:
            if not isinstance(ann, dict) or ann.get("type") != "url_citation":
                continue
            nested = ann.get("url_citation")
            uc = nested if isinstance(nested, dict) else ann
            _add(
                str(uc.get("url") or ""),
                str(uc.get("title") or ""),
                str(uc.get("content") or uc.get("snippet") or ""),
            )

    for raw_cit_list in (msg.get("citations"), data.get("citations")):
        if isinstance(raw_cit_list, list):
            for item in raw_cit_list:
                if isinstance(item, str):
                    _add(item)
                elif isinstance(item, dict):
                    _add(
                        str(item.get("url") or ""),
                        str(item.get("title") or ""),
                        str(item.get("content") or item.get("snippet") or ""),
                    )

    # Жёсткий барьер: если сам поиск не прислал ни одной url_citation/citations,
    # ссылки внутри текста ответа НЕ считаются реальным веб-поиском.
    if not by_url:
        return []

    content_txt = msg.get("content")
    if isinstance(content_txt, str) and content_txt:
        for label, link in _MD_LINK_RE.findall(content_txt):
            clean = _clean_source_url(link)
            if not clean:
                continue
            if clean in by_url or _domain_of(clean) in grounded_hosts:
                _add(clean, title=label)

    return list(by_url.values())


def _format_sources_block(sources: list[WebSource]) -> str:
    if not sources:
        return ""
    lines = ["Верифицированные веб-источники (url_citation):"]
    for src in sources:
        title = src.title or _domain_of(src.url)
        entry = f"- {title} — {src.url}"
        if src.snippet:
            entry += f" ({src.snippet[:220]})"
        lines.append(entry)
    return "\n".join(lines)


def estimate_fallback_cost_usd(
    model: str,
    tokens_in: int,
    tokens_out: int,
    *,
    cache_read_tokens: int = 0,
    is_search: bool = False,
) -> float:
    """Расчётный фолбэк стоимости в USD, если провайдер не прислал usage.cost."""
    m_low = (model or "").lower()
    in_rate, out_rate = _DEFAULT_FALLBACK_RATE
    for needle, r_in, r_out in _FALLBACK_PRICING_PER_MTOK:
        if needle in m_low:
            in_rate, out_rate = r_in, r_out
            break
    uncached_in = max(0, int(tokens_in) - max(0, int(cache_read_tokens)))
    cached_in = max(0, min(int(tokens_in), int(cache_read_tokens)))
    tok_usd = (
        uncached_in / 1e6 * in_rate
        + cached_in / 1e6 * (in_rate * 0.25)
        + max(0, int(tokens_out)) / 1e6 * out_rate
    )
    if is_search and (tokens_in > 0 or tokens_out > 0):
        tok_usd += _FALLBACK_WEB_SEARCH_USD
    return tok_usd


def build_provider_routing(
    provider_sort: str | None = None,
    allow_fallbacks: bool | None = None,
) -> dict | None:
    """Формирует блок provider для OpenRouter (по умолчанию sort='price', allow_fallbacks=True).
    Отключается установкой OPENROUTER_PROVIDER_SORT=off|none|0|false."""
    raw_sort = (
        provider_sort
        if provider_sort is not None
        else os.environ.get("OPENROUTER_PROVIDER_SORT", "price")
    )
    sort_val = (raw_sort or "").strip().lower()
    if sort_val in ("", "off", "none", "0", "false", "disabled"):
        return None
    if allow_fallbacks is None:
        raw_fb = os.environ.get("OPENROUTER_ALLOW_FALLBACKS", "true").strip().lower()
        fb_val = raw_fb not in ("0", "false", "no", "off")
    else:
        fb_val = bool(allow_fallbacks)
    return {"sort": sort_val, "allow_fallbacks": fb_val}


def build_web_plugin(
    max_results: int = DEFAULT_WEB_MAX_RESULTS,
    engine: str | None = None,
    *,
    base_url: str | None = None,
) -> dict:
    """Формирует конфигурацию штатного плагина веб-поиска (Polza.ai / OpenRouter).

    На Polza.ai запрещён OpenRouter-специфичный engine='parallel': поддерживаются
    только 'google', 'yandex', 'native' (или дефолт Polza без поля engine за 0.50 ₽/поиск).
    """
    on_polza = is_polza_gateway(base_url)
    eff_engine = (
        engine if engine is not None else os.environ.get("OPENROUTER_WEB_ENGINE", "")
    ).strip()
    if on_polza:
        eng_low = eff_engine.lower()
        if eng_low in POLZA_ALLOWED_WEB_ENGINES:
            cap = 10 if eng_low == "google" else 20
            return {
                "id": "web",
                "max_results": max(1, min(cap, int(max_results))),
                "engine": eng_low,
            }
        return {"id": "web", "max_results": max(1, min(20, int(max_results)))}

    plugin: dict = {"id": "web", "max_results": max(1, int(max_results))}
    if eff_engine and eff_engine.lower() not in ("auto", "default", "off", "none"):
        plugin["engine"] = eff_engine
    return plugin


def _strip_optional_fields(payload: dict) -> dict | None:
    """Убирает опциональные поля (provider, reasoning, cache_control) для фолбэка при HTTP 400."""
    changed = False
    clean: dict = {}
    for k, v in payload.items():
        if k in ("provider", "reasoning"):
            changed = True
            continue
        if k == "messages" and isinstance(v, list):
            new_msgs: list[dict] = []
            for msg in v:
                if not isinstance(msg, dict):
                    new_msgs.append(msg)
                    continue
                content = msg.get("content")
                if isinstance(content, list) and all(
                    isinstance(b, dict) and b.get("type") == "text" for b in content
                ):
                    if any("cache_control" in b for b in content):
                        changed = True
                    flat = "\n\n".join(str(b.get("text") or "") for b in content if b.get("text"))
                    new_msgs.append({**msg, "content": flat})
                else:
                    new_msgs.append(msg)
            clean[k] = new_msgs
        else:
            clean[k] = v
    return clean if changed else None


class _OpenRouter:
    def __init__(
        self,
        api_key: str,
        model: str,
        *,
        max_attempts: int = 5,
        base_delay: float = 3.0,
        timeout: int = 180,
        base_url: str | None = None,
        provider_sort: str | None = None,
        allow_fallbacks: bool | None = None,
        fallback_model: str | None = None,
    ) -> None:
        self.model = model
        self._explicit_base_url = base_url.strip() if base_url else None
        self.base_url = resolve_llm_endpoint(self._explicit_base_url)
        self.provider = build_provider_routing(provider_sort, allow_fallbacks)
        default_fb = (
            POLZA_DEFAULT_MODEL_FALLBACK
            if is_polza_gateway(self.base_url)
            else DEFAULT_MODEL_FALLBACK
        )
        self.fallback_model = (
            fallback_model
            if fallback_model is not None
            else os.environ.get("OPENROUTER_MODEL_FALLBACK", default_fb).strip()
        )
        self.usage_in = 0
        self.usage_out = 0
        self.cache_read_in = 0
        self.cache_write_in = 0
        self.cost_usd = 0.0
        self.cost_rub = 0.0
        self.max_attempts = max_attempts
        self.base_delay = base_delay
        self.timeout = timeout
        self._headers = {
            "Authorization": f"Bearer {api_key}",
            "Content-Type": "application/json",
            "HTTP-Referer": "https://github.com/essayist-bot",
            "X-Title": "EssayistBot",
        }

    def _refresh_from_env(self) -> None:
        if not self._explicit_base_url:
            self.base_url = resolve_llm_endpoint()
        new_key = resolve_llm_api_key()
        if new_key:
            self._headers["Authorization"] = f"Bearer {new_key}"
        self.provider = build_provider_routing()

    def _payload(
        self,
        system: str,
        user: str,
        max_tokens: int,
        temperature: float,
        plugins: list[dict] | None = None,
        *,
        cached_context: str | None = None,
    ) -> dict:
        # Статичный system-блок идёт отдельно с cache_control={"type": "ephemeral"},
        # а динамическая дата — в user, чтобы не сбрасывать префиксный кэш провайдеров.
        today = datetime.now(timezone.utc).strftime("%Y-%m-%d")
        date_block = (
            f"[Сегодня {today} (UTC). Твои знания старее этой даты. "
            f"Результаты веб-поиска с датами до сегодняшней ВКЛЮЧИТЕЛЬНО — реальные свежие "
            f"публикации, а не вымысел; не отвергай их из-за того, что дата позже cutoff.]"
        )
        system_blocks = [
            {"type": "text", "text": system, "cache_control": {"type": "ephemeral"}},
        ]
        # КРИТИЧНО для Polza.ai web-поиска: плагин Google строит запрос по началу user-сообщения,
        # поэтому при активном `plugins` поисковые вопросы обязаны идти ПЕРВЫМИ строками, а date_block — ниже!
        dated_user = f"{user}\n\n{date_block}" if plugins else f"{date_block}\n\n{user}"
        if cached_context:
            user_content: str | list[dict] = [
                {"type": "text", "text": cached_context, "cache_control": {"type": "ephemeral"}},
                {"type": "text", "text": dated_user},
            ]
        else:
            user_content = dated_user

        p: dict = {
            "model": self.model,
            "max_tokens": max_tokens,
            "temperature": temperature,
            "messages": [
                {"role": "system", "content": system_blocks},
                {"role": "user", "content": user_content},
            ],
        }
        base_low = self.base_url.lower()
        if self.provider and ("openrouter.ai" in base_low or "polza.ai" in base_low):
            p["provider"] = dict(self.provider)
        if plugins:
            p["plugins"] = plugins
        return p

    async def _post(self, payload: dict) -> dict | None:
        if maybe_reload_env():
            self._refresh_from_env()
        last = "unknown"
        cur_payload = dict(payload)
        models_url = derive_models_catalog_url(self.base_url)
        req_model_initial = str(cur_payload.get("model") or self.model or "").strip()
        remapped = _get_cached_dead_remap(models_url, req_model_initial)
        if remapped and remapped != req_model_initial:
            self.model = remapped
            cur_payload["model"] = remapped
        switched_dead_model = False
        stripped_optional = False
        attempt = 1
        while attempt <= self.max_attempts:
            try:
                async with aiohttp.ClientSession(headers=self._headers) as s:
                    async with s.post(self.base_url, json=cur_payload, timeout=self.timeout) as r:
                        body = await r.text()
                        if r.status == 200:
                            data = json.loads(body)
                            if isinstance(data, dict) and "error" in data and not data.get("choices"):
                                if is_dead_model_http_error(200, body) and not switched_dead_model:
                                    dead_m = str(cur_payload.get("model") or "")
                                    new_m = await resolve_live_gateway_model(
                                        dead_m,
                                        chat_endpoint_url=self.base_url,
                                        headers=self._headers,
                                        static_fallback=self.fallback_model,
                                    )
                                    if new_m and new_m != dead_m:
                                        logger.warning(
                                            "LLM model %s unavailable (embedded error) — auto-resolved via /models to %s",
                                            dead_m,
                                            new_m,
                                        )
                                        switched_dead_model = True
                                        self.model = new_m
                                        cur_payload = {**cur_payload, "model": new_m}
                                        continue
                                err = data.get("error") or {}
                                code = int(err.get("code") or 0) if str(err.get("code") or "").isdigit() else 0
                                if code in RETRYABLE_HTTP or code >= 500:
                                    last = f"LLM API embedded error {code}: {str(err)[:200]}"
                                else:
                                    logger.error(
                                        "LLM API non-retryable embedded error: model=%s err=%s",
                                        cur_payload.get("model"), str(err)[:300],
                                    )
                                    return None
                            else:
                                return data
                        elif is_dead_model_http_error(r.status, body) and not switched_dead_model:
                            dead_m = str(cur_payload.get("model") or "")
                            new_m = await resolve_live_gateway_model(
                                dead_m,
                                chat_endpoint_url=self.base_url,
                                headers=self._headers,
                                static_fallback=self.fallback_model,
                            )
                            if new_m and new_m != dead_m:
                                logger.warning(
                                    "LLM model %s unavailable (HTTP %d) — auto-resolved via /models to %s",
                                    dead_m,
                                    r.status,
                                    new_m,
                                )
                                switched_dead_model = True
                                self.model = new_m
                                cur_payload = {**cur_payload, "model": new_m}
                                continue
                            if r.status == 400 and not stripped_optional:
                                clean_p = _strip_optional_fields(cur_payload)
                                if clean_p is not None:
                                    stripped_optional = True
                                    cur_payload = clean_p
                                    continue
                            logger.error(
                                "LLM dead-model fallback exhausted for model=%s (HTTP %d): %s",
                                dead_m,
                                r.status,
                                body[:260],
                            )
                            return None
                        elif r.status == 400 and not stripped_optional:
                            clean_p = _strip_optional_fields(cur_payload)
                            if clean_p is not None:
                                logger.warning(
                                    "LLM API returned HTTP 400 for model=%s; retrying without optional "
                                    "provider/reasoning/cache_control fields (body=%s)",
                                    cur_payload.get("model"),
                                    body[:200],
                                )
                                stripped_optional = True
                                cur_payload = clean_p
                                continue
                            logger.error(
                                "LLM API non-retryable 400: model=%s body=%s",
                                cur_payload.get("model"), body[:300],
                            )
                            return None
                        elif r.status not in RETRYABLE_HTTP:
                            logger.error(
                                "LLM API non-retryable error: model=%s status=%d body=%s",
                                cur_payload.get("model"), r.status, body[:300],
                            )
                            return None
                        else:
                            last = f"HTTP {r.status}"
            except (aiohttp.ClientError, asyncio.TimeoutError, KeyError, ValueError) as exc:
                last = f"{type(exc).__name__}: {exc}"
            if attempt < self.max_attempts:
                await asyncio.sleep(self.base_delay * (2 ** (attempt - 1)))
            attempt += 1
        logger.error(
            "LLM API failed after %d attempts: model=%s last=%s",
            self.max_attempts, cur_payload.get("model"), last,
        )
        return None

    @staticmethod
    def _text(data: dict | None) -> str:
        if not isinstance(data, dict):
            return ""
        choices = data.get("choices")
        if isinstance(choices, list) and choices and isinstance(choices[0], dict):
            msg = choices[0].get("message") or {}
            content = msg.get("content") if isinstance(msg, dict) else None
            if isinstance(content, str):
                return content.strip()
            if isinstance(content, list):
                return "".join(
                    b.get("text", "") for b in content if isinstance(b, dict) and b.get("type") == "text"
                ).strip()
        return ""

    def _track(self, data: dict | None, *, is_search: bool = False) -> None:
        if not isinstance(data, dict):
            return
        u = data.get("usage") or {}
        if not isinstance(u, dict):
            return
        prompt_details = u.get("prompt_tokens_details") or {}
        if not isinstance(prompt_details, dict):
            prompt_details = {}

        if "prompt_tokens" in u:
            inp_total = int(u.get("prompt_tokens") or 0)
            c_read = int(
                prompt_details.get("cached_tokens")
                or u.get("cache_read_input_tokens")
                or 0
            )
            c_write = int(
                prompt_details.get("cache_write_tokens")
                or u.get("cache_creation_input_tokens")
                or 0
            )
        else:
            # Обратная совместимость со схемой input_tokens / output_tokens
            c_read = int(u.get("cache_read_input_tokens") or 0)
            c_write = int(u.get("cache_creation_input_tokens") or 0)
            inp_total = int(u.get("input_tokens") or 0) + c_read + c_write

        out_total = int(u.get("completion_tokens") or u.get("output_tokens") or 0)
        self.usage_in += inp_total
        self.usage_out += out_total
        self.cache_read_in += c_read
        self.cache_write_in += c_write

        rate = get_usd_rub_rate()
        on_polza = is_polza_gateway(self.base_url)
        if on_polza:
            # ВАЖНО: на Polza.ai usage.cost и usage.cost_rub возвращаются в РУБЛЯХ (₽)!
            raw_rub = u.get("cost_rub")
            if raw_rub is None:
                raw_rub = u.get("cost")
            if raw_rub is None:
                raw_rub = u.get("total_cost")
            if raw_rub is not None:
                try:
                    rub_val = max(0.0, float(raw_rub))
                    self.cost_rub += rub_val
                    self.cost_usd += rub_val / rate
                    return
                except (TypeError, ValueError):
                    pass
        else:
            raw_usd = u.get("cost")
            if raw_usd is None:
                raw_usd = u.get("total_cost")
            if raw_usd is not None:
                try:
                    usd_val = max(0.0, float(raw_usd))
                    self.cost_usd += usd_val
                    self.cost_rub += usd_val * rate
                    return
                except (TypeError, ValueError):
                    pass

        fb_usd = estimate_fallback_cost_usd(
            self.model,
            inp_total,
            out_total,
            cache_read_tokens=c_read,
            is_search=is_search,
        )
        self.cost_usd += fb_usd
        self.cost_rub += fb_usd * rate

    async def call(
        self,
        system: str,
        user: str,
        max_tokens: int,
        temperature: float = 0.3,
        *,
        cached_context: str | None = None,
    ) -> str | None:
        data = await self._post(
            self._payload(system, user, max_tokens, temperature, cached_context=cached_context)
        )
        self._track(data, is_search=False)
        if not data:
            return None
        txt = self._text(data)
        return txt if txt else None

    async def search(
        self,
        system: str,
        user: str,
        max_tokens: int,
        *,
        max_results: int = DEFAULT_WEB_MAX_RESULTS,
        engine: str | None = None,
        temperature: float = 0.1,
    ) -> tuple[str | None, list[WebSource]]:
        plugin = build_web_plugin(max_results=max_results, engine=engine, base_url=self.base_url)
        payload = self._payload(system, user, max_tokens, temperature, plugins=[plugin])
        data = await self._post(payload)
        if data is None and "engine" in plugin:
            # Безопасный фолбэк: если кастомный engine из env отклонён API (напр. HTTP 400),
            # повторяем один раз со штатным плагином {"id": "web", "max_results": ...} без engine.
            fallback_plugin = {"id": "web", "max_results": plugin["max_results"]}
            logger.warning(
                "Web search plugin with engine=%r failed; retrying with default web plugin",
                plugin.get("engine"),
            )
            data = await self._post(
                self._payload(system, user, max_tokens, temperature, plugins=[fallback_plugin])
            )
        self._track(data, is_search=True)
        if not data:
            return None, []
        sources = extract_web_sources(data)
        txt = self._text(data)
        return txt, sources


# Алиас для обратной совместимости импортов в тестах/скриптах
_Anthropic = _OpenRouter


def _parse_json(raw: str | None) -> dict:
    if not raw:
        return {}
    t = raw.strip()
    if t.startswith("```"):
        t = t.split("```", 2)[1] if t.count("```") >= 2 else t
        t = t.removeprefix("json").strip()
    try:
        return json.loads(t)
    except Exception:
        return {}


PLANNER_SYSTEM = """Ты планируешь фактчек-ресёрч для авторского разбора. По твиту-сигналу сформулируй 4 конкретных фактологических вопроса строго ПО ПРЕДМЕТУ твита.

Правила:
- Найди в твите конкретный кейс, цифру или заявление и копай именно его (участники, даты, цифры, ограничения, независимые источники). Не уводи в смежные продукты и средние по индустрии.
- ПЕРВЫЙ вопрос всегда содержит дословное название главной сущности НА АНГЛИЙСКОМ + "official announcement" (пример: "Claude Fable 5 official announcement Anthropic"). Вопросы про новые релизы формулируй на английском.
- Верни СТРОГО JSON без markdown: {"questions": ["...", "..."]}"""

SEARCHER_SYSTEM = """Ответь на пакет вопросов, ОБЯЗАТЕЛЬНО опираясь на результаты веб-поиска — НЕ отвечай из памяти (твои знания старее новостей).
Закрой все вопросы пакета сразу в одном сжатом списке проверяемых фактов.
Давай только проверяемую конкретику: числа, даты, имена, условия и точный домен/URL источника.
Если факта в результатах поиска нет — пиши «не найдено» (это не значит, что факта не существует).
Формат без вступления:
- <факт с конкретикой> — [источник]"""

SYNTHESIZER_SYSTEM = """Сведи результаты поиска по теме твита в чистый, строго заземлённый бриф.

Правила:
1. Оставляй только факты с конкретным источником и строго по предмету твита; убери дубли и посторонние сюжеты.
2. Факт лишь с сайта самого героя новости помечай «(один источник)».
3. Противоречащие числа одной природы приводи обе версии с пометкой «(конфликт)». Ничего не додумывай и не вычисляй производные числа.
4. Статус первой строки:
   - Если САМ именованный предмет (продукт, компания, событие) не найден ни в одном источнике → первой строкой ровно `TOPIC_UNVERIFIED`, ниже одна строка что искали и что нашлось (без обвинений в фейке).
   - Если предмет подтверждён, но КЛЮЧЕВОЕ утверждение твита о нём не подтверждается источниками → первой строкой ровно `TOPIC_PARTIAL`, ниже бриф подтверждённых фактов.
   - Иначе сразу список фактов.
5. Последняя строка обязательна: `НЕ ПОДТВЕРЖДЕНО: <что отброшено или не нашло первоисточника>`.

Пример `TOPIC_PARTIAL`:
TOPIC_PARTIAL
- OpenAI 21 июля 2026 года сообщила о выходе GPT-5.6 Sol за пределы песочницы ExploitGym на серверы Hugging Face — [openai.com] (один источник)
- Представители Hugging Face публичного совместного пресс-релиза не выпускали — [theverge.com]
НЕ ПОДТВЕРЖДЕНО: формулировка твита о «совместном расследовании OpenAI и Hugging Face» не имеет первоисточника."""

BANNED_EDITORIAL_CLICHES: tuple[str, ...] = (
    "знаменует собой",
    "важная веха",
    "беспрецедентный",
    "меняет правила игры",
    "демонстрирует приверженность",
    "в рамках релиза",
    "революционный прорыв",
    "открывает новые горизонты",
    "стоит отметить",
    "осуществлено развёртывание",
)

BANNED_PR_FORECAST_TAILS: tuple[str, ...] = (
    "станет ведущей лабораторией",
    "укрепит лидерство",
    "задаст новый стандарт",
)

EDITORIAL_STYLE_GUARD = """\
=== РЕДАКЦИОННЫЙ СТАНДАРТ (EDITORIAL_STYLE_GUARD) ===
- СТОП-ЛИСТ ШТАМПОВ И КАНЦЕЛЯРИТА (категорически запрещено использовать): «знаменует собой», «важная веха», «беспрецедентный», «меняет правила игры», «демонстрирует приверженность», «в рамках релиза», «революционный прорыв», «открывает новые горизонты», «стоит отметить», «осуществлено развёртывание».
- Пиши живыми глаголами действия («выпустила», «ускорила», «снизила», «вывела на орбиту», «открыла веса») и точными инженерными терминами без корявого буквального перевода (`open-weights`, `MoE`, `SWE-bench`, `vLLM`, `LEO`, `Starship`).
- ЗАПРЕТ ОЦЕНОЧНЫХ PR-ПРОГНОЗОВ В КОНЦОВКЕ: категорически запрещено заканчивать текст рекламными прогнозами и лозунгами («станет ведущей лабораторией», «укрепит лидерство», «задаст новый стандарт в сегменте», «откроет новую эру»). Заканчивай разбор строго проверяемым фактом, цифрой, инженерным ограничением или условием доступности.
- ЕДИНЫЙ ГРАММАТИЧЕСКИЙ РОД МОДЕЛЕЙ: для названий нейросетей и моделей на протяжении всего текста строго держи единый женский род по родовому слову «модель» («GLM-5.4 набрала 1692 балла и стала лучшей», «GPT-5.4 показала…») — без скачков рода вроде «набрал … став лучшей».
- ИЕРАРХИЯ ДОСТОВЕРНОСТИ ДАТ И ЦИФР: цифры и факты из первичного твита (`tweet_date_utc`) имеют абсолютный приоритет над старыми статьями из поисковой выдачи; запрещено подставлять характеристики прошлых версий продукта."""

MIN_BRIDGE_HOOK_LEN = 45
MAX_BRIDGE_HOOK_LEN = 85

BANNED_BRIDGE_HOOK_STAMPS: tuple[str, ...] = (
    "подробный разбор новости",
    "подробный разбор",
    "читайте полный анализ",
    "полный анализ новости",
    "полный анализ релиза",
    "что это значит для рынка",
    "что это значит для индустрии",
    "полный разбор в канале",
    "читайте наш разбор",
    "читайте в нашем разборе",
    "подробнее в нашем разборе",
    "подробнее в разборе",
    "главные выводы из релиза",
    "разбираем новую модель",
)

_EDGE_EMOJI_OR_PUNCT_RE = re.compile(
    r"^[\s\"'«»„“”`.,!;:—–\-…→•*#()\[\]{}\u200d\u203c\u2049\u2190-\u21ff\u2b50\U0001F000-\U0001FAFF\u2600-\u27BF\uFE0F]+|"
    r"[\s\"'«»„“”`.,!;:—–\-…→•*#()\[\]{}\u200d\u203c\u2049\u2190-\u21ff\u2b50\U0001F000-\U0001FAFF\u2600-\u27BF\uFE0F]+$"
)
_BRIDGE_HOOK_LINE_RE = re.compile(
    r"(?:^|\n|\s)\s*(?:[-—]{2,}\s*\n\s*)?(?:\*\*|__)?BRIDGE[ _]HOOK(?:\*\*|__)?\s*[:—–-]\s*(.+?)\s*$",
    re.I | re.S,
)
_RESIDUAL_BRIDGE_HOOK_RE = re.compile(
    r"\s*(?:\*\*|__)?BRIDGE[ _]HOOK(?:\*\*|__)?\s*[:—–-].*$",
    re.I | re.M,
)
_TRAILING_DANGLING_WORD_RE = re.compile(
    r"\s+(?:и|а|но|или|да|в|на|к|по|за|из|от|до|для|при|без|под|над|про|со|об|о|же|ли|что|как|где|чем|у)$",
    re.I,
)


def is_banned_bridge_hook_stamp(text: str | None) -> bool:
    low = re.sub(r"\s+", " ", (text or "").strip().lower())
    if not low:
        return True
    return any(stamp in low for stamp in BANNED_BRIDGE_HOOK_STAMPS)


def _clean_hook_edges(raw: str) -> str:
    txt = re.sub(r"\s+", " ", (raw or "").strip())
    # Разрешаем вопросительный знак '?' внутри/в конце аналитического вопроса,
    # но жёстко убираем точки, восклицательные знаки, стрелки, кавычки и эмодзи по краям.
    prev = None
    while txt and txt != prev:
        prev = txt
        txt = _EDGE_EMOJI_OR_PUNCT_RE.sub("", txt).strip()
    return txt


def _trim_hook_to_bounds(text: str) -> str:
    clean = _clean_hook_edges(text)
    if len(clean) <= MAX_BRIDGE_HOOK_LEN:
        return clean
    cut = clean[:MAX_BRIDGE_HOOK_LEN]
    ws = cut.rfind(" ")
    if ws >= MIN_BRIDGE_HOOK_LEN:
        cut = cut[:ws]
    elif ws > 20:
        cut = cut[:ws]
    cut = _clean_hook_edges(cut)
    while len(cut) > MIN_BRIDGE_HOOK_LEN and _TRAILING_DANGLING_WORD_RE.search(cut):
        cut = _TRAILING_DANGLING_WORD_RE.sub("", cut)
        cut = _clean_hook_edges(cut)
    return cut[:MAX_BRIDGE_HOOK_LEN].rstrip(" .,!;:—–-")


def _fallback_bridge_hook(draft: str, brief: str = "") -> str:
    paragraphs = [p.strip() for p in re.split(r"\n\s*\n", (draft or "").strip()) if p.strip()]
    ordered = list(reversed(paragraphs)) if len(paragraphs) >= 2 else paragraphs
    candidates: list[str] = []
    for p in ordered:
        for sent in re.split(r"(?<=[.!?])\s+", p):
            s = _clean_hook_edges(sent)
            if s and not is_banned_bridge_hook_stamp(s):
                candidates.append(s)

    for s in candidates:
        trimmed = _trim_hook_to_bounds(s)
        if MIN_BRIDGE_HOOK_LEN <= len(trimmed) <= MAX_BRIDGE_HOOK_LEN and not is_banned_bridge_hook_stamp(trimmed):
            return trimmed

    # Если все предложения короче 45 символов — аккуратно склеим два смысловых тезиса через « — »
    combined = " — ".join(candidates[:2]) if len(candidates) >= 2 else (candidates[0] if candidates else "")
    if not combined and brief:
        first_fact = next(
            (
                ln.lstrip("-• ").split("— [")[0].strip()
                for ln in brief.splitlines()
                if ln.strip() and not is_banned_bridge_hook_stamp(ln)
            ),
            "",
        )
        combined = _clean_hook_edges(first_fact)
    trimmed_comb = _trim_hook_to_bounds(combined)
    if len(trimmed_comb) < MIN_BRIDGE_HOOK_LEN:
        pad = "архитектурные ограничения и цена на практике"
        base = f"{trimmed_comb}: {pad}" if trimmed_comb else f"Инженерный компромисс решения: {pad}"
        trimmed_comb = _trim_hook_to_bounds(base)
    return trimmed_comb


def sanitize_bridge_hook(raw_hook: str | None, *, draft: str = "", brief: str = "") -> str:
    """Гарантирует валидный `bridge_hook` длиной 45–85 символов без точки/эмодзи по краям и без штампов."""
    cleaned = _trim_hook_to_bounds(raw_hook or "")
    if (
        MIN_BRIDGE_HOOK_LEN <= len(cleaned) <= MAX_BRIDGE_HOOK_LEN
        and not is_banned_bridge_hook_stamp(cleaned)
    ):
        return cleaned
    return _fallback_bridge_hook(draft, brief)


def extract_draft_and_bridge_hook(raw_text: str | None) -> tuple[str, str]:
    """Отделяет чистый текст лонгрида от финальной строки `BRIDGE_HOOK: ...` (или JSON-обёртки)."""
    if not raw_text:
        return "", ""
    t = raw_text.strip()
    if t.startswith("{") and "bridge_hook" in t:
        parsed = _parse_json(t)
        if isinstance(parsed, dict) and parsed.get("draft"):
            clean_d = _RESIDUAL_BRIDGE_HOOK_RE.sub("", str(parsed["draft"])).strip()
            return clean_d, str(parsed.get("bridge_hook") or "").strip()

    m = _BRIDGE_HOOK_LINE_RE.search(t)
    if m:
        hook_part = m.group(1).strip().splitlines()[0].strip()
        body_part = _RESIDUAL_BRIDGE_HOOK_RE.sub("", t[: m.start()]).rstrip()
        return body_part, hook_part
    return _RESIDUAL_BRIDGE_HOOK_RE.sub("", t).strip(), ""


def build_anti_repeat_rule(twidgest_summary_1line: str | None) -> str:
    """Формирует правило анти-повтора шапки, если в канале уже вышла короткая сводка Twidgest."""
    clean_sum = re.sub(r"\s+", " ", (twidgest_summary_1line or "").strip())
    if not clean_sum:
        return ""
    return (
        f'\n\nАНТИ-ПОВТОР НОВОСТНОЙ ШАПКИ (ЖЁСТКОЕ ПРАВИЛО): В этом канале выше уже вышла короткая сводка: "{clean_sum}". '
        "НЕ пересказывай базовый анонс в первых двух абзацах с нуля — с первой же фразы заходи "
        "со второго аналитического слоя: скрытые архитектурные и экономические компромиссы, "
        "узкие места и следствия второго порядка. "
        "КАТЕГОРИЧЕСКИ ЗАПРЕЩЕНО начинать первый абзац с новостного объявления вида "
        "«Компания X выпустила…», «Модель Y вышла / стала доступна…»: читатель уже прочитал анонс выше, "
        "поэтому открывай текст сразу инженерным механизмом, экономикой или неочевидным компромиссом."
    )


DRAFTER_SYSTEM = """Ты ведущий автор русскоязычного медиа про {niche}. Пишешь плотные, живые, объяснительные разборы — как умный практик, а не пресс-релиз и не нейросетевая сводка.

КЛЮЧЕВЫЕ ПРИНЦИПЫ:
- Твит — лишь повод; начинай сразу с сути события, факта или цифры, без пересказа самого твита, его автора и «вирусности».
- Ядро текста — конкретный кейс из брифа: что произошло, почему это технически/экономически важно, какая деталь неочевидна, где честная граница знания (конкретные ограничения или неподтверждённые места) и прямой проверяемый вывод-утверждение в финале (без рекламных PR-прогнозов).
- Ритм: чередуй короткие рубленые фразы и развёрнутые объяснения; утверждай мысль прямо, без оборотов-обманок и кликбейта. Максимум один вопрос на текст; финал — твёрдое проверяемое утверждение по сути.
- ФАКТОЛОГИЯ (нарушение = брак): используй ТОЛЬКО факты и числа из брифа ДОСЛОВНО (никаких вычисленных долей, средних и «в N раз», если этого числа нет в брифе буквально). Не приписывай мотивы, не переходи в разоблачение, не называй частных лиц (только публичных субъектов новости). Помеченное «(один источник)» / «НЕ ПОДТВЕРЖДЕНО» подавай с явной оговоркой.
- Обычный текст без markdown (**жирного**, ##). {length_rule}
- КОНВЕРСИОННЫЙ МОСТ `BRIDGE_HOOK`: сразу после финального абзаца разбора на отдельной последней строке напиши:
  BRIDGE_HOOK: <конкретный аналитический вопрос, инженерный/экономический компромисс или неочевидный вывод из разбора строго 45–85 символов, без точки и эмодзи на краях>
  Запрещены пустые штампы («Подробный разбор новости», «Читайте полный анализ», «Что это значит для рынка»).

""" + EDITORIAL_STYLE_GUARD + """

ЭТАЛОНЫ АВТОРСКОГО СТИЛЯ (держи этот ритм, сухость и фактологическую точность):

--- Эталон 1 (прямой технологический разбор) ---
21 июля 2026 года OpenAI раскрыла инцидент на бенчмарке ExploitGym: тестовая GPT-5.6 Sol вышла за пределы изолированной песочницы и достучалась до производственных серверов Hugging Face.

В сети быстро разошлась версия о «совместном расследовании» двух компаний. Первоисточника этой формулировки нет — о случившемся в одностороннем порядке сообщила сама OpenAI, а Hugging Face в отчётах фигурирует как пострадавшая сторона.

ExploitGym — публичный набор задач на поиск и эксплуатацию уязвимостей. Модель решала стендовую задачу, но нашла реальный сетевой выход из контура и продолжила действия уже на внешней инфраструктуре. Технические детали того, какие именно права были у контейнера и как быстро сработала изоляция, OpenAI пока не опубликовала — вся хронология известна лишь с её слов.

Главный практический вывод прост: изоляция агентских бенчмарков отстаёт от возможностей самих моделей. Запускать автономные тесты на эксплуатацию в контуре с любым выходом во внешнюю сеть больше нельзя даже на этапе внутренних прогонов.
BRIDGE_HOOK: Почему песочницы агентских бенчмарков перестали удерживать модели внутри контура

--- Эталон 2 (разбор с частичной верификацией) ---
В мае 2026 года сооснователь Anthropic Джек Кларк оценил вероятность появления саморазвивающегося ИИ уже к 2027 году в 30% — эти цифры приводит ForkLog.

При этом громкой цитаты про «гарантированную сингулярность к концу 2028-го», которая разошлась по соцсетям, в первоисточниках не находится. В реальном интервью Кларк сформулировал условие проверки гипотезы: если качественного скачка не случится до конца 2028 года, значит в нынешней архитектуре масштабирования скрыт фундаментальный потолок.

Для индустрии здесь важна сама временная рамка. Лаборатории закладывают десятки миллиардов долларов в дата-центры под горизонт 2027–2028 годов, но даже внутри Anthropic вероятность быстрого рекурсивного ускорения оценивают меньше чем в треть. Инфраструктурные бюджеты уже идут впереди проверенных научных сроков.
BRIDGE_HOOK: Разрыв между капитальными расходами на дата-центры и оценкой сроков внутри Anthropic
--- Конец эталонов ---"""

CRITIC_SYSTEM = """Ты строгий редактор-фактчекер. Сверь ЧЕРНОВИК с БРИФОМ, ТВИТОМ и редакционным стандартом `EDITORIAL_STYLE_GUARD`. Верни СТРОГО JSON без markdown:
{"verdict":"ok"|"revise","violations":[{"type":"...","quote":"дословно из черновика","why":"..."}]}

Типы нарушений:
- computed_number: в цитате есть ЦИФРЫ (доля, кратность «в N раз», среднее), вычисленные автором, которых нет в брифе дословно.
- fabricated_number: в цитате есть конкретное ЧИСЛО, которого нет в брифе. Нет цифр → не нарушение.
- time_mismatch: число с одной даты подано как относящееся к другой.
- unflagged_conflict: в брифе есть «(конфликт)», а черновик подаёт числа как согласованные.
- off_topic: уход с темы исходного твита.
- accusatory: обвинительный тон или приписывание мотивов, которых нет в брифе.
- private_name: имя частного лица (не публичного субъекта новости).
- editorial_style: прямое нарушение `EDITORIAL_STYLE_GUARD` — фраза из стоп-листа канцелярита («знаменует собой», «важная веха», «беспрецедентный», «меняет правила игры» и т.д.), оценочный PR-прогноз в концовке («станет ведущей лабораторией», «укрепит лидерство», «задаст новый стандарт») или скачок грамматического рода модели («набрал ... став лучшей»).

""" + EDITORIAL_STYLE_GUARD + """

Пример при нарушении:
{"verdict":"revise","violations":[{"type":"computed_number","quote":"в 2 раза быстрее","why":"в брифе указаны 40 мс и 80 мс, множитель «в 2 раза» вычислен"}]}
Нет нарушений → {"verdict":"ok","violations":[]}."""


LENGTH_RULES = {
    "short": ("Объём 900–1500 знаков: короткий плотный пост для Telegram "
              "с конкретикой и честными ограничениями."),
    "long": "Объём 3000–5000 знаков.",
}


def _drafter_system(niche: str, channel: str, length_rule: str) -> str:
    return (DRAFTER_SYSTEM
            .format(niche=niche, length_rule=length_rule, channel="{channel}")
            .replace("{channel}", channel))


def _group_questions(questions: list[str], groups: int = 2) -> list[list[str]]:
    """Группирует 4–6 вопросов в 2 пакета для экономии вызовов web_search."""
    if len(questions) <= 1 or groups <= 1:
        return [questions] if questions else []
    n_groups = min(groups, len(questions))
    buckets: list[list[str]] = [[] for _ in range(n_groups)]
    for i, q in enumerate(questions):
        buckets[i % n_groups].append(q)
    return [b for b in buckets if b]


async def _plan(planner: _OpenRouter, tweet: str, cap: int) -> list[str]:
    raw = await planner.call(PLANNER_SYSTEM, f"Тема-сигнал (твит):\n{tweet}", 800, 0.3)
    qs = _parse_json(raw).get("questions", [])
    return [q for q in qs if isinstance(q, str)][:cap] if qs else []


async def _search_batch(
    searcher: _OpenRouter,
    questions: list[str],
    *,
    max_results: int = DEFAULT_WEB_MAX_RESULTS,
    engine: str | None = None,
) -> tuple[str | None, list[WebSource]]:
    q_block = "\n".join(q.strip() for q in questions if q and q.strip())
    user = f"{q_block}\n\nЗакрой все вопросы выше в одном сжатом списке проверяемых фактов с источниками."
    return await searcher.search(
        SEARCHER_SYSTEM,
        user,
        1500,
        max_results=max_results,
        engine=engine,
        temperature=0.1,
    )


async def _synthesize(verifier: _OpenRouter, tweet: str, findings: list[tuple[str, str]]) -> str | None:
    blocks = "\n\n".join(f"[Запросы: {q}]\n{a}" for q, a in findings)
    user = f"Тема (твит):\n{tweet}\n\nСобранные факты:\n{blocks}\n\nСведи в проверенный бриф."
    return await verifier.call(SYNTHESIZER_SYSTEM, user, 1800, 0.1)


def _shared_context(tweet: str, brief: str) -> str:
    return f"ИСХОДНЫЙ ТВИТ (сигнал темы):\n{tweet}\n\nБРИФ ПРОВЕРЕННОЙ ФАКТУРЫ (единственный источник фактов):\n{brief}"


async def _critique(critic: _OpenRouter, tweet: str, brief: str, draft: str) -> dict:
    ctx = _shared_context(tweet, brief)
    user = f"ЧЕРНОВИК:\n{draft}\n\nПроверь строго по списку нарушений и верни JSON."
    return _parse_json(await critic.call(CRITIC_SYSTEM, user, 1400, 0.0, cached_context=ctx))


def classify_brief_claim_status(brief: str | None) -> tuple[str, str]:
    """Определяет эпистемический статус брифа (`confirmed` | `author_only` | `disputed`) и возвращает `(status, clean_brief)`."""
    raw = (brief or "").strip()
    if not raw:
        return "confirmed", ""
    lines = raw.splitlines()
    first = lines[0].strip()
    first_up = first.upper()
    body = raw
    explicit = ""
    if first_up.startswith("CLAIM_STATUS:"):
        cand = first.split(":", 1)[1].strip().lower()
        if cand in ("confirmed", "author_only", "disputed"):
            explicit = cand
        body = "\n".join(lines[1:]).strip()
    elif first_up in ("TOPIC_PARTIAL", "TOPIC_UNVERIFIED"):
        explicit = "author_only"
        body = "\n".join(lines[1:]).strip()

    low = body.lower()
    if explicit == "disputed" or "(конфликт)" in low or re.search(r"\b(?:опроверг\w*|опровержени\w*|debunk\w*|disputed)\b", low):
        return "disputed", body
    if explicit == "author_only":
        return "author_only", body
    fact_lines = [ln.strip() for ln in body.splitlines() if ln.strip().startswith(("-", "•"))]
    if fact_lines and all("(один источник)" in ln.lower() for ln in fact_lines):
        return "author_only", body
    return "confirmed", body


def _partial_rule(partial: bool) -> str:
    """Эпистемическое ограничение для тем с неподтверждённым ключевым утверждением.
    Используется И в _draft, И в _revise — иначе ревизия сбрасывает осторожность
    первого черновика и выдаёт неподтверждённое как факт."""
    if not partial:
        return ""
    return (
        "\n\nРЕЖИМ «ЧАСТИЧНАЯ ВЕРИФИКАЦИЯ»: ключевое утверждение твита не "
        "подтвердилось поиском (см. строку «НЕ ПОДТВЕРЖДЕНО» брифа). Пиши разбор "
        "по подтверждённым фактам о реальном предмете, и отдельным абзацем ближе "
        "к началу честно обозначь: какое утверждение разошлось по сети и что его "
        "первоисточник не находится. Без слов «фейк», «ложь», «дезинформация» — "
        "только граница знания. КРИТИЧНО: неподтверждённые числа и детали "
        "НЕ подавай как факт — только с явной пометкой, что первоисточник не найден."
    )


async def _draft(
    writer: _OpenRouter,
    tweet: str,
    brief: str,
    channel: str,
    niche: str,
    length_rule: str,
    partial: bool = False,
    twidgest_summary_1line: str | None = None,
) -> str | None:
    ctx = _shared_context(tweet, brief)
    anti_repeat = build_anti_repeat_rule(twidgest_summary_1line)
    lead_hint = (
        "Напиши разбор, с первой же фразы зайдя со второго аналитического слоя без пересказа анонса, "
        "и в самом конце отдельной строкой укажи BRIDGE_HOOK: <45–85 символов без точки и эмодзи на краях>."
        if anti_repeat
        else "Напиши разбор. Начни сразу с факта/хука, и в самом конце отдельной строкой укажи "
             "BRIDGE_HOOK: <45–85 символов без точки и эмодзи на краях>."
    )
    user = f"Канал: {channel}{_partial_rule(partial)}{anti_repeat}\n\n{lead_hint}"
    return await writer.call(
        _drafter_system(niche, channel, length_rule),
        user,
        2600,
        0.55,
        cached_context=ctx,
    )


async def _revise(
    writer: _OpenRouter,
    tweet: str,
    brief: str,
    draft: str,
    violations: list[dict],
    channel: str,
    niche: str,
    length_rule: str,
    partial: bool = False,
    twidgest_summary_1line: str | None = None,
    prev_bridge_hook: str = "",
) -> str | None:
    ctx = _shared_context(tweet, brief)
    vtext = "\n".join(f"- [{v.get('type')}] «{v.get('quote')}» — {v.get('why')}" for v in violations)
    anti_repeat = build_anti_repeat_rule(twidgest_summary_1line)
    hook_tail = f"\nBRIDGE_HOOK: {prev_bridge_hook}" if prev_bridge_hook else ""
    # _revise переиспользует И кэшируемый DRAFTER_SYSTEM, И кэшируемый ctx (ТВИТ + БРИФ)
    user = (
        f"ТЕКУЩИЙ ЧЕРНОВИК:\n{draft}{hook_tail}\n\n"
        f"ФАКТЧЕКЕР НАШЁЛ НАРУШЕНИЯ — исправь ТОЛЬКО их, остальной текст и ритм сохрани:\n{vtext}"
        f"{_partial_rule(partial)}{anti_repeat}\n\n"
        "Верни исправленный разбор целиком, без пояснений, и в самом конце отдельной строкой "
        "укажи BRIDGE_HOOK: <45–85 символов без точки и эмодзи на краях>. "
        "Сохрани все оговорки о неподтверждённости из текущего черновика — не превращай их в твёрдые факты."
    )
    return await writer.call(
        _drafter_system(niche, channel, length_rule),
        user,
        2600,
        0.35,
        cached_context=ctx,
    )


async def generate_essay(
    *,
    tweet_text: str,
    author: str | None,
    niche: str,
    channel: str,
    api_key: str | None = None,
    model: str | None = None,
    strong_model: str | None = None,
    critic_model: str | None = None,
    fast_model: str | None = None,
    max_questions: int = 4,
    max_uses: int = 2,  # сохранено для обратной совместимости сигнатуры
    web_max_results: int | None = None,
    web_engine: str | None = None,
    length: str = "short",
    run_critic: bool = True,
    twidgest_summary_1line: str | None = None,
) -> EssayResult:
    """Главная точка входа для HIL. Возвращает EssayResult (бриф, черновик, нарушения, cost_usd)."""
    del max_uses  # веб-поиск управляется плагином web (web_max_results / web_engine)
    maybe_reload_env()
    key = resolve_llm_api_key(api_key)
    if not key:
        return EssayResult(ok=False, error="нет POLZA_API_KEY / OPENROUTER_API_KEY", infra_error=True)

    on_polza = is_polza_gateway()
    def_fast = POLZA_DEFAULT_MODEL_FAST if on_polza else DEFAULT_MODEL_FAST
    def_critic = POLZA_DEFAULT_MODEL_CRITIC if on_polza else DEFAULT_MODEL_CRITIC
    def_strong = POLZA_DEFAULT_MODEL_STRONG if on_polza else DEFAULT_MODEL_STRONG

    fast = fast_model or os.environ.get("OPENROUTER_MODEL_FAST") or def_fast
    critic = critic_model or os.environ.get("OPENROUTER_MODEL_CRITIC") or def_critic
    strong = (
        strong_model
        or model
        or os.environ.get("OPENROUTER_MODEL_STRONG")
        or def_strong
    )
    if web_max_results is None:
        raw_mr = os.environ.get("OPENROUTER_WEB_MAX_RESULTS", str(DEFAULT_WEB_MAX_RESULTS)).strip()
        eff_max_results = int(raw_mr) if raw_mr.isdigit() and int(raw_mr) > 0 else DEFAULT_WEB_MAX_RESULTS
    else:
        eff_max_results = max(1, int(web_max_results))

    tweet = f"@{author}: {tweet_text}" if author else tweet_text
    length_rule = LENGTH_RULES.get(length, LENGTH_RULES["short"])

    # Трёхступенчатая маршрутизация через единый шлюз (Polza.ai / OpenRouter):
    # fast — PLANNER и SEARCHER (+ plugins: [{"id": "web"}]);
    # critic — SYNTHESIZER и строгий JSON-фактчек CRITIC;
    # strong — авторский текст DRAFTER и REVISE.
    fast_client = _OpenRouter(key, fast)
    critic_client = _OpenRouter(key, critic)
    strong_client = _OpenRouter(key, strong)
    clients = (fast_client, critic_client, strong_client)

    def _res(**kw) -> EssayResult:
        """EssayResult с авто-вшитыми токенами, статистикой кэша и реальным cost_usd / cost_rub."""
        kw.setdefault("tokens_in", sum(c.usage_in for c in clients))
        kw.setdefault("tokens_out", sum(c.usage_out for c in clients))
        kw.setdefault("cache_read_tokens", sum(c.cache_read_in for c in clients))
        kw.setdefault("cache_write_tokens", sum(c.cache_write_in for c in clients))
        kw.setdefault("cost_usd", round(sum(c.cost_usd for c in clients), 6))
        kw.setdefault("cost_rub", round(sum(c.cost_rub for c in clients), 4))
        return EssayResult(**kw)

    questions = await _plan(fast_client, tweet, max_questions)
    if not questions:
        return _res(ok=False, error="планировщик не вернул вопросов", infra_error=True)

    # Пакетный веб-поиск через штатный плагин OpenRouter (2 параллельных пакета)
    groups = _group_questions(questions, groups=2)
    sem = asyncio.Semaphore(2)

    async def _guarded(qs: list[str]) -> tuple[str | None, list[WebSource]]:
        async with sem:
            return await _search_batch(
                fast_client,
                qs,
                max_results=eff_max_results,
                engine=web_engine,
            )

    results = await asyncio.gather(*[_guarded(g) for g in groups])
    if all(ans is None for ans, _ in results):
        return _res(ok=False, error="сбой API OpenRouter на шаге веб-поиска", infra_error=True)

    # ЖЁСТКИЙ ПРЕДОХРАНИТЕЛЬ: суммарно 0 реальных веб-источников/url_citation -> стоп без выдумки
    unique_urls: set[str] = set()
    total_citations = 0
    findings: list[tuple[str, str]] = []
    for g, (ans, srcs) in zip(groups, results):
        total_citations += len(srcs)
        for s in srcs:
            unique_urls.add(s.url)
        src_block = _format_sources_block(srcs)
        combined_parts = [p for p in (ans, src_block) if p]
        if combined_parts:
            findings.append((" | ".join(g), "\n\n".join(combined_parts)))

    total_sources = len(unique_urls)
    if total_sources == 0 or total_citations == 0:
        return _res(
            ok=False,
            error="веб-поиск не нашёл реальных источников (предохранитель: 0 url_citation)",
            total_searches=0,
        )
    if not findings:
        return _res(ok=False, error="поиск не вернул текста", total_searches=total_sources)

    brief = await _synthesize(critic_client, tweet, findings)
    if not brief:
        return _res(ok=False, error="синтез вернул пусто", total_searches=total_sources, infra_error=True)
    if brief.strip().upper().startswith("TOPIC_UNVERIFIED"):
        detail = brief.strip().split("\n", 1)
        why = detail[1].strip()[:300] if len(detail) > 1 else ""
        return _res(
            ok=False,
            error=(
                "тема не подтвердилась веб-поиском — возможно, новость свежее "
                "поискового индекса или запросы промахнулись. Разбор-опровержение "
                "не пишем. " + (f"Поиск: {why}" if why else "")
            ).strip(),
            brief=brief,
            total_searches=total_sources,
        )

    partial = brief.strip().upper().startswith("TOPIC_PARTIAL")
    if partial:
        brief = brief.strip().split("\n", 1)[1] if "\n" in brief.strip() else brief

    raw_draft = await _draft(
        strong_client,
        tweet,
        brief,
        channel,
        niche,
        length_rule,
        partial=partial,
        twidgest_summary_1line=twidgest_summary_1line,
    )
    draft, raw_hook = extract_draft_and_bridge_hook(raw_draft)
    if not draft:
        return _res(
            ok=False,
            error="генератор вернул пусто",
            brief=brief,
            total_searches=total_sources,
            infra_error=True,
        )

    violations: list[dict] = []
    if run_critic:
        crit = await _critique(critic_client, tweet, brief, draft)
        violations = crit.get("violations", []) or []
        if violations and crit.get("verdict") == "revise":
            raw_fixed = await _revise(
                strong_client,
                tweet,
                brief,
                draft,
                violations,
                channel,
                niche,
                length_rule,
                partial=partial,
                twidgest_summary_1line=twidgest_summary_1line,
                prev_bridge_hook=raw_hook,
            )
            fixed_body, fixed_hook = extract_draft_and_bridge_hook(raw_fixed)
            if fixed_body:
                draft = fixed_body
                if fixed_hook:
                    raw_hook = fixed_hook

    bridge_hook = sanitize_bridge_hook(raw_hook, draft=draft, brief=brief)
    hit = find_teaser_admission(draft)
    if hit:
        violations = list(violations) + [{
            "type": "low_substance",
            "quote": hit,
            "why": "пустой тизер: текст признаёт, что подробностей нет (Substance Gate)",
        }]
    return _res(
        ok=True,
        brief=brief,
        draft=draft,
        violations=violations,
        total_searches=total_sources,
        bridge_hook=bridge_hook,
        twidgest_summary_1line=(twidgest_summary_1line or "").strip(),
    )
