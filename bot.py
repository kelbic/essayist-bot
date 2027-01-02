"""Essayist HIL-бот: /essay <channel_id> → разбор → карточка с кнопками → публикация.

Отдельный процесс, свой токен. База twidgest — только на чтение (candidates.py).
Своя БД (store.py). Постит своим токеном в target_chat_id канала владельца.

Мультитенант (вариант B): доступ через auth.py — суперадмин → допуск (Essayist Pro)
→ владение каналом. Таймер ходит по per-channel essay_config (opt-in, по умолчанию
выкл), уважает frequency_hours/last_run_at и шлёт карточку ВЛАДЕЛЬЦУ канала.
Онбординг: владелец жмёт /start (реестр bot_users), суперадмин выдаёт доступ
/grant, бот проверяет права в канале (getChat) перед включением автоподбора.
"""
from __future__ import annotations

import asyncio
import html
import json
import logging
import math
import os
import re
import sqlite3
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path

from aiogram import Bot, Dispatcher, F
from aiogram.exceptions import TelegramBadRequest
from aiogram.filters import Command, CommandObject
from aiogram.types import (
    BotCommand,
    CallbackQuery,
    InlineKeyboardButton,
    InlineKeyboardMarkup,
    LabeledPrice,
    Message,
    PreCheckoutQuery,
    ReplyParameters,
)
from dotenv import load_dotenv

import auth
import candidates
import crosslinks
import essayist as _essayist_mod
import store
import video_flow
import youtube_analytics
import youtube_rss
import leaderboard as yt_leaderboard
from essayist import generate_essay

load_dotenv()
ADMIN = int(os.environ.get("ADMIN_USER_ID", "0"))
DEFAULT_KELBIC_YOUTUBE_CHANNEL_ID = "UCYR9k55YiuTW6PkQBINCekg"

# Антифлуд для алертов админу об инфра-ошибках (мёртвая модель/API).
# Не чаще раза в 10 минут — чтобы шквал ошибок не завалил админа сотней сообщений.
_last_infra_alert: float = 0.0
_INFRA_ALERT_COOLDOWN = 600  # секунд


async def _alert_admin_infra(bot, error: str) -> None:
    """Шлёт админу алерт об инфра-ошибке (поломка модели/API) с антифлудом.
    Контентные неудачи (поиск не нашёл) сюда НЕ попадают — только infra_error.
    """
    global _last_infra_alert
    if ADMIN == 0:
        return
    now = time.time()
    if now - _last_infra_alert < _INFRA_ALERT_COOLDOWN:
        return  # недавно уже слали — не спамим
    _last_infra_alert = now
    try:
        await bot.send_message(
            ADMIN,
            f"🚨 <b>Essayist: сбой генерации (инфраструктура)</b>\n\n"
            f"Ошибка: <code>{error}</code>\n\n"
            f"Вероятная причина: модель в .env недоступна или сбой LLM-шлюза (Polza.ai / OpenRouter). "
            f"Проверь <code>POLZA_API_KEY</code> / <code>OPENROUTER_API_KEY</code> (/setpolza в Twidgest) и логи "
            f"(<code>journalctl -u essayist-bot</code>). "
            f"Разборы не генерируются, пока не починено.\n\n"
            f"<i>(следующий такой алерт — не раньше чем через 10 мин)</i>",
            parse_mode="HTML",
        )
    except Exception as exc:
        log.error("не смог отправить инфра-алерт админу: %s", exc)
TWIDGEST_DB = os.environ.get("TWIDGEST_DB", os.path.expanduser("~/twidgest-bot/twidgest.db"))
ESSBOT_DB = os.environ.get("ESSBOT_DB", "essayist.db")
OPENROUTER_KEY = _essayist_mod.resolve_llm_api_key()


def _active_api_key() -> str | None:
    """Подхватывает актуальный ключ из .env (hot-reload по mtime) с поддержкой monkeypatch."""
    global OPENROUTER_KEY
    if _essayist_mod.maybe_reload_env():
        OPENROUTER_KEY = _essayist_mod.resolve_llm_api_key()
    return _essayist_mod.resolve_llm_api_key() or OPENROUTER_KEY

logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
log = logging.getLogger("essayist-bot")

st = store.Store(ESSBOT_DB)
dp = Dispatcher()

TG_LIMIT = 4000
REASON_LABELS = {"fact": "факт-ошибка", "style": "стиль", "boring": "не интересно", "other": "другое"}
TICK_MINUTES = 30          # внутренний пульс таймера (не пользовательская настройка)
DEFAULT_FREQ_HOURS = 12    # частота разбора по умолчанию для канала
FRESH_HOURS = 24           # автоподбор берёт твиты не старше N часов (по queued_at)
MAX_PICK_ATTEMPTS = 3      # сколько кандидатов пробовать за тик, прежде чем сдаться
TRIAL_DAYS = 7             # срок триала Essayist Pro по умолчанию (/grant без аргумента)
INTERVAL_CHOICES = (3, 6, 9, 12, 24)

NO_ACCESS_CHANNEL = "Нет доступа к этому каналу — он не твой."
NO_ACCESS_DRAFT = "Нет доступа к этому черновику."
NO_PRO = ("Доступ не активен: триал закончился или ещё не выдавался "
          "(он включается автоматически на /start).\n"
          "Дальше — по подписке, кнопка ниже.")

PRICE_STARS_ESSAY = 1490
PAID_DAYS = 30
PAID_QUOTA = 20


def _buy_kb() -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(inline_keyboard=[[InlineKeyboardButton(
        text=f"💳 {PAID_DAYS} дней · {PAID_QUOTA} разборов — {PRICE_STARS_ESSAY}⭐",
        callback_data="esbuy")]])


async def _quota_take(uid: int) -> tuple[bool, str]:
    """Списать 1 разбор перед генерацией. (ok, текст_отказа)."""
    if _is_admin(uid):
        return True, ""
    ok, used, quota = await st.consume_essay(uid)
    if ok:
        return True, ""
    plan, used, quota, _exp = await st.quota_state(uid)
    return False, (
        f"📉 Лимит разборов исчерпан: {used}/{quota} за период.\n"
        f"Продолжить — {PRICE_STARS_ESSAY}⭐ за {PAID_DAYS} дней "
        f"({PAID_QUOTA} разборов)."
    )
NEED_ADMIN_RIGHTS = ("Бот не админ этого канала (или без права постинга). "
                     "Добавь @essayist_bot админом с правом Post Messages — потом включи.")


def _is_admin(uid: int) -> bool:
    return ADMIN != 0 and uid == ADMIN


def _bot_can_post(member) -> bool:
    """Может ли бот постить в канал по его членству: создатель или админ с can_post_messages."""
    status = getattr(member, "status", None)
    if status == "creator":
        return True
    if status == "administrator":
        return bool(getattr(member, "can_post_messages", False))
    return False


def _days_left(expires_at) -> int | None:
    """Сколько дней доступа осталось. None = бессрочно/нет даты; 0 = истёк."""
    if not expires_at:
        return None
    try:
        exp = datetime.fromisoformat(expires_at)
    except ValueError:
        return None
    if exp.tzinfo is None:
        exp = exp.replace(tzinfo=timezone.utc)
    delta = exp - datetime.now(timezone.utc)
    if delta.total_seconds() <= 0:
        return 0
    return delta.days + (1 if delta.seconds > 0 else 0)


def _is_unsearchable(res) -> bool:
    """Сработал ли предохранитель «0 веб-поисков» (тему стоит пропустить навсегда),
    в отличие от транзиентного сбоя API (тему можно ретраить)."""
    return bool(res and res.error and "поиск" in res.error.lower())


def _is_due(last_run_at: str | None, frequency_hours: int, now: datetime | None = None) -> bool:
    """Пора ли каналу новый разбор: никогда не запускался ИЛИ прошло >= frequency_hours."""
    if not last_run_at:
        return True
    now = now or datetime.now(timezone.utc)
    try:
        last = datetime.fromisoformat(last_run_at)
    except ValueError:
        return True
    if last.tzinfo is None:
        last = last.replace(tzinfo=timezone.utc)
    return (now - last).total_seconds() >= frequency_hours * 3600


async def _resolve_channel(uid: int, channel_id: int):
    """(ch, allowed): ChannelInfo из twidgest + право доступа.

    ch=None если канала нет. allowed=True если суперадмин ИЛИ (допущен И владелец).
    """
    ch = await candidates.get_channel(TWIDGEST_DB, channel_id)
    if not ch:
        return None, False
    allowed = auth.is_superadmin(uid, ADMIN) or (
        await st.user_enabled(uid) and ch.user_id == uid)
    return ch, allowed


async def _owns_draft(uid: int, did: int):
    """(d, allowed): черновик + право им управлять.

    Суперадмин — всегда. Иначе только владелец черновика. Старые черновики с
    owner_user_id=NULL (до миграции) доступны только суперадмину.
    """
    d = await st.get(did)
    if not d:
        return None, False
    allowed = auth.is_superadmin(uid, ADMIN) or (
        d.owner_user_id is not None and d.owner_user_id == uid)
    return d, allowed


def _chunks(text: str, size: int = TG_LIMIT) -> list[str]:
    """Бьём по абзацам, не разрывая слова; каждый кусок <= size."""
    out, cur = [], ""
    for para in text.split("\n\n"):
        piece = (cur + "\n\n" + para) if cur else para
        if len(piece) <= size:
            cur = piece
            continue
        if cur:
            out.append(cur)
        while len(para) > size:
            out.append(para[:size]); para = para[size:]
        cur = para
    if cur:
        out.append(cur)
    return out or [""]


# ── Атрибуция витрины (зеркало twidgest core/attribution) ────────────────────────────
# Подпись «→ Источник · Собрано @TwidgestBot» ведёт на deep-link src_c<channel_id>:
# регистрации с витрины учитывает /start twidgest (users.start_source).
TWIDGEST_BOT = os.environ.get("TWIDGEST_BOT_USERNAME", "TwidgestBot")
_ATTR_MODES = ("off", "digest_only", "all_posts")


def _attr_mode(info: dict | None, now: datetime | None = None) -> str:
    """Явный режим канала или авто: витрина админа/триал — all_posts, оплачен — off."""
    if not info:
        return "off"
    explicit = (info.get("attribution_mode") or "").strip().lower()
    if explicit in _ATTR_MODES:
        return explicit
    if info.get("user_id") == ADMIN:
        return "all_posts"
    paid = info.get("paid_until")
    if paid:
        try:
            now = now or datetime.utcnow()
            if datetime.fromisoformat(str(paid)) > now:
                return "off"
        except ValueError:
            pass
    return "all_posts"


def _footer_html(d, info: dict | None) -> str:
    """Подпись для разбора (это single-пост: digest_only/off — без подписи)."""
    if _attr_mode(info) != "all_posts":
        return ""
    link = f"https://t.me/{TWIDGEST_BOT}?start=src_c{int(d.channel_id)}"
    collected = f'<a href="{link}">Собрано @{TWIDGEST_BOT}</a>'
    if d.author and d.tweet_id and not str(d.tweet_id).startswith(("custom:", "pending:")):
        src = f"https://x.com/{d.author}/status/{d.tweet_id}"
        return f'<a href="{html.escape(src)}">→ Источник</a> · {collected}'
    return collected


def _publish_parts(draft: str, footer: str) -> list[tuple[str, str | None]]:
    """Куски публикации: [(текст, parse_mode)]. Разбор — простой текст; кусок с подписью
    уходит в HTML, поэтому сам текст экранируется (буквы те же, ссылки кликабельны).
    Не влезает с подписью в лимит — подпись отдельным сообщением."""
    parts: list[tuple[str, str | None]] = [(c, None) for c in _chunks(draft)]
    if not footer:
        return parts
    last = f"{html.escape(parts[-1][0])}\n\n{footer}"
    if len(last) <= TG_LIMIT:
        parts[-1] = (last, "HTML")
    else:
        parts.append((footer, "HTML"))
    return parts


def _kb_main(did: int) -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(inline_keyboard=[[
        InlineKeyboardButton(text="✅ Опубликовать", callback_data=f"pub:{did}"),
        InlineKeyboardButton(text="✍️ Сменить угол", callback_data=f"angle:{did}"),
        InlineKeyboardButton(text="❌ Отклонить", callback_data=f"rej:{did}"),
    ]])


def _kb_reasons(did: int) -> InlineKeyboardMarkup:
    row = [InlineKeyboardButton(text=lbl, callback_data=f"reason:{did}:{code}")
           for code, lbl in REASON_LABELS.items()]
    back = [InlineKeyboardButton(text="« назад", callback_data=f"back:{did}")]
    return InlineKeyboardMarkup(inline_keyboard=[row[:2], row[2:], back])


def _card(cand_title: str, author: str | None, niche: str, res) -> str:
    head = (f"📝 Разбор готов\nКанал: {cand_title} (ниша: {niche})\n"
            f"Источник: {('@' + author) if author else 'своя тема'}\nВеб-поисков: {res.total_searches}")
    tw_url = getattr(res, "matched_twidgest_post_url", None)
    tw_mid = getattr(res, "matched_twidgest_message_id", None)
    if tw_url or tw_mid:
        ref_lbl = tw_url if tw_url else f"msg #{tw_mid}"
        head += f"\n🔗 Связь с постом Twidgest: {ref_lbl}"
    hook = (getattr(res, "bridge_hook", "") or "").strip()
    if hook:
        head += f"\n🪝 Мост (bridge_hook): {hook} →"
    if res.violations:
        v = "\n".join(f"• [{x.get('type')}] {x.get('quote','')}" for x in res.violations)
        head += f"\n\n⚠️ Редактор отметил ({len(res.violations)}):\n{v}"
    else:
        head += "\n\n✅ Редактор: замечаний нет"
    head += "\n\nЧерновик — выше. Решение:"
    return head[:TG_LIMIT]


async def _generate_with_crosslink(
    *,
    channel_id: int,
    target_chat_id: int | str | None,
    tweet_id: str | None,
    tweet_url: str | None,
    tweet_text: str,
    author: str | None,
    niche: str,
    channel_title: str,
    preset_summary_1line: str | None = None,
):
    """Ищет утреннюю молнию Twidgest за 24ч в том же канале и запускает generate_essay с анти-повтором."""
    key = _active_api_key()
    match = None
    if target_chat_id is not None:
        match = await crosslinks.find_matching_twidgest_story(
            TWIDGEST_DB,
            telegram_chat_id=target_chat_id,
            twidgest_channel_id=channel_id,
            tweet_id=tweet_id,
            tweet_url=tweet_url,
            tweet_text=tweet_text,
            author=author,
            api_key=key,
        )

    eff_summary = (match.summary_1line if match else None) or preset_summary_1line
    gen_kwargs: dict = dict(
        tweet_text=tweet_text,
        author=author,
        niche=niche,
        channel=channel_title,
        api_key=key,
    )
    if eff_summary:
        gen_kwargs["twidgest_summary_1line"] = eff_summary

    res = await generate_essay(**gen_kwargs)
    if match is not None:
        res.matched_cluster_id = match.cluster_id
        res.matched_crosslink_id = match.crosslink_id
        res.matched_twidgest_message_id = match.twidgest_message_id
        res.matched_twidgest_post_url = match.twidgest_post_url
        res.twidgest_summary_1line = match.summary_1line
        res.topic_fingerprint = match.topic_fingerprint
        res.tokens_in = int(res.tokens_in or 0) + int(match.tokens_in or 0)
        res.tokens_out = int(res.tokens_out or 0) + int(match.tokens_out or 0)
        res.cost_usd = round(float(res.cost_usd or 0.0) + float(match.cost_usd or 0.0), 6)
        res.cost_rub = round(float(res.cost_rub or 0.0) + float(match.cost_rub or 0.0), 4)
    if res.ok and not (getattr(res, "bridge_hook", "") or "").strip():
        res.bridge_hook = _essayist_mod.sanitize_bridge_hook(
            "", draft=res.draft, brief=res.brief
        )
    if not getattr(res, "topic_fingerprint", ""):
        res.topic_fingerprint = crosslinks.fallback_topic_fingerprint(tweet_text, author)
    return res


def _draft_crosslink_kwargs(res, tweet_text: str, author: str | None) -> dict:
    return {
        "bridge_hook": (getattr(res, "bridge_hook", "") or "").strip(),
        "matched_cluster_id": getattr(res, "matched_cluster_id", None),
        "matched_crosslink_id": getattr(res, "matched_crosslink_id", None),
        "twidgest_message_id": getattr(res, "matched_twidgest_message_id", None),
        "twidgest_post_url": getattr(res, "matched_twidgest_post_url", None),
        "twidgest_summary_1line": (getattr(res, "twidgest_summary_1line", "") or "").strip() or None,
        "topic_fingerprint": (
            getattr(res, "topic_fingerprint", "")
            or crosslinks.fallback_topic_fingerprint(tweet_text, author)
        ),
    }


_DEEPLINK_PENDING_RE = re.compile(r"^essay_p(\d+)$")
_DEEPLINK_TWEET_RE = re.compile(r"^essay_(\d+)_([A-Za-z0-9_:-]+)$")


def parse_essay_deeplink(arg: str | None) -> tuple[str, int, str | None] | None:
    """Разбирает start-параметры из предложки Twidgest:
    - 'essay_p<pending_post_id>' -> ('pending', pending_post_id, None)
    - 'essay_<channel_id>_<tweet_id>' -> ('tweet', channel_id, tweet_id)
    """
    raw = (arg or "").strip()
    if not raw:
        return None
    mp = _DEEPLINK_PENDING_RE.match(raw)
    if mp:
        return ("pending", int(mp.group(1)), None)
    mt = _DEEPLINK_TWEET_RE.match(raw)
    if mt:
        return ("tweet", int(mt.group(1)), mt.group(2))
    return None


async def _handle_deeplink_essay(
    message: Message,
    uid: int,
    deeplink: tuple[str, int, str | None],
) -> None:
    """Запускает генерацию разбора по переходу из карточки предложки Twidgest."""
    if not await auth.is_entitled(st, uid, ADMIN):
        await message.answer(NO_PRO, reply_markup=_buy_kb())
        return

    kind, first_id, tweet_id = deeplink
    if kind == "pending":
        cand = await candidates.get_by_pending_post(TWIDGEST_DB, first_id)
        if not cand:
            await message.answer("⚠️ Карточка предложки не найдена в базе Twidgest.")
            return
        ch, allowed = await _resolve_channel(uid, cand.channel_id)
        if not ch or not ch.target_chat_id:
            await message.answer("Канал не найден или без target_chat_id.")
            return
        if not allowed:
            await message.answer(NO_ACCESS_CHANNEL)
            return
    else:
        ch, allowed = await _resolve_channel(uid, first_id)
        if not ch or not ch.target_chat_id:
            await message.answer("Канал не найден или без target_chat_id.")
            return
        if not allowed:
            await message.answer(NO_ACCESS_CHANNEL)
            return
        cand = await candidates.get_by_tweet(TWIDGEST_DB, first_id, tweet_id or "")
        if not cand:
            await message.answer("⚠️ Твит не найден в базе канала.")
            return

    if not cand.target_chat_id:
        await message.answer("У канала нет target_chat_id.")
        return

    ok_q, deny = await _quota_take(uid)
    if not ok_q:
        await message.answer(deny, reply_markup=_buy_kb())
        return

    author_lbl = f"@{cand.author}" if cand.author else "источнику"
    await message.answer(
        f"🔎 Генерирую разбор по {author_lbl} (канал «{cand.title}», ниша: {cand.niche})… ~минуту."
    )
    res = await _generate_with_crosslink(
        channel_id=cand.channel_id,
        target_chat_id=cand.target_chat_id,
        tweet_id=cand.tweet_id,
        tweet_url=cand.url,
        tweet_text=cand.text,
        author=cand.author or None,
        niche=cand.niche,
        channel_title=cand.title,
    )
    await st.record_cost(
        cand.channel_id,
        uid,
        res.ok,
        res.total_searches,
        res.tokens_in,
        res.tokens_out,
        cost_usd=res.cost_usd,
    )
    if not res.ok:
        await st.refund_essay(uid)
        await message.answer(f"⚠️ Не получилось: {res.error}")
        if res.infra_error:
            await _alert_admin_infra(message.bot, res.error)
        return

    did = await st.create_draft(
        channel_id=cand.channel_id,
        owner_user_id=ch.user_id,
        tweet_id=cand.tweet_id,
        tweet_text=cand.text,
        author=cand.author or None,
        niche=cand.niche,
        target_chat_id=cand.target_chat_id,
        title=cand.title,
        brief=res.brief,
        draft=res.draft,
        violations=res.violations,
        total_searches=res.total_searches,
        **_draft_crosslink_kwargs(res, cand.text, cand.author or None),
    )
    for chunk in _chunks(res.draft):
        await message.answer(chunk)
    await message.answer(
        _card(cand.title, cand.author or None, cand.niche, res),
        reply_markup=_kb_main(did),
    )


@dp.message(Command("start"))
async def cmd_start(message: Message, command: CommandObject) -> None:
    uid = message.from_user.id
    await st.mark_started(uid)  # теперь таймер сможет писать этому владельцу первым
    just_granted = False
    if not _is_admin(uid):
        just_granted = await st.ensure_trial(uid)  # авто-триал, ровно один раз

    is_vid_tester = bool(_video_ctx is not None and not _is_admin(uid) and _video_ctx.is_video_user(message.from_user))
    if is_vid_tester and getattr(message.from_user, "username", None):
        await st.bind_video_tester_uid(message.from_user.username, uid)
    vid_guide = (
        "\n\n🎬 Доступ к генерации видео открыт:\n"
        "• Просто пришли текст, ссылку, пересланный пост или фото в этот чат (или /v <тема>)\n"
        "• Выбери язык (🇷🇺 RU / 🇬🇧 EN), один из 3 вариантов хука и любой из 5 шаблонов "
        "(🎬 Кино, 🎨 Мульт, 🎞 Мульт 35мм, 🕵️ True Crime, 🌋 Апокалипсис)\n"
        "• Править сценарий или конкретную сцену можно прямо текстом в ответ (например: «Сцена 2: ...»)"
    ) if is_vid_tester else ""

    deeplink = parse_essay_deeplink(command.args if command else None)
    if deeplink is not None:
        await _handle_deeplink_essay(message, uid, deeplink)
        return
    if await auth.is_entitled(st, uid, ADMIN):
        suffix = ""
        if just_granted and not is_vid_tester:
            suffix = (f"\n\n🎁 Включил триал: 7 дней и 20 разборов — без карты. "
                      f"Дальше — {PRICE_STARS_ESSAY}⭐ за {PAID_DAYS} дней.")
        elif not _is_admin(uid) and not is_vid_tester:
            plan, used, quota, exp = await st.quota_state(uid)
            dleft = _days_left(exp) if exp else None
            if quota >= 0:
                suffix = (f"\n\n📊 Разборов: {used}/{quota}"
                          + (f", осталось {dleft} дн." if dleft is not None else ""))
            elif dleft is not None:
                suffix = f"\n\nДоступ: осталось {dleft} дн."
        await message.answer(
            "Привет! Essayist Pro активирован.\n\n"
            "• /essay <id> — собрать разбор по теме канала (или своей)\n"
            "• /timer — автоподбор: вкл/выкл и частота по каналам\n\n"
            "Чтобы автоподбор постил, бот должен быть админом твоего канала с правом Post Messages."
            + vid_guide
            + suffix)
    elif is_vid_tester:
        await message.answer("Привет! Это Essayist." + vid_guide)
    else:
        await message.answer(
            "Привет! Это Essayist — бот авторских разборов для каналов.\n\n"
            "Твой триал уже использован, доступ закончился. Продолжить — "
            f"{PRICE_STARS_ESSAY}⭐ за {PAID_DAYS} дней ({PAID_QUOTA} разборов).",
            reply_markup=_buy_kb())


@dp.callback_query(F.data == "esbuy")
async def cb_esbuy(cq: CallbackQuery) -> None:
    await cq.answer()
    await cq.bot.send_invoice(
        chat_id=cq.from_user.id,
        title=f"Essayist — {PAID_DAYS} дней",
        description=(f"{PAID_QUOTA} авторских разборов с веб-ресёрчем, "
                     f"HIL-редактурой и автоподбором по таймеру."),
        payload="essayist:30d",
        currency="XTR",
        prices=[LabeledPrice(label=f"{PAID_QUOTA} разборов / {PAID_DAYS} дней",
                             amount=PRICE_STARS_ESSAY)],
    )


@dp.pre_checkout_query()
async def on_pre_checkout(pcq: PreCheckoutQuery) -> None:
    await pcq.answer(ok=pcq.invoice_payload.startswith("essayist:"))


@dp.message(F.successful_payment)
async def on_paid(message: Message) -> None:
    sp = message.successful_payment
    if not sp or not (sp.invoice_payload or "").startswith("essayist:"):
        return
    uid = message.from_user.id
    new_exp = await st.activate_paid(uid, days=PAID_DAYS)
    log.info("payment: essayist paid by %d (%d stars, charge %s), until %s",
             uid, sp.total_amount, sp.telegram_payment_charge_id, new_exp)
    await message.answer(
        f"✅ Оплата получена! Доступ на {PAID_DAYS} дней, "
        f"квота {PAID_QUOTA} разборов.\n"
        f"Статус всегда в /start. Спасибо!")


# Расчётные константы ТОЛЬКО для старых записей essay_costs (до миграции cost_usd, где cost_usd == 0).
# Все новые генерации через OpenRouter пишут фактический usage.cost (USD) напрямую в essay_costs.cost_usd.
LEGACY_COST_IN_PER_MTOK = 3.0
LEGACY_COST_OUT_PER_MTOK = 15.0
LEGACY_COST_PER_1K_SEARCHES = 10.0


def _row_cost_usd(r: dict) -> float:
    """Точная стоимость канала в USD: фактический OpenRouter cost_usd + фолбэк для старых записей."""
    tracked = float(r.get("tracked_usd") or 0.0)
    legacy_usd = 0.0
    if int(r.get("legacy_runs") or 0) > 0:
        legacy_usd = (
            float(r.get("legacy_tin") or 0) / 1e6 * LEGACY_COST_IN_PER_MTOK
            + float(r.get("legacy_tout") or 0) / 1e6 * LEGACY_COST_OUT_PER_MTOK
            + float(r.get("legacy_searches") or 0) / 1000 * LEGACY_COST_PER_1K_SEARCHES
        )
    return tracked + legacy_usd


@dp.message(Command("costs"))
async def cmd_costs(message: Message, command: CommandObject) -> None:
    if not _is_admin(message.from_user.id):
        return
    _essayist_mod.maybe_reload_env()
    from datetime import datetime as _dt, timedelta as _td, timezone as _tz
    days = 7
    arg = (command.args or "").strip()
    if arg.isdigit():
        days = max(1, min(90, int(arg)))
    since = (_dt.now(_tz.utc) - _td(days=days)).isoformat()
    rows = await st.costs_since(since)
    vcost = await st.video_costs_since(since)
    v_runs = int(vcost.get("runs") or 0)
    vf_runs = int(vcost.get("flux_runs") or 0)
    vs_runs = int(vcost.get("search_runs") or 0)
    if not rows and v_runs == 0 and vf_runs == 0 and vs_runs == 0:
        await message.answer(f"За {days} дн. генераций не было.")
        return

    on_polza = _essayist_mod.is_polza_gateway()
    rate = _essayist_mod.get_usd_rub_rate()
    if on_polza:
        lines = [
            f"💸 <b>Себестоимость Essayist за {days} дн.</b> "
            f"(Polza.ai · курс {rate:g} ₽/$)\n"
        ]
    else:
        lines = [f"💸 <b>Себестоимость Essayist за {days} дн.</b> (OpenRouter USD)\n"]

    t_runs = 0
    t_usd = 0.0
    t_legacy = 0
    for r in rows:
        runs = int(r["runs"] or 0)
        usd = _row_cost_usd(r)
        per = usd / runs if runs else 0.0
        t_runs += runs
        t_usd += usd
        t_legacy += int(r.get("legacy_runs") or 0)
        if on_polza:
            rub = usd * rate
            per_rub = per * rate
            lines.append(
                f"Канал {r['channel_id']}: {runs} генераций "
                f"(ок {r['ok_runs']}), источников {r['searches']}, "
                f"токены {r['tin']/1000:.0f}k/{r['tout']/1000:.0f}k → "
                f"<b>{rub:.2f} ₽</b> (${usd:.3f}; 1 лонгрид ≈ {per_rub:.2f} ₽ / ${per:.4f})"
            )
        else:
            lines.append(
                f"Канал {r['channel_id']}: {runs} генераций "
                f"(ок {r['ok_runs']}), источников {r['searches']}, "
                f"токены {r['tin']/1000:.0f}k/{r['tout']/1000:.0f}k → "
                f"<b>${usd:.3f}</b> (${per:.4f}/шт)"
            )
    if t_runs:
        avg = t_usd / t_runs
        pack_usd = avg * PAID_QUOTA
        if on_polza:
            tot_rub = t_usd * rate
            avg_rub = avg * rate
            pack_rub = pack_usd * rate
            lines.append(
                f"\nИтого: {t_runs} генераций, <b>{tot_rub:.2f} ₽</b> (<b>${t_usd:.3f}</b>).\n"
                f"• 1 лонгрид ≈ <b>{avg_rub:.2f} ₽</b> (${avg:.4f})\n"
                f"• Пакет {PAID_QUOTA} разборов ≈ <b>{pack_rub:.2f} ₽</b> "
                f"(<b>${pack_usd:.2f}</b>) себестоимости против {PRICE_STARS_ESSAY}⭐."
            )
        else:
            lines.append(
                f"\nИтого: {t_runs} генераций, <b>${t_usd:.3f}</b> "
                f"(${avg:.4f}/шт). Пакет {PAID_QUOTA} разборов ≈ "
                f"<b>${pack_usd:.2f}</b> себестоимости против {PRICE_STARS_ESSAY}⭐."
            )
        if t_legacy > 0:
            lines.append(
                f"<i>(включая {t_legacy} старых записей до миграции cost_usd по расчётному тарифу)</i>"
            )
    if v_runs > 0 or vf_runs > 0 or vs_runs > 0:
        v_usd = float(vcost.get("cost_usd") or 0.0)
        v_chars = int(vcost.get("chars") or 0)
        v_ok = int(vcost.get("ok_runs") or 0)
        vf_usd = float(vcost.get("flux_usd") or 0.0)
        vf_ok = int(vcost.get("flux_ok_runs") or 0)
        vs_usd = float(vcost.get("search_usd") or 0.0)
        vs_ok = int(vcost.get("search_ok_runs") or 0)
        v_tot_usd = float(vcost.get("total_cost_usd") if vcost.get("total_cost_usd") is not None else (v_usd + vf_usd + vs_usd))
        grand_usd = t_usd + v_tot_usd
        v_parts: list[str] = []
        if v_runs > 0:
            if on_polza:
                v_parts.append(
                    f"🎬 Видео TTS (ElevenLabs): {v_runs} запусков (ок {v_ok}), "
                    f"{v_chars} симв. → <b>{v_usd * rate:.2f} ₽</b> (${v_usd:.4f})"
                )
            else:
                v_parts.append(
                    f"🎬 Видео TTS (ElevenLabs): {v_runs} запусков (ок {v_ok}), "
                    f"{v_chars} симв. → <b>${v_usd:.4f}</b>"
                )
        if vf_runs > 0:
            if on_polza:
                v_parts.append(
                    f"🎨 Видео Flux (fal.ai): {vf_runs} пластин (ок {vf_ok}) → "
                    f"<b>{vf_usd * rate:.2f} ₽</b> (${vf_usd:.4f})"
                )
            else:
                v_parts.append(
                    f"🎨 Видео Flux (fal.ai): {vf_runs} пластин (ок {vf_ok}) → <b>${vf_usd:.4f}</b>"
                )
        if vs_runs > 0:
            if on_polza:
                v_parts.append(
                    f"🔎 Видео OSINT-поиск: {vs_runs} запросов (ок {vs_ok}) → "
                    f"<b>{vs_usd * rate:.2f} ₽</b> (${vs_usd:.4f})"
                )
            else:
                v_parts.append(
                    f"🔎 Видео OSINT-поиск: {vs_runs} запросов (ок {vs_ok}) → <b>${vs_usd:.4f}</b>"
                )
        if on_polza:
            v_parts.append(f"Всего (эссе + видео): <b>{grand_usd * rate:.2f} ₽</b> (<b>${grand_usd:.4f}</b>).")
        else:
            v_parts.append(f"Всего (эссе + видео): <b>${grand_usd:.4f}</b>.")
        lines.append("\n" + "\n".join(v_parts))
    await message.answer("\n".join(lines), parse_mode="HTML")


@dp.message(Command("grant"))
async def cmd_grant(message: Message, command: CommandObject) -> None:
    if not _is_admin(message.from_user.id):
        return
    tokens = (command.args or "").split()
    if not tokens:
        await message.answer(f"Формат: /grant <user_id> [дни|forever] [заметка]\n"
                             f"Без срока — триал на {TRIAL_DAYS} дн.")
        return
    try:
        uid = int(tokens[0])
    except ValueError:
        await message.answer("user_id должен быть числом. Формат: /grant <user_id> [дни|forever] [заметка]")
        return
    rest = tokens[1:]
    days: int | None = TRIAL_DAYS
    if rest and rest[0].lower() == "forever":
        days, rest = None, rest[1:]
    elif rest and rest[0].isdigit():
        days, rest = int(rest[0]), rest[1:]
    note = " ".join(rest) if rest else None
    await st.set_user_enabled(uid, True, note, days=days)
    period = "бессрочно" if days is None else f"{days} дн."
    started = await st.is_started(uid)
    tail = "" if started else "\n⚠️ Пользователь ещё не нажимал Start — попроси открыть бота и нажать /start."
    await message.answer(f"✅ Доступ выдан: {uid} ({period})" + (f" — {note}" if note else "") + tail)


@dp.message(Command("revoke"))
async def cmd_revoke(message: Message, command: CommandObject) -> None:
    if not _is_admin(message.from_user.id):
        return
    arg = (command.args or "").strip()
    try:
        uid = int(arg)
    except ValueError:
        await message.answer("Формат: /revoke <user_id>")
        return
    await st.set_user_enabled(uid, False)
    await message.answer(f"🚫 Доступ отозван: {uid}")


@dp.message(Command("grants"))
async def cmd_grants(message: Message, command: CommandObject) -> None:
    if not _is_admin(message.from_user.id):
        return
    rows = await st.list_entitled()
    if not rows:
        await message.answer("Список допущенных пуст.")
        return
    lines = []
    for r in rows:
        mark = "✅" if r["enabled"] else "🚫"
        started = "" if await st.is_started(r["user_id"]) else " · не нажал Start"
        note = f" — {r['note']}" if r.get("note") else ""
        if not r["enabled"]:
            per = ""
        elif r["expires_at"] is None:
            per = " · бессрочно"
        else:
            dl = _days_left(r["expires_at"])
            per = " · истёк" if dl == 0 else f" · {dl} дн."
        lines.append(f"{mark} {r['user_id']}{note}{per}{started}")
    await message.answer("Допуски Essayist Pro:\n" + "\n".join(lines))


async def _sync_video_testers_live() -> list[dict]:
    rows = await st.list_video_testers()
    if _video_ctx is not None:
        _video_ctx.sync_testers_from_rows(rows)
    return rows


@dp.message(Command("vgrant"))
async def cmd_vgrant(message: Message, command: CommandObject) -> None:
    if not _is_admin(message.from_user.id):
        return
    tokens = (command.args or "").split()
    if not tokens:
        await message.answer("Формат: /vgrant <@username | user_id> [заметка]")
        return
    target = tokens[0].strip()
    note = " ".join(tokens[1:]).strip() or None
    try:
        rec = await st.set_video_tester(target, True, note=note)
    except ValueError:
        await message.answer("Формат: /vgrant <@username | user_id> [заметка]")
        return
    await _sync_video_testers_live()
    lbl = f"@{rec['username']}" if rec["username"] else str(rec["user_id"])
    await message.answer(
        f"✅ Доступ к генерации видео открыт: {lbl}"
        + (f" — {note}" if note else "")
        + "\nПользователь может сразу писать боту текст/ссылку/фото или /v <тема>."
    )


@dp.message(Command("vrevoke"))
async def cmd_vrevoke(message: Message, command: CommandObject) -> None:
    if not _is_admin(message.from_user.id):
        return
    target = (command.args or "").strip()
    if not target:
        await message.answer("Формат: /vrevoke <@username | user_id>")
        return
    try:
        rec = await st.set_video_tester(target, False)
    except ValueError:
        await message.answer("Формат: /vrevoke <@username | user_id>")
        return
    await _sync_video_testers_live()
    lbl = f"@{rec['username']}" if rec["username"] else str(rec["user_id"])
    await message.answer(f"🚫 Доступ к генерации видео отозван: {lbl}")


@dp.message(Command("vusers"))
async def cmd_vusers(message: Message, command: CommandObject) -> None:
    if not _is_admin(message.from_user.id):
        return
    rows = await _sync_video_testers_live()
    if not rows:
        await message.answer("Список тестировщиков видео пуст.")
        return
    lines = []
    for r in rows:
        mark = "✅" if r.get("enabled") else "🚫"
        uname = f"@{r['username']}" if r.get("username") else ""
        uid_val = r.get("user_id")
        if uname and uid_val:
            who = f"{uname} (id={uid_val})"
        elif uname:
            who = f"{uname} (ещё не писал боту)"
        else:
            who = f"id={uid_val}"
        note = f" — {r['note']}" if r.get("note") else ""
        lines.append(f"{mark} {who}{note}")
    await message.answer("🎬 Допуски к генерации видео:\n" + "\n".join(lines))


@dp.message(Command("vpub"))
async def cmd_vpub(message: Message, command: CommandObject) -> None:
    """WP9: Трекер публикаций и сводка метрик удержания по реальным параметрам ролика."""
    if not _is_admin(message.from_user.id):
        return
    raw_args = (command.args or "").strip()
    if not raw_args:
        summary = await st.summarize_video_publications_by_profile()
        outlier_rep = await st.analyze_video_publication_outliers(outlier_mult=10.0)
        recent = outlier_rep.get("publications") or []
        if not summary:
            await message.answer(
                "📊 Публикаций пока нет.\n"
                "Записать метрики:\n"
                "<code>/vpub &lt;job_id&gt; &lt;shorts|reels|x&gt; &lt;url&gt; views=500 likes=25 hold3s=68 avg=84 comp=42 comments=5</code>",
                parse_mode="HTML",
            )
            return
        lines = ["📊 <b>Сводка публикаций по реальным параметрам роликов:</b>"]
        for s in summary:
            h3 = f"{s['avg_hold_3s']:.1f}%" if s.get("avg_hold_3s") is not None else "—"
            av = f"{s['avg_view_pct']:.1f}%" if s.get("avg_view_pct") is not None else "—"
            cp = f"{s['avg_completion']:.1f}%" if s.get("avg_completion") is not None else "—"
            param_parts = [str(s.get("visual_style") or "unknown")]
            if s.get("prompt_version"):
                param_parts.append(str(s["prompt_version"]))
            if int(s.get("scenes_count") or 0) > 0:
                param_parts.append(f"{int(s['scenes_count'])}sc")
            if s.get("motion_mode"):
                param_parts.append(str(s["motion_mode"]))
            if s.get("voice_id"):
                param_parts.append(str(s["voice_id"]))
            if s.get("topic_claim_status"):
                param_parts.append(f"claim:{s['topic_claim_status']}")
            param_parts.append(f"{s['script_profile']}/{s['captions_mode']}")
            param_lbl = " · ".join(html.escape(p) for p in param_parts)
            likes_tot = int(s.get("total_likes") or 0)
            likes_part = f" · 👍{likes_tot}" if likes_tot > 0 else ""
            lines.append(
                f"• <code>{param_lbl}</code>: "
                f"n={s['n']} · views={int(s['total_views'] or 0)}{likes_part} · 3s={h3} · avg={av} · comp={cp}"
            )
        meds = outlier_rep.get("medians") or {}
        if meds:
            med_txt = ", ".join(f"{html.escape(k)}: {int(round(v))} просм. (порог 10× = {int(round(v * 10))})" for k, v in sorted(meds.items()))
            lines.append(f"\n📏 <b>Медианы канала:</b> {med_txt}")
        p_fmts = outlier_rep.get("proven_formats") or []
        if p_fmts:
            lines.append("\n🏆 <b>Повторяющиеся форматы-выбросы:</b>")
            for pf in p_fmts[:4]:
                badge = "🏆 РАБОЧИЙ ШАБЛОН (≥2× 10x)" if pf.get("is_proven_10x") else ("⚡ Кандидат (≥2× 3x)" if pf.get("is_proven_3x") else "🔥 Одиночный 10x")
                lines.append(
                    f"• <code>{html.escape(str(pf['format_tag']))}</code> — {badge}: "
                    f"10×={pf['hits_10x']}, 3×={pf['hits_3x']} из n={pf['n']} (пик {pf['max_mult']:.1f}×)"
                )
        lines.append("\n<b>Последние (с атрибуцией, формулой хука и × к медиане):</b>")
        for r in recent[:6]:
            mult_v = float(r.get("outlier_mult") or 0.0)
            m_tag = f" · 🔥<b>{mult_v:.1f}×</b>" if r.get("is_10x") else (f" · ⚡{mult_v:.1f}×" if r.get("is_3x") else (f" · {mult_v:.1f}×" if mult_v > 0 else ""))
            cline = str(r.get("concept_line") or "").strip()
            c_part = f"\n   📋 <i>{html.escape(cline[:120])}</i>" if cline else ""
            attr_chips = [
                str(x) for x in (
                    r.get("visual_style") or r.get("theme"),
                    r.get("prompt_version"),
                    f"{int(r['scenes_count'])}sc" if int(r.get("scenes_count") or 0) > 0 else "",
                    r.get("motion_mode"),
                    r.get("voice_id"),
                    r.get("topic_claim_status"),
                ) if str(x or "").strip()
            ]
            attr_str = f" [<code>{html.escape(' · '.join(attr_chips))}</code>]" if attr_chips else ""
            lk_s = f" 👍{int(r.get('likes') or 0)}" if int(r.get("likes") or 0) > 0 else ""
            lines.append(
                f"• #{r['job_id']} [{html.escape(str(r['platform']))}]{attr_str} views={r['views']}{lk_s}{m_tag} "
                f"3s={r['hold_3s_pct'] if r['hold_3s_pct'] is not None else '—'}% "
                f"avg={r['avg_view_pct'] if r['avg_view_pct'] is not None else '—'}%{c_part}"
            )
        await message.answer("\n".join(lines), parse_mode="HTML")
        return

    toks = raw_args.split()
    if len(toks) < 2 or not toks[0].isdigit():
        await message.answer(
            "Формат: <code>/vpub &lt;job_id&gt; &lt;shorts|reels|x&gt; [url] [views=N] [likes=N] [hold3s=P] [avg=P] [comp=P] [comments=N]</code>",
            parse_mode="HTML",
        )
        return
    jid = int(toks[0])
    plat = toks[1].strip().lower()
    url = ""
    kv: dict[str, float] = {}
    str_kv: dict[str, str] = {}
    for tok in toks[2:]:
        if "=" in tok:
            k, v = tok.split("=", 1)
            k_low = k.strip().lower()
            v_str = v.strip()
            if k_low in ("published_at_utc", "pub_utc", "motion_mode", "voice_id", "visual_style", "prompt_version", "claim", "topic_claim_status"):
                str_kv[k_low] = v_str
                continue
            try:
                fval = float(v_str.rstrip("%"))
                if math.isfinite(fval) and -1e9 <= fval <= 1e12:
                    kv[k_low] = fval
            except ValueError:
                pass
        elif tok.startswith("http"):
            url = tok
    rec = await st.upsert_video_publication(
        jid,
        plat,
        url=url,
        views=int(kv["views"]) if "views" in kv else None,
        likes=int(kv["likes"]) if "likes" in kv else None,
        hold_3s_pct=kv.get("hold3s") if "hold3s" in kv else kv.get("hold_3s"),
        avg_view_pct=kv.get("avg") if "avg" in kv else kv.get("avg_view"),
        completion_pct=kv.get("comp") if "comp" in kv else kv.get("completion"),
        comments=int(kv["comments"]) if "comments" in kv else None,
        published_at_utc=str_kv.get("published_at_utc") or str_kv.get("pub_utc"),
        motion_mode=str_kv.get("motion_mode"),
        voice_id=str_kv.get("voice_id"),
        visual_style=str_kv.get("visual_style"),
        prompt_version=str_kv.get("prompt_version"),
        topic_claim_status=str_kv.get("topic_claim_status") or str_kv.get("claim"),
    )
    cline_saved = str(rec.get("concept_line") or "").strip()
    cline_note = f"\n📋 Формула: <i>{html.escape(cline_saved[:140])}</i>" if cline_saved else ""
    attr_saved = " · ".join(
        str(x) for x in (
            rec.get("visual_style"),
            rec.get("prompt_version"),
            f"{int(rec['scenes_count'])}sc" if int(rec.get("scenes_count") or 0) > 0 else "",
            rec.get("motion_mode"),
            rec.get("voice_id"),
            rec.get("topic_claim_status"),
        ) if str(x or "").strip()
    )
    attr_tail = f" · <code>{html.escape(attr_saved)}</code>" if attr_saved else ""
    await message.answer(
        f"✅ Записаны метрики публикации #{rec['job_id']} ({html.escape(str(rec['platform']))}): "
        f"views={rec['views']}, likes={rec.get('likes', 0)}, 3s={rec.get('hold_3s_pct')}, avg={rec.get('avg_view_pct')}, "
        f"comp={rec.get('completion_pct')} (<code>{html.escape(str(rec['script_profile']))}/{html.escape(str(rec['captions_mode']))}</code>{attr_tail}).{cline_note}",
        parse_mode="HTML",
    )


YOUTUBE_STATS_POLL_SECONDS = 3600


def _load_growth_loop_module():
    import sys as _sys

    tw_root = str(video_flow.TWIDGEST_ROOT)
    if tw_root not in _sys.path:
        _sys.path.insert(0, tw_root)
    from core import channel_growth_loop as cgl  # type: ignore[import-not-found]

    return cgl


def _playbook_file_path() -> Path:
    cgl = _load_growth_loop_module()
    p = cgl.resolve_playbook_path(essayist_db=st.db_path)
    return p if p is not None else (Path(st.db_path).resolve().parent / "channel_playbook.json")


def _read_saved_playbook() -> dict | None:
    p = _playbook_file_path()
    if not p.is_file():
        return None
    try:
        doc = json.loads(p.read_text("utf-8"))
        return doc if isinstance(doc, dict) else None
    except (OSError, ValueError):
        return None


def load_active_channel_playbook() -> dict | None:
    doc = _read_saved_playbook()
    if isinstance(doc, dict) and bool(doc.get("enabled", True)):
        return doc
    return None


async def refresh_channel_growth_playbook(
    st_obj: store.Store,
    *,
    use_llm: bool = False,
    llm_json_fn=None,
    now_utc: datetime | None = None,
) -> dict:
    """Пересчитывает двухконтурный `channel_playbook.json` (YouTube удержание + правки автора `Черновик ИИ -> Финал`)."""
    cgl = _load_growth_loop_module()
    await st_obj.backfill_initial_scripts_from_disk()
    pubs = await st_obj.list_enriched_publications_for_loop(limit=120)
    edit_jobs = await st_obj.list_author_edited_jobs_for_loop(limit=40)
    pb_path = cgl.resolve_playbook_path(essayist_db=st_obj.db_path) or (
        Path(st_obj.db_path).resolve().parent / "channel_playbook.json"
    )
    prev_pb = None
    if pb_path.is_file():
        try:
            prev_pb = json.loads(pb_path.read_text("utf-8"))
        except (OSError, ValueError):
            prev_pb = None
    res = await asyncio.to_thread(
        cgl.evolve_channel_playbook,
        pubs,
        edit_jobs=edit_jobs,
        prev_playbook=prev_pb if isinstance(prev_pb, dict) else None,
        use_llm=use_llm,
        llm_json_fn=llm_json_fn,
        now_utc=now_utc,
    )
    if res.get("ok") and isinstance(res.get("playbook"), dict):
        cgl.save_playbook_atomic(pb_path, res["playbook"])
        res["playbook_path"] = str(pb_path)
    return res


def _should_auto_evolve_with_llm(
    prev_pb: dict | None,
    *,
    min_interval_sec: int | None = None,
    min_new_settled: int | None = None,
    min_new_edits: int | None = None,
    current_settled: int | None = None,
    current_edited: int | None = None,
    now_utc: datetime | None = None,
) -> bool:
    """Автопилот Playbook: разрешает фоновый LLM-синтез правил не чаще 1 раза за cooldown (по умолчанию 72ч)
    и только после накопления достаточной новой выборки (+5 зрелых роликов или +5 новых правок автора),
    чтобы Playbook не переписывался на единичных сырых роликах (P2-06).
    """
    if not isinstance(prev_pb, dict) or prev_pb.get("evolved_by") != "llm_dual_loop_evolver":
        return True
    eff_interval = (
        min_interval_sec
        if min_interval_sec is not None
        else int(os.environ.get("PLAYBOOK_AUTO_LLM_COOLDOWN_SEC", str(72 * 3600)))
    )
    eff_min_settled = (
        min_new_settled
        if min_new_settled is not None
        else int(os.environ.get("PLAYBOOK_AUTO_LLM_MIN_NEW_SETTLED", "5"))
    )
    eff_min_edits = (
        min_new_edits
        if min_new_edits is not None
        else int(os.environ.get("PLAYBOOK_AUTO_LLM_MIN_NEW_EDITS", "5"))
    )
    raw_ts = str(prev_pb.get("last_llm_evolved_at_utc") or prev_pb.get("updated_at_utc") or "").strip()
    if raw_ts:
        try:
            dt = datetime.fromisoformat(raw_ts.replace("Z", "+00:00"))
            if dt.tzinfo is None:
                dt = dt.replace(tzinfo=timezone.utc)
            ref = now_utc or datetime.now(timezone.utc)
            if ref.tzinfo is None:
                ref = ref.replace(tzinfo=timezone.utc)
            if (ref - dt).total_seconds() < eff_interval:
                return False
        except ValueError:
            pass

    if current_settled is not None or current_edited is not None:
        base_settled = int(
            prev_pb.get("last_llm_settled_count")
            if prev_pb.get("last_llm_settled_count") is not None
            else (prev_pb.get("settled_count") or 0)
        )
        prev_ed = prev_pb.get("author_edit_stats") if isinstance(prev_pb.get("author_edit_stats"), dict) else {}
        base_edited = int(
            prev_pb.get("last_llm_edited_count")
            if prev_pb.get("last_llm_edited_count") is not None
            else (prev_ed.get("edited_jobs_count") or 0)
        )
        settled_delta = (int(current_settled) - base_settled) if current_settled is not None else 0
        edited_delta = (int(current_edited) - base_edited) if current_edited is not None else 0
        if settled_delta < eff_min_settled and edited_delta < eff_min_edits:
            return False
    return True


async def _on_video_job_rendered(job_id: int) -> None:
    """Контур 2: после сборки MP4 (`state='done'`), если автор правил черновик, обновляет счётчики
    (без повторного триггера на том же `job_id`, а LLM-пересборку запускает только после cooldown и +5 новых сигналов).
    """
    if os.environ.get("PYTEST_CURRENT_TEST"):
        return
    try:
        j = await st.get_video_job(job_id)
        if j is None or not j.initial_script_json or j.initial_script_json == j.script_json:
            return
        prev_pb = _read_saved_playbook()
        if isinstance(prev_pb, dict):
            prev_ed = prev_pb.get("author_edit_stats") if isinstance(prev_pb.get("author_edit_stats"), dict) else {}
            prev_ids = {int(x) for x in (prev_ed.get("edited_job_ids") or []) if str(x).isdigit()}
            if int(job_id) in prev_ids:
                return
        cgl = _load_growth_loop_module()
        pubs = await st.list_enriched_publications_for_loop(limit=120)
        edit_jobs = await st.list_author_edited_jobs_for_loop(limit=40)
        cohort = await asyncio.to_thread(cgl.evaluate_channel_cohorts, pubs)
        edit_rep = await asyncio.to_thread(
            cgl.extract_author_edit_diffs,
            edit_jobs,
            median_views=float(cohort.get("median_views") or 0.0),
        )
        auto_llm = _should_auto_evolve_with_llm(
            prev_pb,
            current_settled=int(cohort.get("settled_count") or 0),
            current_edited=int(edit_rep.get("edited_jobs_count") or 0),
        )
        res = await refresh_channel_growth_playbook(st, use_llm=auto_llm)
        if res.get("ok"):
            log.info(
                "growth_loop contour2 updated after edited job #%d -> playbook v%s (llm=%s)",
                job_id,
                res["playbook"]["version"],
                auto_llm,
            )
    except Exception as exc:
        log.warning("growth_loop contour2 post-render refresh skipped for #%d: %s", job_id, exc)


async def poll_youtube_channel_stats_once(
    st_obj: store.Store,
    *,
    channel_id: str = "",
    http_get=None,
    api_http_json=None,
    now_utc: datetime | None = None,
    auto_refresh_playbook: bool = True,
) -> dict:
    """Node 1: опрашивает YouTube RSS (+ YouTube Data/Analytics API при наличии ключей),
    автоматически связывает Shorts с `video_jobs`, пишет точки `6h/24h/48h/7d` и при новых данных обновляет Playbook.
    """
    saved_cid = await st_obj.get_setting("youtube_channel_id", "")
    cid = youtube_rss.resolve_configured_youtube_channel_id(channel_id, saved_cid)
    if not cid:
        return {"ok": False, "reason": "no_channel_id", "channel_id": ""}
    api_mode = youtube_analytics.describe_connection_mode()
    feed: dict = {}
    api_enrichment: dict = {}
    feed_source = "rss"

    # В проде при подключённом OAuth2 / Data API читаем список роликов напрямую через
    # стабильный Data API v3 (`playlistItems` + `videos.list`, 2 квоты/час), минуя частые `HTTP 503` у Atom RSS.
    prefer_data_api = (
        http_get is None
        and api_mode["mode"] != "rss_public"
        and (api_http_json is not None or not os.environ.get("PYTEST_CURRENT_TEST"))
    )
    if prefer_data_api:
        try:
            feed, api_enrichment = await asyncio.to_thread(
                youtube_analytics.fetch_channel_uploads_via_data_api,
                cid,
                max_results=25,
                http_json=api_http_json,
            )
            feed_source = "data_api"
        except Exception as data_exc:
            log.warning("youtube Data API feed failed (%s) — falling back to public RSS", data_exc)

    if not feed:
        try:
            feed = await asyncio.to_thread(youtube_rss.fetch_youtube_channel_feed, cid, http_get=http_get)
            feed_source = "rss"
        except Exception as rss_exc:
            if not prefer_data_api and (api_http_json is not None or (api_mode["mode"] != "rss_public" and not os.environ.get("PYTEST_CURRENT_TEST"))):
                log.warning("youtube_rss failed (%s) — falling back to Data API v3", rss_exc)
                feed, api_enrichment = await asyncio.to_thread(
                    youtube_analytics.fetch_channel_uploads_via_data_api,
                    cid,
                    max_results=25,
                    http_json=api_http_json,
                )
                feed_source = "data_api_fallback"
            else:
                raise

    entries = list(feed.get("entries") or [])
    if entries and not api_enrichment and (api_http_json is not None or (api_mode["mode"] != "rss_public" and not os.environ.get("PYTEST_CURRENT_TEST"))):
        try:
            vids = [str(e.get("video_id") or "") for e in entries if e.get("video_id")]
            api_enrichment = await asyncio.to_thread(
                youtube_analytics.fetch_optional_api_enrichment,
                vids,
                http_json=api_http_json,
            )
        except Exception as api_exc:
            log.warning("youtube_analytics optional enrichment degraded to RSS: %s", api_exc)

    snap = await st_obj.record_youtube_rss_snapshot(
        entries,
        channel_id=str(feed.get("channel_id") or cid),
        now_utc=now_utc,
        api_enrichment=api_enrichment or None,
    )
    playbook_refreshed = False
    if auto_refresh_playbook and not os.environ.get("PYTEST_CURRENT_TEST"):
        pb_p = (Path(st_obj.db_path).resolve().parent / "channel_playbook.json")
        has_settled_cp = any(c.get("checkpoint") in ("48h", "7d") for c in (snap.get("checkpoints_saved") or []))
        if not pb_p.is_file() or has_settled_cp:
            try:
                prev_pb = None
                if pb_p.is_file():
                    try:
                        prev_pb = json.loads(pb_p.read_text("utf-8"))
                    except (OSError, ValueError):
                        prev_pb = None
                cgl = _load_growth_loop_module()
                pubs_now = await st_obj.list_enriched_publications_for_loop(limit=120)
                edits_now = await st_obj.list_author_edited_jobs_for_loop(limit=40)
                cohort_now = await asyncio.to_thread(cgl.evaluate_channel_cohorts, pubs_now, now_utc=now_utc)
                edit_rep_now = await asyncio.to_thread(
                    cgl.extract_author_edit_diffs,
                    edits_now,
                    median_views=float(cohort_now.get("median_views") or 0.0),
                    now_utc=now_utc,
                )
                auto_llm = _should_auto_evolve_with_llm(
                    prev_pb,
                    current_settled=int(cohort_now.get("settled_count") or 0),
                    current_edited=int(edit_rep_now.get("edited_jobs_count") or 0),
                    now_utc=now_utc,
                )
                pb_res = await refresh_channel_growth_playbook(st_obj, use_llm=auto_llm, now_utc=now_utc)
                playbook_refreshed = bool(pb_res.get("ok"))
            except Exception as pb_exc:
                log.warning("auto refresh_channel_growth_playbook skipped: %s", pb_exc)
    return {
        "ok": True,
        "channel_id": str(feed.get("channel_id") or cid),
        "channel_title": str(feed.get("channel_title") or ""),
        "feed_source": feed_source,
        "api_mode": api_mode["mode"],
        "api_enriched_count": len(api_enrichment),
        "playbook_refreshed": playbook_refreshed,
        **snap,
    }


async def youtube_stats_loop() -> None:
    """Часовой фоновый сборщик метрик YouTube (Data API v3 + Analytics v2 / RSS fallback; 6ч / 24ч / 48ч / 7д)."""
    await asyncio.sleep(15)
    while True:
        sleep_s = YOUTUBE_STATS_POLL_SECONDS
        try:
            if not os.environ.get("PYTEST_CURRENT_TEST"):
                res = await poll_youtube_channel_stats_once(st)
                if res.get("ok"):
                    log.info(
                        "youtube_stats(%s): channel=%s videos=%d enriched=%d checkpoints_new=%d pubs_synced=%d",
                        res.get("feed_source") or "rss",
                        res.get("channel_id"),
                        res.get("videos_upserted", 0),
                        res.get("api_enriched_count", 0),
                        len(res.get("checkpoints_saved") or []),
                        res.get("linked_publications_updated", 0),
                    )
        except Exception as exc:
            log.warning("youtube_stats_loop tick error: %s", exc)
            sleep_s = min(sleep_s, 600)
        await asyncio.sleep(sleep_s)


@dp.message(Command("vstats"))
async def cmd_vstats(message: Message, command: CommandObject) -> None:
    """$0-коллектор и отчёт публичных метрик YouTube-канала через стандартный RSS фид (6ч / 24ч / 48ч / 7д)."""
    uid = message.from_user.id
    if not (_is_admin(uid) or (_video_ctx is not None and _video_ctx.is_video_user(message.from_user))):
        return
    raw_arg = (command.args or "").strip()
    explicit_cid = youtube_rss.extract_youtube_channel_id(raw_arg)
    if explicit_cid and _is_admin(uid):
        await st.set_setting("youtube_channel_id", explicit_cid)

    saved_cid = await st.get_setting("youtube_channel_id", "")
    cid = youtube_rss.resolve_configured_youtube_channel_id(explicit_cid, saved_cid)
    poll_note = ""
    if cid:
        try:
            res = await poll_youtube_channel_stats_once(st, channel_id=cid)
            if res.get("ok"):
                ch_lbl = html.escape(str(res.get("channel_title") or cid))
                new_cps = len(res.get("checkpoints_saved") or [])
                poll_note = f"📡 Канал: <b>{ch_lbl}</b> (<code>{html.escape(cid)}</code>) · обновлено: {res.get('videos_upserted', 0)}, новых точек: {new_cps}\n"
        except Exception as exc:
            poll_note = f"⚠️ Опрос RSS пропущен ({html.escape(str(exc)[:140])}) — показан локальный кэш.\n"

    rows = await st.list_youtube_video_metrics(limit=12)
    if not rows:
        hint = (
            "Укажи ID YouTube-канала (начинается с <code>UC...</code>):\n"
            "<code>/vstats UCxxxxxxxxxxxxxxxxxxxxxx</code>\n"
            "или задай <code>YOUTUBE_CHANNEL_ID</code> в <code>.env</code> — бот будет опрашивать RSS раз в час за $0.00."
            if not cid
            else f"{poll_note}В RSS фиде <code>{html.escape(cid)}</code> пока нет опубликованных видео."
        )
        await message.answer(f"📈 <b>YouTube RSS метрики ($0.00):</b>\n{hint}", parse_mode="HTML")
        return

    lines = [f"📈 <b>YouTube RSS динамика просмотров и лайков ($0.00):</b>\n{poll_note}".rstrip()]
    for r in rows[:10]:
        vid = html.escape(str(r.get("video_id") or ""))
        title = html.escape(str(r.get("title") or vid)[:56])
        job_tag = f" · <b>#{r['job_id']}</b>" if r.get("job_id") else ""
        cp_parts = []
        for cp_k, lbl_k in (("6h", "6ч"), ("24h", "24ч"), ("48h", "48ч"), ("7d", "7д")):
            v_cp = r.get(f"views_{cp_k}")
            l_cp = r.get(f"likes_{cp_k}")
            if v_cp is not None:
                cp_parts.append(f"{lbl_k}:{int(v_cp)}👁/{int(l_cp or 0)}👍")
        cp_line = f"\n   ⏱ {' → '.join(cp_parts)}" if cp_parts else ""
        lines.append(
            f"• <a href=\"https://www.youtube.com/shorts/{vid}\">{title}</a>{job_tag} — "
            f"<b>{int(r.get('views') or 0)}</b>👁 · <b>{int(r.get('likes') or 0)}</b>👍{cp_line}"
        )
    await message.answer("\n".join(lines), parse_mode="HTML", disable_web_page_preview=True)


def _kb_vloop(enabled: bool) -> InlineKeyboardMarkup:
    tog_lbl = "⏸ Выкл подмес в сценарист" if enabled else "▶️ Вкл подмес в сценарист"
    return InlineKeyboardMarkup(
        inline_keyboard=[
            [InlineKeyboardButton(text="🔄 Пересобрать Playbook (LLM)", callback_data="vloop:evolve")],
            [
                InlineKeyboardButton(text="📡 Опросить YouTube", callback_data="vloop:poll"),
                InlineKeyboardButton(text=tog_lbl, callback_data="vloop:toggle"),
            ],
            [InlineKeyboardButton(text="🔑 Как подключить YouTube API", callback_data="vloop:api_help")],
        ]
    )


async def _format_vloop_dashboard(poll_note: str = "") -> tuple[str, InlineKeyboardMarkup]:
    saved_cid = await st.get_setting("youtube_channel_id", "")
    cid = youtube_rss.resolve_configured_youtube_channel_id("", saved_cid) or DEFAULT_KELBIC_YOUTUBE_CHANNEL_ID
    conn_info = youtube_analytics.describe_connection_mode()
    pubs = await st.list_enriched_publications_for_loop(limit=120)
    edit_jobs = await st.list_author_edited_jobs_for_loop(limit=40)
    cgl = _load_growth_loop_module()
    cohort = cgl.evaluate_channel_cohorts(pubs)
    edit_rep = cgl.extract_author_edit_diffs(edit_jobs, median_views=float(cohort.get("median_views") or 0.0))
    pb = _read_saved_playbook()
    enabled = bool((pb or {}).get("enabled", True))

    head = [
        "🔁 <b>Двухконтурный граф автоулучшения (YouTube + Твои правки)</b>",
        *( [poll_note.strip()] if poll_note.strip() else [] ),
        f"• Канал: <code>{html.escape(cid)}</code> · <i>{html.escape(conn_info['label'])}</i>",
        f"• <b>Контур 1 (YouTube):</b> Shorts ⇄ сборки: <b>{len(pubs)}</b> (отстоялось ≥16ч: <b>{cohort['settled_count']}</b>, в посеве: {cohort['pending_fresh_count']})",
        f"• <b>Контур 2 (Твои правки Черновик → Финал):</b> <b>{edit_rep['edited_jobs_count']}</b> рол. "
        f"(хуки: <b>{edit_rep['hook_edits_count']}</b>, финалы: <b>{edit_rep.get('ending_edits_count', 0)}</b>, кадры: <b>{edit_rep['frame_edits_count']}</b>, подтверждено хитами YouTube: <b>{edit_rep['validated_winner_edits']}</b>)",
    ]
    if cohort["settled_count"] > 0:
        apv_part = f" · APV: <b>{cohort['median_avg_view_pct']}%</b>" if cohort.get("median_avg_view_pct") is not None else ""
        head.append(
            f"• Медиана канала: <b>{int(round(cohort['median_views']))}</b>👁 · ER лайков: <b>{cohort['median_like_rate_pct']}%</b>{apv_part} · "
            f"комм: <b>{cohort.get('total_comments', 0)}</b> · репосты: <b>{cohort.get('total_shares', 0)}</b> · "
            f"пробой 1000+: <b>{cohort['shelf_break_rate_pct']}%</b> ({cohort.get('shelf_break_count', 0)}/{cohort['settled_count']})"
        )

    if not pb:
        head.append(
            "\nℹ️ <code>channel_playbook.json</code> ещё не собран — нажми «🔄 Пересобрать Playbook (LLM)» ниже."
        )
        return "\n".join(head), _kb_vloop(enabled)

    st_badge = "✅ АКТИВЕН" if enabled else "⏸ НА ПАУЗЕ"
    rec = pb.get("recommended_defaults") or {}
    dur_w = rec.get("duration_window_s") or [24, 34]
    head.extend(
        [
            f"• Playbook: <b>v{int(pb.get('version') or 1)}</b> ({html.escape(str(pb.get('evolved_by') or 'stats'))}) — {st_badge}",
            f"• Лучший коридор: <b>{rec.get('scenes', 6)} сцен · {dur_w[0]}–{dur_w[1]}с · {html.escape(', '.join(rec.get('top_styles') or ['cartoon_35mm']))} · {html.escape(str(rec.get('motion_mode') or 'i2v_rhythm'))}</b>",
        ]
    )
    wins = pb.get("winning_hook_rules") or []
    if wins:
        head.append("\n🏆 <b>Контур 1 — Хуки лидеров YouTube:</b>\n" + "\n".join(f"• {html.escape(str(w))}" for w in wins[:3]))
    antis = pb.get("anti_patterns") or []
    if antis:
        head.append("\n🚫 <b>Контур 1 — Анти-паттерны свайпов:</b>\n" + "\n".join(f"• {html.escape(str(a))}" for a in antis[:3]))
    ends = pb.get("ending_rules") or []
    if ends:
        head.append("\n🎯 <b>Контур 1 — Финалы (досмотр, комм., репосты):</b>\n" + "\n".join(f"• {html.escape(str(e))}" for e in ends[:2]))
    at_rules = pb.get("author_text_rules") or []
    if at_rules:
        head.append("\n✍️ <b>Контур 2 — Почерк автора (текст):</b>\n" + "\n".join(f"• {html.escape(str(r))}" for r in at_rules[:3]))
    av_rules = pb.get("author_visual_rules") or []
    if av_rules:
        head.append("\n🎨 <b>Контур 2 — Почерк автора (промпты кадров):</b>\n" + "\n".join(f"• {html.escape(str(r))}" for r in av_rules[:3]))
    elif pb.get("scene_director_rules"):
        dirs = pb.get("scene_director_rules") or []
        head.append("\n🎬 <b>Правила раскадровки:</b>\n" + "\n".join(f"• {html.escape(str(d))}" for d in dirs[:2]))
    return "\n".join(head)[:4050], _kb_vloop(enabled)


@dp.message(Command("vloop"))
async def cmd_vloop(message: Message, command: CommandObject) -> None:
    """Панель графа автотрекинга YouTube и самообновляющегося `channel_playbook.json`."""
    if not _is_admin(message.from_user.id):
        return
    arg = (command.args or "").strip().lower()
    note = ""
    if arg in ("evolve", "rebuild", "llm"):
        wait_m = await message.answer("🧠 Опрашиваю YouTube и пересобираю Playbook через LLM-критика по лидерам/аутсайдерам канала…")
        saved_cid = await st.get_setting("youtube_channel_id", "") or DEFAULT_KELBIC_YOUTUBE_CHANNEL_ID
        if not os.environ.get("PYTEST_CURRENT_TEST"):
            try:
                await poll_youtube_channel_stats_once(st, channel_id=saved_cid, auto_refresh_playbook=False)
            except Exception as exc:
                log.warning("vloop poll error: %s", exc)
        ev_res = await refresh_channel_growth_playbook(st, use_llm=True)
        try:
            await wait_m.delete()
        except Exception:
            pass
        note = (
            f"✅ Playbook обновлён до <b>v{ev_res['playbook']['version']}</b> ({html.escape(ev_res['playbook']['evolved_by'])})."
            if ev_res.get("ok")
            else f"⚠️ {html.escape(str(ev_res.get('reason') or 'не удалось обновить'))}"
        )
    elif arg in ("on", "off", "toggle"):
        pb = _read_saved_playbook()
        if pb is None:
            ev_res = await refresh_channel_growth_playbook(st, use_llm=False)
            pb = ev_res.get("playbook") if ev_res.get("ok") else None
        if pb is not None:
            new_en = True if arg == "on" else (False if arg == "off" else (not bool(pb.get("enabled", True))))
            pb["enabled"] = new_en
            _load_growth_loop_module().save_playbook_atomic(_playbook_file_path(), pb)
            note = "✅ Автоподмес Playbook включён." if new_en else "⏸ Автоподмес Playbook поставлен на паузу."
    txt, kb = await _format_vloop_dashboard(note)
    await message.answer(txt, parse_mode="HTML", reply_markup=kb)


@dp.callback_query(F.data.startswith("vloop:"))
async def cb_vloop(cq: CallbackQuery) -> None:
    if not _is_admin(cq.from_user.id):
        await cq.answer("Только для владельца", show_alert=True)
        return
    act = (cq.data or "").split(":", 1)[1]
    if act == "api_help":
        await cq.answer()
        help_html = (
            "🔑 <b>Как подключить официальный YouTube Analytics API v2 ($0.00):</b>\n\n"
            "Сейчас уже работает бесплатный RSS-трекер (просмотры + лайки 6ч/24ч/48ч/7д + авто-склейка со сборками).\n"
            "Чтобы добавить в граф <b>% не смахнувших хук (`engagedViews`)</b>, <b>средний % досмотра (`averageViewPercentage`)</b> и <b>подписки с каждого Short</b>:\n\n"
            "1️⃣ В <a href=\"https://console.cloud.google.com/apis/library\">Google Cloud Console</a> создай проект и включи <b>YouTube Data API v3</b> и <b>YouTube Analytics API</b>.\n"
            "2️⃣ В <i>Credentials → Create Credentials → OAuth client ID</i> выбери тип <b>Desktop app</b> (в <i>OAuth consent screen → Audience</i> добавь свой Google-аккаунт канала в Test users).\n"
            "3️⃣ Запусти одноразовый скрипт (запрашивает строго read-only права):\n"
            "<code>/root/twidgest-bot/venv/bin/python /root/essayist-bot/scripts/youtube_oauth_setup.py --client-id ID --client-secret SECRET</code>\n"
            "4️⃣ Вставь выданные 3 строки <code>YOUTUBE_OAUTH_*</code> в <code>/etc/essayist-video.env</code> и перезапусти <code>essayist-bot.service</code> — трекер подхватит удержание автоматически."
        )
        if cq.message:
            await cq.message.answer(help_html, parse_mode="HTML", disable_web_page_preview=True)
        return

    if act == "poll":
        await cq.answer("Опрашиваю YouTube…")
        cid = (await st.get_setting("youtube_channel_id", "")) or DEFAULT_KELBIC_YOUTUBE_CHANNEL_ID
        try:
            res = await poll_youtube_channel_stats_once(st, channel_id=cid)
            m_cnt = len(res.get("auto_matched_jobs") or [])
            note = f"📡 Обновлено роликов: <b>{res.get('videos_upserted', 0)}</b> · новых связок со сборками: <b>{m_cnt}</b>"
        except Exception as exc:
            note = f"⚠️ Ошибка опроса: {html.escape(str(exc)[:140])}"
        txt, kb = await _format_vloop_dashboard(note)
        if cq.message:
            await cq.message.edit_text(txt, parse_mode="HTML", reply_markup=kb)
        return

    if act == "toggle":
        pb = _read_saved_playbook()
        if pb is None:
            ev_res = await refresh_channel_growth_playbook(st, use_llm=False)
            pb = ev_res.get("playbook") if ev_res.get("ok") else None
        if pb is None:
            await cq.answer("Сначала собери Playbook (нужно >= 5 отстоявшихся Shorts)", show_alert=True)
            return
        pb["enabled"] = not bool(pb.get("enabled", True))
        _load_growth_loop_module().save_playbook_atomic(_playbook_file_path(), pb)
        await cq.answer("Включено" if pb["enabled"] else "На паузе")
        txt, kb = await _format_vloop_dashboard()
        if cq.message:
            await cq.message.edit_text(txt, parse_mode="HTML", reply_markup=kb)
        return

    if act == "evolve":
        await cq.answer("Пересобираю Playbook через LLM…")
        cid = (await st.get_setting("youtube_channel_id", "")) or DEFAULT_KELBIC_YOUTUBE_CHANNEL_ID
        if not os.environ.get("PYTEST_CURRENT_TEST"):
            try:
                await poll_youtube_channel_stats_once(st, channel_id=cid, auto_refresh_playbook=False)
            except Exception as exc:
                log.warning("cb_vloop poll warning: %s", exc)
        ev_res = await refresh_channel_growth_playbook(st, use_llm=True)
        note = (
            f"✅ Playbook пересобран: <b>v{ev_res['playbook']['version']}</b> ({html.escape(ev_res['playbook']['evolved_by'])})"
            if ev_res.get("ok")
            else f"⚠️ {html.escape(str(ev_res.get('reason') or 'ошибка'))}"
        )
        txt, kb = await _format_vloop_dashboard(note)
        if cq.message:
            await cq.message.edit_text(txt, parse_mode="HTML", reply_markup=kb)
        return


# ---------------------------------------------------------------------------
# P1-10: 12-часовой Видео-Питчер (`twidgest.db -> Auto-OSINT -> Step-1 HIL`)
# ---------------------------------------------------------------------------

DEFAULT_VIDEO_PITCH_HOURS = 12
DEFAULT_VIDEO_PITCH_SLOTS_MSK = ("09:00", "18:30")
DEFAULT_VIDEO_PITCH_CHANNEL_ID = 6
VIDEO_PITCH_TICK_SECONDS = 60
VIDEO_PITCH_FREQ_CHOICES = (8, 12, 24)
_MSK_TZ = timezone(timedelta(hours=3))
_CLAIM_STATUS_LINE_RE = re.compile(r"CLAIM_STATUS\s*:\s*(confirmed|author_only|disputed)", re.I)

PITCH_REJECT_REASONS: dict[str, tuple[str, str]] = {
    "no_hero": ("✖ Нет героя / скучно", "нет героя или поступка, скучно"),
    "dry_rel": ("✖ Сухой релиз", "сухой корпоративный/техно-релиз без истории"),
    "weak_fact": ("✖ Байт / мало фактов", "пустой кликбейт или мало фактов"),
    "dup": ("✖ Уже было", "дубль / уже выходило"),
    "offtopic": ("✖ Мимо темы", "не тема канала / офтоп"),
}


def _parse_pitch_slots_msk(raw: str | None) -> list[tuple[int, int]]:
    s = str(raw or "").strip().lower()
    if s in ("off", "interval", "none", "0"):
        return []
    tokens = re.findall(r"\b(\d{1,2}):(\d{2})\b", s or ",".join(DEFAULT_VIDEO_PITCH_SLOTS_MSK))
    out: list[tuple[int, int]] = []
    for h_s, m_s in tokens:
        hh, mm = int(h_s), int(m_s)
        if 0 <= hh <= 23 and 0 <= mm <= 59 and (hh, mm) not in out:
            out.append((hh, mm))
    out.sort()
    return out


def _format_pitch_slots_label(slots: list[tuple[int, int]]) -> str:
    return " и ".join(f"{hh:02d}:{mm:02d}" for hh, mm in slots) + " МСК" if slots else ""


def _due_video_pitch_slot_msk(
    now_utc: datetime,
    slots_raw: str | None,
    *,
    last_slot_key: str = "",
    last_at_raw: str = "",
    catchup_minutes: int = 150,
    min_gap_minutes: int = 180,
) -> str | None:
    """Возвращает `YYYY-MM-DD HH:MM` (МСК), если один из фиксированных слотов созрел и ещё не отработал."""
    slots = _parse_pitch_slots_msk(slots_raw)
    if not slots:
        return None
    ref_utc = now_utc.astimezone(timezone.utc) if now_utc.tzinfo else now_utc.replace(tzinfo=timezone.utc)
    if last_at_raw:
        try:
            prev_dt = datetime.fromisoformat(str(last_at_raw).replace("Z", "+00:00"))
            if prev_dt.tzinfo is None:
                prev_dt = prev_dt.replace(tzinfo=timezone.utc)
            if (ref_utc - prev_dt).total_seconds() < min_gap_minutes * 60:
                return None
        except ValueError:
            pass
    now_msk = ref_utc.astimezone(_MSK_TZ)
    day_s = now_msk.strftime("%Y-%m-%d")
    for hh, mm in slots:
        slot_dt = now_msk.replace(hour=hh, minute=mm, second=0, microsecond=0)
        delta_min = (now_msk - slot_dt).total_seconds() / 60.0
        if 0.0 <= delta_min <= float(catchup_minutes):
            slot_key = f"{day_s} {hh:02d}:{mm:02d}"
            if slot_key != str(last_slot_key or "").strip():
                return slot_key
    return None


def _load_video_pitch_module():
    import sys as _sys

    tw_root = str(video_flow.TWIDGEST_ROOT)
    if tw_root not in _sys.path:
        _sys.path.insert(0, tw_root)
    from core import video_pitch_digest as vpd  # type: ignore[import-not-found]

    return vpd


def _extract_osint_claim_status(brief: str) -> str:
    m = _CLAIM_STATUS_LINE_RE.search(brief or "")
    if m:
        return m.group(1).lower()
    return "confirmed" if (brief or "").strip() else ""


def _format_video_pitch_digest_card(
    batch: dict,
    *,
    note: str = "",
) -> tuple[str, InlineKeyboardMarkup]:
    items = list(batch.get("items") or [])
    sel_idx = int(batch.get("selected_idx") or 0)
    bid = int(batch["id"])
    ch_id = int(batch.get("channel_id") or DEFAULT_VIDEO_PITCH_CHANNEL_ID)
    pool_sz = int(batch.get("pool_size") or len(items))
    active_jid = batch.get("active_job_id")
    osint_st = str(batch.get("osint_status") or "").strip()
    ranked_by = str(batch.get("ranked_by") or "heuristic").strip().lower()
    rank_chip = {
        "llm_producer": " · 🤖 LLM",
        "llm_producer_gemini_fallback": " · 🤖 запасная модель: Gemini",
        "llm_producer_gateway_fallback": " · 🤖 запасная модель",
    }.get(ranked_by, " · ⚠️ эвристика")

    head_lines = [
        f"🎬 <b>12ч Видео-Дайджест БД #{bid}</b> (Канал #{ch_id} · тем: <b>{pool_sz}</b>{rank_chip})",
    ]
    if note:
        head_lines.append(note)
    head_lines.append("")

    for idx, it in enumerate(items):
        is_sel = idx == sel_idx
        mark = "👉" if is_sel else f"{idx + 1}."
        author = html.escape(str(it.get("author") or "source"))
        hl = html.escape(str(it.get("headline_ru") or it.get("text") or "")[:125])
        trig = html.escape(str(it.get("trigger_label") or ""))
        likes = int(it.get("likes") or 0)
        media_chip = " · 🎬MP4" if it.get("has_video") else (f" · 🖼×{it['photo_count']}" if int(it.get("photo_count") or 0) > 0 else "")
        pub_chip = " · 📢ТГ" if it.get("published_in_channel") else ""
        likes_chip = f" · ❤️{likes}" if likes > 0 else ""
        lb = float(it.get("learned_boost") or 0.0)
        learn_chip = f" · 🧠{'+' if lb > 0 else ''}{lb:.1f}" if abs(lb) >= 1.5 else ""
        url = str(it.get("url") or "").strip()
        link = f' <a href="{html.escape(url)}">↗</a>' if url.startswith("https://") else ""
        bold_open, bold_close = ("<b>", "</b>") if is_sel else ("", "")
        head_lines.append(
            f"{mark} {bold_open}{hl}{bold_close}{link}\n"
            f"   <code>@{author}</code>{pub_chip}{likes_chip}{media_chip} · <i>{trig}</i>{learn_chip}"
        )
        if is_sel and it.get("hook_idea_ru"):
            head_lines.append(f"   💡 <i>Хук: {html.escape(str(it['hook_idea_ru'])[:135])}</i>")
        check_notes = [str(x) for x in (it.get("check_notes") or []) if str(x).strip()]
        if check_notes:
            head_lines.append(f"   ⚠️ <i>Проверь по посту: {html.escape(', '.join(check_notes)[:120])}</i>")

    osint_labels = {
        "confirmed": "🔎 Авто-OSINT: ✅ <b>confirmed</b> (факты подтверждены веб-источниками)",
        "author_only": "🔎 Авто-OSINT: 🟡 <b>author_only</b> (утверждение одного источника, подаём с атрибуцией)",
        "disputed": "🔎 Авто-OSINT: ⚠️ <b>disputed</b> (в вебе есть опровержение/спор — учтено в сценарии)",
        "skipped": "🔎 Авто-OSINT: не требовался (в исходнике достаточно фактуры)",
        "empty": "🔎 Авто-OSINT: веб-поиск не нашёл внешних цитат (строго по фактам поста)",
    }
    if osint_st in osint_labels:
        head_lines.append("\n" + osint_labels[osint_st])

    if active_jid:
        auto_vm = int(batch.get("_auto_veto_min") or video_flow.DEFAULT_PITCH_AUTO_VETO_MINUTES)
        is_uploaded_b = bool(batch.get("_active_job_uploaded"))
        if is_uploaded_b:
            head_lines.append(
                f"✅ <b>Видео #{active_jid}</b> автоматически собрано и опубликовано в YouTube Shorts."
            )
        else:
            auto_tail = (
                f"\n⏱ <b>Zero-HIL ({auto_vm} мин):</b> если не нажать <b>«🛑 Отмена»</b>, "
                f"сцена соберётся автоматически (<b>✨ Живой ритм</b>) и зальётся в YouTube Shorts."
                if batch.get("_auto_youtube_enabled", True)
                else ""
            )
            head_lines.append(
                f"👇 Ниже карточка <b>Шага 1 (Видео #{active_jid} · 🎨 Мульт · 4–6 сцен)</b> — "
                f"отредактируй ответом, привяжи 📎 медиа или запускай в сборку.{auto_tail}"
            )
    else:
        rej_note = str(batch.get("_reject_reason_label") or "").strip()
        rej_tail = f" (<i>{html.escape(rej_note)}</i>)" if rej_note else ""
        head_lines.append(f"\n🛑 Текущий сюжет отменён{rej_tail}. Можешь выбрать другой номер из дайджеста ниже:")

    switch_btns: list[InlineKeyboardButton] = []
    for idx in range(len(items)):
        if idx == sel_idx and active_jid:
            continue
        switch_btns.append(
            InlineKeyboardButton(
                text=f"🔄 Собрать №{idx + 1}",
                callback_data=f"vpitch:pick:{bid}:{idx}",
            )
        )
    kb_rows: list[list[InlineKeyboardButton]] = []
    show_cancel_reject_btns = bool(active_jid) and not bool(batch.get("_active_job_uploaded"))
    if show_cancel_reject_btns and batch.get("_auto_youtube_enabled", True):
        kb_rows.append(
            [
                InlineKeyboardButton(
                    text="🛑 Отмена (остановить автосборку)",
                    callback_data=f"vpitch:cancel:{bid}",
                )
            ]
        )
    if switch_btns:
        for i in range(0, len(switch_btns), 3):
            kb_rows.append(switch_btns[i : i + 3])
    if show_cancel_reject_btns:
        rej_codes = list(PITCH_REJECT_REASONS.items())
        for i in range(0, len(rej_codes), 2):
            kb_rows.append(
                [
                    InlineKeyboardButton(
                        text=btn_lbl,
                        callback_data=f"vpitch:rej:{bid}:{r_code}",
                    )
                    for r_code, (btn_lbl, _desc) in rej_codes[i : i + 2]
                ]
            )
    kb_rows.append([InlineKeyboardButton(text="⚙️ Питчер 12ч", callback_data="vpitch:panel")])
    return "\n".join(head_lines), InlineKeyboardMarkup(inline_keyboard=kb_rows)


_PITCH_SKIP_REASONS = {
    "no_strong_topics": "сильной темы не нашлось",
    "empty_pool": "за сутки нет ни одного нового поста",
    "all_disputed": "все отобранные темы опровергла проверка в вебе",
    "llm_unavailable": "не ответила ни одна модель: ни Claude, ни Gemini, ни платный шлюз",
}


def _format_pitch_skip_note(res: dict, *, slot_key: str | None = None) -> str:
    """Сообщение владельцу, когда питчер не нашёл темы: причина, размер пула и ближайшие темы."""
    reason = str(res.get("reason") or "empty_pool")
    slot_m = re.search(r"(\d{1,2}:\d{2})\s*$", str(slot_key or ""))
    head = f"📭 <b>Питчер{f' {slot_m.group(1)} МСК' if slot_m else ''}: ролика не будет</b>"
    pool_sz = int(res.get("pool_size") or 0)
    lines = [
        head,
        f"Причина: {_PITCH_SKIP_REASONS.get(reason, html.escape(reason))}"
        + (f". Просмотрено тем: {pool_sz}." if pool_sz else "."),
    ]
    near = [n for n in (res.get("near_misses") or []) if isinstance(n, dict) and n.get("headline_ru")][:3]
    if near:
        lines.append("\nБлиже всего были:" if reason != "all_disputed" else "\nОпровергнуты:")
        for i, n in enumerate(near, 1):
            url = str(n.get("url") or "")
            link = f' <a href="{html.escape(url)}">↗</a>' if url.startswith("https://") else ""
            tail = f" — {html.escape(str(n['why'])[:80])}" if n.get("why") else ""
            author = f" <code>@{html.escape(str(n['author']))}</code>" if n.get("author") else ""
            lines.append(f"{i}. {html.escape(str(n['headline_ru'])[:125])}{link}{author}{tail}")
        if reason != "all_disputed":
            lines.append("\nЕсли какая-то из них всё-таки нужна, пришли мне ссылку на пост.")
    return "\n".join(lines)


async def _notify_pitch_skipped(bot: Bot, res: dict, *, slot_key: str | None = None) -> bool:
    """Питчер не молчит: о каждом пропущенном слоте владелец узнаёт одним сообщением."""
    if str(res.get("reason") or "") not in _PITCH_SKIP_REASONS:
        return False
    try:
        await bot.send_message(
            ADMIN, _format_pitch_skip_note(res, slot_key=slot_key), parse_mode="HTML", disable_web_page_preview=True
        )
        return True
    except Exception as exc:
        log.warning("video_pitch_loop: skip notice failed: %s", exc)
        return False


async def _pitch_launch_selected_item(
    bot: Bot,
    *,
    chat_id: int,
    batch_id: int,
    pick_idx: int,
    auto_skip_disputed: bool = False,
    unfurl_fn=None,
    enrich_fn=None,
    start_script: bool = True,
) -> dict:
    import hashlib as _hashlib

    vpd = _load_video_pitch_module()
    vctx = _ensure_video_router()
    batch = await st.get_video_pitch_batch(batch_id)
    if not batch or not batch.get("items"):
        return {"ok": False, "reason": "batch_not_found"}

    items = list(batch["items"])
    idx = max(0, min(len(items) - 1, int(pick_idx)))
    eff_unfurl = unfurl_fn if unfurl_fn is not None else _unfurl_video_text_only
    eff_enrich = enrich_fn if enrich_fn is not None else _enrich_short_video_source

    note = ""
    chosen = items[idx]
    unfurled_txt = ""
    if chosen.get("url") or chosen.get("external_urls"):
        try:
            raw_for_unf = " ".join(
                [
                    str(chosen.get("url") or ""),
                    *[
                        str(u.get("expanded_url") or u.get("url") or "")
                        for u in (chosen.get("external_urls") or [])
                        if isinstance(u, dict)
                    ],
                ]
            ).strip()
            if raw_for_unf:
                unfurled_txt = (await eff_unfurl(raw_for_unf)) or ""
        except Exception as exc:
            log.debug("vpitch unfurl skipped: %s", exc)

    need_osint, _o_reason = vpd.should_trigger_pitch_osint(chosen, unfurled_txt)
    osint_brief = ""
    osint_status = "skipped"
    claim_status = "confirmed"

    if need_osint:
        q_str = vpd.build_osint_query_for_candidate(chosen, unfurled_txt)
        try:
            osint_brief, s_cost, s_in, s_out = await eff_enrich(q_str)
        except Exception as exc:
            log.warning("vpitch auto-OSINT failed: %s", exc)
            osint_brief, s_cost, s_in, s_out = "", 0.0, 0, 0
        if float(s_cost or 0.0) > 0 or int(s_in or 0) > 0 or int(s_out or 0) > 0:
            await st.record_cost(
                int(batch.get("channel_id") or DEFAULT_VIDEO_PITCH_CHANNEL_ID),
                ADMIN,
                bool(osint_brief),
                1 if osint_brief else 0,
                int(s_in or 0),
                int(s_out or 0),
                cost_usd=float(s_cost or 0.0),
                kind="video_search",
                chars=len(osint_brief or ""),
            )
        if osint_brief.strip():
            claim_status = _extract_osint_claim_status(osint_brief) or "confirmed"
            osint_status = claim_status
        else:
            osint_status = "empty"

        # Если при автовыборе веб-поиск обнаружил опровержение (disputed):
        # - поднимаем следующую карточку (idx + 1);
        # - если все карточки в батче опровергнуты — не создаём черновик по фейку!
        if auto_skip_disputed and claim_status == "disputed":
            await st.record_video_pitch_decision(
                batch_id=batch_id,
                event_key=str(chosen.get("event_key") or ""),
                decision="switched",
                tweet_id=str(chosen.get("tweet_id") or ""),
                author=str(chosen.get("author") or ""),
                url=str(chosen.get("url") or ""),
                reason="auto_osint_disputed",
                headline=str(chosen.get("headline_ru") or chosen.get("text") or ""),
            )
            if idx + 1 >= len(items):
                return {"ok": False, "reason": "all_disputed", "batch_id": batch_id}
            disputed_author = html.escape(str(chosen.get("author") or "source"))
            res_second = await _pitch_launch_selected_item(
                bot,
                chat_id=chat_id,
                batch_id=batch_id,
                pick_idx=idx + 1,
                auto_skip_disputed=True,
                unfurl_fn=unfurl_fn,
                enrich_fn=enrich_fn,
                start_script=start_script,
            )
            if res_second.get("ok"):
                res_second["auto_skipped_disputed_first"] = True
                b2 = await st.get_video_pitch_batch(batch_id)
                if b2 and b2.get("digest_msg_id"):
                    txt2, kb2 = _format_video_pitch_digest_card(
                        b2,
                        note=f"⚠️ <i>Сюжет №{idx + 1} (@{disputed_author}) отложен после авто-OSINT (<code>disputed</code>) → выбран №{int(b2.get('selected_idx') or (idx + 1)) + 1}.</i>",
                    )
                    try:
                        await bot.edit_message_text(
                            txt2, chat_id=chat_id, message_id=int(b2["digest_msg_id"]), parse_mode="HTML", reply_markup=kb2, disable_web_page_preview=True
                        )
                    except Exception:
                        pass
            return res_second

    source_for_job = vpd.format_candidate_source_for_video_job(chosen, unfurled_extra=unfurled_txt)
    eff_ch = int(batch.get("channel_id") or DEFAULT_VIDEO_PITCH_CHANNEL_ID)
    jid = await st.create_video_job(
        user_id=ADMIN,
        channel_id=eff_ch,
        source_text=source_for_job,
        state="choose_format",
        theme="cartoon",
    )
    wd = vctx.make_work_dir(jid) if vctx is not None else (video_flow.VIDEO_JOBS_DIR / f"job_{jid:05d}")
    wd.mkdir(parents=True, exist_ok=True)
    if osint_brief.strip():
        src_hash = _hashlib.sha256(source_for_job.encode("utf-8")).hexdigest()[:16]
        (wd / "osint_brief.json").write_text(
            json.dumps({"source_hash": src_hash, "brief": osint_brief.strip(), "from_pitch": True}, ensure_ascii=False, indent=2),
            encoding="utf-8",
        )
    auto_yt_en = (await st.get_setting("video_pitch_auto_youtube", "1")).strip() != "0" and (claim_status != "disputed")
    raw_veto_m = await st.get_setting("video_pitch_veto_minutes", str(video_flow.DEFAULT_PITCH_AUTO_VETO_MINUTES))
    eff_veto_m = max(1, int(raw_veto_m) if str(raw_veto_m).isdigit() else video_flow.DEFAULT_PITCH_AUTO_VETO_MINUTES)

    overrides = {
        "target_scenes": "6",
        "prose_flexible_scenes": "1",
        "visual_style": "cartoon",
        "topic_claim_status": claim_status or "confirmed",
        "__pitch_batch_id": str(batch_id),
        "__pitch_idx": str(idx),
        "__pitch_event_key": str(chosen.get("event_key") or ""),
        "__pitch_tweet_id": str(chosen.get("tweet_id") or ""),
        "__pitch_author": str(chosen.get("author") or ""),
        "__pitch_url": str(chosen.get("url") or ""),
        "__pitch_headline": str(chosen.get("headline_ru") or chosen.get("text") or "")[:220],
    }
    if auto_yt_en:
        overrides["__pitch_auto_mode"] = "rhythm_yt"
        overrides["__pitch_auto_status"] = "waiting_script"
        overrides["__pitch_auto_veto_min"] = str(eff_veto_m)
        overrides["__pitch_auto_chat_id"] = str(chat_id)
    await st.update_video_job(
        jid,
        work_dir=str(wd),
        theme="cartoon",
        prompt_version="v5_prose_first",
        job_overrides_json=json.dumps(overrides, ensure_ascii=False),
    )
    await st.update_video_pitch_batch(
        batch_id,
        selected_idx=idx,
        active_job_id=jid,
        osint_status=osint_status,
    )
    await st.record_video_pitch_decision(
        batch_id=batch_id,
        event_key=str(chosen.get("event_key") or ""),
        decision="pitched",
        tweet_id=str(chosen.get("tweet_id") or ""),
        author=str(chosen.get("author") or ""),
        url=str(chosen.get("url") or ""),
        headline=str(chosen.get("headline_ru") or chosen.get("text") or ""),
        job_id=jid,
    )

    updated_batch = await st.get_video_pitch_batch(batch_id) or batch
    updated_batch["_auto_youtube_enabled"] = auto_yt_en
    updated_batch["_auto_veto_min"] = eff_veto_m
    card_txt, card_kb = _format_video_pitch_digest_card(updated_batch, note=note)
    existing_msg_id = updated_batch.get("digest_msg_id")
    if existing_msg_id:
        try:
            await bot.edit_message_text(
                card_txt,
                chat_id=chat_id,
                message_id=int(existing_msg_id),
                parse_mode="HTML",
                reply_markup=card_kb,
                disable_web_page_preview=True,
            )
        except Exception:
            sent_d = await bot.send_message(chat_id, card_txt, parse_mode="HTML", reply_markup=card_kb, disable_web_page_preview=True)
            await st.update_video_pitch_batch(batch_id, digest_msg_id=sent_d.message_id)
    else:
        sent_d = await bot.send_message(chat_id, card_txt, parse_mode="HTML", reply_markup=card_kb, disable_web_page_preview=True)
        await st.update_video_pitch_batch(batch_id, digest_msg_id=sent_d.message_id)

    started = False
    if start_script and vctx is not None:
        started = await vctx.start_script_step(bot, chat_id, jid)
    return {
        "ok": True,
        "batch_id": batch_id,
        "selected_idx": idx,
        "job_id": jid,
        "osint_status": osint_status,
        "script_started": started,
    }


def _fetch_pitcher_only_x_items_sync(handles: list[str], *, max_age_hours: float = 36.0) -> list[dict]:
    """Читает свежие посты отдельного списка X-авторов питчера ($0 XGuestClient -> FxTwitter, НЕ трогая twidgest.db Канала #6)."""
    if not handles:
        return []
    import sys as _sys

    tw_root = str(video_flow.TWIDGEST_ROOT)
    if tw_root not in _sys.path:
        _sys.path.insert(0, tw_root)
    from core import free_radar_ingest as fri  # type: ignore[import-not-found]

    clean_handles = fri.parse_x_accounts(handles)
    if not clean_handles:
        return []
    raw_items = fri.fetch_x_account_items(clean_handles, max_age_hours=max_age_hours)
    out: list[dict] = []
    for it in raw_items:
        tid = it.make_tweet_id()
        if not tid:
            continue
        out.append(
            {
                "tweet_id": tid,
                "author": it.author[:32],
                "text": it.text,
                "url": it.url,
                "likes": int(it.likes),
                "retweets": int(it.retweets),
                "media_url": it.primary_media_url(),
                "media_json": json.dumps(it.media_items, ensure_ascii=False) if it.media_items else None,
                "urls_json": json.dumps(it.external_urls, ensure_ascii=False) if it.external_urls else None,
                "quoted_json": it.quoted_json,
                "video_evidence_score": 8 if it.best_mp4_url else (4 if it.image_urls else 2),
                "tweet_created_at": it.published_at_utc.astimezone(timezone.utc).strftime("%Y-%m-%d %H:%M:%S"),
            }
        )
    return out


async def _sync_pitcher_only_authors_once(max_age_hours: float = 36.0) -> int:
    src_rows = await st.list_video_pitch_sources(enabled_only=True)
    handles = [str(r.get("handle") or "").strip() for r in src_rows if r.get("handle")]
    if not handles:
        return 0
    fetched = await asyncio.to_thread(_fetch_pitcher_only_x_items_sync, handles, max_age_hours=max_age_hours)
    return await st.ingest_video_pitch_posts(fetched)


async def run_video_pitch_once(
    bot: Bot,
    *,
    chat_id: int | None = None,
    channel_id: int | None = None,
    trigger_source: str = "auto_12h",
    lookback_hours: float = 24.0,
    run_free_radar: bool = True,
    use_llm: bool = True,
    llm_json_fn=None,
    unfurl_fn=None,
    enrich_fn=None,
    start_script: bool = True,
) -> dict:
    """P1-10: собирает 12ч дайджест СТРОГО по активным источникам Канала #6 в `twidgest.db` (с приоритетом опубликованным в ТГ), запускает авто-OSINT и выдаёт карточку Шага 1."""
    target_chat = int(chat_id or ADMIN)
    raw_ch = await st.get_setting("video_pitch_channel_id", str(DEFAULT_VIDEO_PITCH_CHANNEL_ID))
    eff_ch = int(channel_id) if channel_id is not None else (int(raw_ch) if str(raw_ch).isdigit() else DEFAULT_VIDEO_PITCH_CHANNEL_ID)

    if run_free_radar and not os.environ.get("PYTEST_CURRENT_TEST"):
        try:
            await asyncio.to_thread(_run_free_radar_sync, max(18, int(lookback_hours)))
        except Exception as exc_r:
            log.warning("vpitch channel free radar refresh failed: %s", exc_r)

    vpd = _load_video_pitch_module()
    pb = load_active_channel_playbook()
    digest = await asyncio.to_thread(
        vpd.build_video_pitch_digest,
        TWIDGEST_DB,
        essayist_db=ESSBOT_DB,
        playbook=pb,
        channel_id=eff_ch,
        lookback_hours=lookback_hours,
        top_k=5,
        use_llm=use_llm,
        llm_json_fn=llm_json_fn,
        include_pitcher_only_sources=False,
    )
    if not digest.get("ok") or not digest.get("items"):
        return {
            "ok": False,
            "reason": digest.get("reason") or "empty_pool",
            "channel_id": eff_ch,
            "pool_size": int(digest.get("pool_size") or 0),
            "near_misses": list(digest.get("near_misses") or []),
        }

    batch_id = await st.create_video_pitch_batch(
        channel_id=eff_ch,
        items=digest["items"],
        pool_size=int(digest.get("pool_size") or len(digest["items"])),
        ranked_by=str(digest.get("ranked_by") or "heuristic"),
        selected_idx=0,
        trigger_source=trigger_source,
    )
    res = await _pitch_launch_selected_item(
        bot,
        chat_id=target_chat,
        batch_id=batch_id,
        pick_idx=0,
        auto_skip_disputed=True,
        unfurl_fn=unfurl_fn,
        enrich_fn=enrich_fn,
        start_script=start_script,
    )
    if res.get("ok") or res.get("reason") == "all_disputed":
        # Исключаем ВСЕ показанные/проверенные карточки дайджеста (1..K), только когда запуск слота штатно завершился
        for shown_it in digest["items"]:
            await st.record_video_pitch_decision(
                batch_id=batch_id,
                event_key=str(shown_it.get("event_key") or ""),
                decision="pitched",
                tweet_id=str(shown_it.get("tweet_id") or ""),
                author=str(shown_it.get("author") or ""),
                url=str(shown_it.get("url") or ""),
                headline=str(shown_it.get("headline_ru") or shown_it.get("text") or ""),
            )
        await st.set_setting("video_pitch_last_at", datetime.now(timezone.utc).isoformat())
    out = {**res, "pool_size": digest.get("pool_size", 0), "ranked_by": digest.get("ranked_by")}
    if res.get("reason") == "all_disputed":
        out["near_misses"] = [
            {k: str(it.get(k) or "") for k in ("headline_ru", "author", "url")} for it in digest["items"][:3]
        ]
    return out


async def _format_vpitch_panel(note: str = "") -> tuple[str, InlineKeyboardMarkup]:
    en_raw = await st.get_setting("video_pitch_enabled", "1")
    enabled = str(en_raw).strip() != "0"
    auto_yt_en = (await st.get_setting("video_pitch_auto_youtube", "1")).strip() != "0"
    raw_vm_p = await st.get_setting("video_pitch_veto_minutes", str(video_flow.DEFAULT_PITCH_AUTO_VETO_MINUTES))
    veto_m_p = max(1, int(raw_vm_p) if str(raw_vm_p).isdigit() else video_flow.DEFAULT_PITCH_AUTO_VETO_MINUTES)
    hrs_raw = await st.get_setting("video_pitch_hours", str(DEFAULT_VIDEO_PITCH_HOURS))
    hrs = int(hrs_raw) if str(hrs_raw).isdigit() else DEFAULT_VIDEO_PITCH_HOURS
    slots_raw = await st.get_setting("video_pitch_slots_msk", ",".join(DEFAULT_VIDEO_PITCH_SLOTS_MSK))
    slots = _parse_pitch_slots_msk(slots_raw)
    ch_raw = await st.get_setting("video_pitch_channel_id", str(DEFAULT_VIDEO_PITCH_CHANNEL_ID))
    ch_id = int(ch_raw) if str(ch_raw).isdigit() else DEFAULT_VIDEO_PITCH_CHANNEL_ID
    last_at = await st.get_setting("video_pitch_last_at", "")
    stats = await st.get_video_pitch_stats()
    dec = stats["decisions"]

    ch_sources_cnt = 0
    try:
        if Path(TWIDGEST_DB).is_file():
            with sqlite3.connect(f"file:{TWIDGEST_DB}?mode=ro", uri=True, timeout=3.0) as _twc:
                _row_sc = _twc.execute(
                    "SELECT COUNT(*) FROM channel_sources WHERE channel_id=? AND is_active=1",
                    (ch_id,),
                ).fetchone()
                ch_sources_cnt = int(_row_sc[0] or 0) if _row_sc else 0
    except Exception:
        ch_sources_cnt = 0

    sched_lbl = f"слоты: <b>{html.escape(_format_pitch_slots_label(slots))}</b>" if slots else f"интервал: <b>каждые {hrs}ч</b>"
    src_cnt_lbl = f" (<b>{ch_sources_cnt}</b> шт.)" if ch_sources_cnt else ""
    lines = [
        "🎬 <b>Видео-Питчер (Дайджест БД → Авто-OSINT → Шаг 1)</b>",
        f"• Статус: {'✅ <b>АКТИВЕН</b>' if enabled else '⏸ <b>НА ПАУЗЕ</b>'} · {sched_lbl} · Канал <b>#{ch_id}</b>",
        f"• Zero-HIL автосборка: {'✅ <b>ВКЛ</b>' if auto_yt_en else '⏸ <b>ВЫКЛ</b>'} "
        f"(окно вето <b>{veto_m_p} мин</b> → ✨ Живой ритм → YouTube Shorts)",
        f"• Последний питч: <code>{html.escape(last_at[:19].replace('T', ' ') + ' UTC') if last_at else 'ещё не запускался'}</code>",
        f"• Собрано дайджестов: <b>{stats['batches_count']}</b> · Golden Set решений: "
        f"✅ в работу <b>{dec['accepted']}</b> · 🔄 смена сюжета <b>{dec['switched']}</b> · ✖ отклонено <b>{dec['rejected']}</b>",
        f"• Источники: <b>только активные источники Канала #{ch_id}</b>{src_cnt_lbl}, приоритет уже опубликованным в ТГ (<code>📢ТГ</code>).\n"
        f"  <i>Внешний пул питчера отключён — добавляй/убирай авторов через <code>/addsource {ch_id}</code> в Twidgest-боте.</i>",
    ]
    try:
        vpd = _load_video_pitch_module()
        prof = await asyncio.to_thread(vpd.learn_selector_profile, ESSBOT_DB)
    except Exception:
        prof = {}
    if isinstance(prof, dict) and prof.get("has_signal"):
        sc = prof.get("signal_counts") or {}
        lines.append(
            f"\n🧠 <b>Контур 3 — Самообучение ядра отбора (АКТИВЕН):</b>\n"
            f"• Сигналов в памяти: YouTube <b>{sc.get('youtube_pubs', 0)}</b> · "
            f"взято в сборку <b>{sc.get('accepted_or_done', 0)}</b> · "
            f"отклонено/провалы <b>{sc.get('rejected_or_flops', 0)}</b> · "
            f"правок сценария <b>{sc.get('edited_scripts', 0)}</b>"
        )
        t_boosts = prof.get("trigger_boosts") or {}
        t_labels = prof.get("trigger_labels") or {}
        if t_boosts:
            t_chips = [
                f"{html.escape(str(t_labels.get(tc, tc)))} <b>{'+' if v > 0 else ''}{v:.1f}</b>"
                for tc, v in list(t_boosts.items())[:5]
                if abs(float(v)) >= 0.8
            ]
            if t_chips:
                lines.append("• Веса триггеров: " + " · ".join(t_chips))
        a_boosts = prof.get("author_boosts") or {}
        if a_boosts:
            top_pos = [(a, v) for a, v in a_boosts.items() if float(v) >= 1.5][:3]
            top_neg = sorted([(a, v) for a, v in a_boosts.items() if float(v) <= -1.5], key=lambda kv: kv[1])[:3]
            a_chips = [
                f"<code>@{html.escape(a)}</code> <b>{'+' if v > 0 else ''}{v:.1f}</b>"
                for a, v in [*top_pos, *top_neg]
            ]
            if a_chips:
                lines.append("• Веса источников: " + " · ".join(a_chips))
    if note:
        lines.append(f"\n{note}")

    freq_row = [
        InlineKeyboardButton(
            text=("• " if bool(slots) else "") + "09:00 + 18:30 МСК",
            callback_data="vpitch:slots:default",
        ),
        *[
            InlineKeyboardButton(
                text=("• " if (not slots and h == hrs) else "") + f"{h}ч",
                callback_data=f"vpitch:freq:{h}",
            )
            for h in (12, 24)
        ],
    ]
    kb = InlineKeyboardMarkup(
        inline_keyboard=[
            [InlineKeyboardButton(text="🎬 Собрать дайджест и сценарий сейчас", callback_data="vpitch:now")],
            freq_row,
            [
                InlineKeyboardButton(
                    text=f"🤖 Автосборка {veto_m_p}м → YT: {'ВКЛ ✅' if auto_yt_en else 'ВЫКЛ ⏸'}",
                    callback_data="vpitch:autotoggle",
                )
            ],
            [
                InlineKeyboardButton(
                    text="⏸ Поставить на паузу" if enabled else "▶️ Включить авто-питчер",
                    callback_data="vpitch:toggle",
                )
            ],
        ]
    )
    return "\n".join(lines), kb


@dp.message(Command("vpitch"))
async def cmd_vpitch(message: Message, command: CommandObject) -> None:
    if not _is_admin(message.from_user.id):
        return
    raw_arg = (command.args or "").strip()
    arg = raw_arg.lower()
    if arg.startswith(("add ", "+")):
        raw_h = raw_arg.split(None, 1)[1] if " " in raw_arg else raw_arg[1:]
        extracted = store.extract_x_author_handles_from_text(raw_h)
        h_clean = extracted[0][0] if extracted else raw_h.strip().lstrip("@")
        src_u = extracted[0][1] if extracted else ""
        added = await st.upsert_video_pitch_source(h_clean, added_by="manual_cmd", source_url=src_u, enabled=True)
        note_s = f"✅ Автор <code>@{html.escape(h_clean)}</code> добавлен в пул питчера (лента Канала #6 не затронута)." if added else f"ℹ️ <code>@{html.escape(h_clean)}</code> уже активен или имя некорректно."
        txt, kb = await _format_vpitch_panel(note_s)
        await message.answer(txt, parse_mode="HTML", reply_markup=kb)
        return
    if arg.startswith(("del ", "rm ", "-")):
        raw_h = raw_arg.split(None, 1)[1] if " " in raw_arg else raw_arg[1:]
        extracted_del = store.extract_x_author_handles_from_text(raw_h)
        h_clean = extracted_del[0][0] if extracted_del else raw_h.strip().lstrip("@")
        removed = await st.upsert_video_pitch_source(h_clean, added_by="manual_cmd", enabled=False)
        note_s = f"🗑 Автор <code>@{html.escape(h_clean)}</code> отключён в пуле питчера." if removed else f"⚠️ Не нашёл <code>@{html.escape(h_clean)}</code>."
        txt, kb = await _format_vpitch_panel(note_s)
        await message.answer(txt, parse_mode="HTML", reply_markup=kb)
        return
    if arg in ("now", "run", "go"):
        wait_msg = await message.answer("📡 Собираю 12ч дайджест по БД, проверяю OSINT и готовлю сценарий Шага 1…")
        res = await run_video_pitch_once(message.bot, chat_id=message.chat.id, trigger_source="manual")
        try:
            await wait_msg.delete()
        except Exception:
            pass
        if not res.get("ok"):
            await message.answer(_format_pitch_skip_note(res), parse_mode="HTML", disable_web_page_preview=True)
        return
    if arg.isdigit() and int(arg) > 0:
        await st.set_setting("video_pitch_channel_id", str(int(arg)))
        txt, kb = await _format_vpitch_panel(f"✅ Канал источника видео-питчера переключён на <b>#{int(arg)}</b>.")
        await message.answer(txt, parse_mode="HTML", reply_markup=kb)
        return
    txt, kb = await _format_vpitch_panel()
    await message.answer(txt, parse_mode="HTML", reply_markup=kb)


@dp.callback_query(F.data.startswith("vpitch:"))
async def cb_vpitch(cq: CallbackQuery) -> None:
    if not _is_admin(cq.from_user.id):
        await cq.answer("Только для админа", show_alert=True)
        return
    parts = (cq.data or "").split(":")
    act = parts[1] if len(parts) >= 2 else ""
    chat_id = cq.message.chat.id if cq.message else cq.from_user.id

    if act == "panel":
        await cq.answer()
        txt, kb = await _format_vpitch_panel()
        await cq.bot.send_message(chat_id, txt, parse_mode="HTML", reply_markup=kb)
        return

    if act == "toggle":
        cur = (await st.get_setting("video_pitch_enabled", "1")).strip() != "0"
        await st.set_setting("video_pitch_enabled", "0" if cur else "1")
        if cur and hasattr(st, "disarm_armed_pitch_auto_jobs"):
            await st.disarm_armed_pitch_auto_jobs(new_status="disarmed")
        await cq.answer("Поставлено на паузу (взведённые автозаливы сняты)" if cur else "Авто-питчер включён")
        txt, kb = await _format_vpitch_panel()
        if cq.message:
            await cq.message.edit_text(txt, parse_mode="HTML", reply_markup=kb)
        return

    if act == "autotoggle":
        cur_auto = (await st.get_setting("video_pitch_auto_youtube", "1")).strip() != "0"
        raw_vm_a = await st.get_setting("video_pitch_veto_minutes", str(video_flow.DEFAULT_PITCH_AUTO_VETO_MINUTES))
        veto_m_a = max(1, int(raw_vm_a) if str(raw_vm_a).isdigit() else video_flow.DEFAULT_PITCH_AUTO_VETO_MINUTES)
        await st.set_setting("video_pitch_auto_youtube", "0" if cur_auto else "1")
        if cur_auto and hasattr(st, "disarm_armed_pitch_auto_jobs"):
            await st.disarm_armed_pitch_auto_jobs(new_status="disarmed")
        await cq.answer(
            f"Автосборка после {veto_m_a} мин выключена (активные таймеры сняты)"
            if cur_auto
            else f"Zero-HIL автосборка ({veto_m_a} мин → YouTube) включена"
        )
        txt, kb = await _format_vpitch_panel()
        if cq.message:
            await cq.message.edit_text(txt, parse_mode="HTML", reply_markup=kb)
        return

    if act == "slots":
        await st.set_setting("video_pitch_slots_msk", ",".join(DEFAULT_VIDEO_PITCH_SLOTS_MSK))
        await cq.answer("Слоты: 09:00 и 18:30 МСК")
        txt, kb = await _format_vpitch_panel()
        if cq.message:
            await cq.message.edit_text(txt, parse_mode="HTML", reply_markup=kb)
        return

    if act == "freq" and len(parts) >= 3 and parts[2].isdigit():
        h = int(parts[2])
        if h in VIDEO_PITCH_FREQ_CHOICES:
            await st.set_setting("video_pitch_hours", str(h))
            await st.set_setting("video_pitch_slots_msk", "interval")
            await cq.answer(f"Интервал: {h}ч")
            txt, kb = await _format_vpitch_panel()
            if cq.message:
                await cq.message.edit_text(txt, parse_mode="HTML", reply_markup=kb)
        return

    if act == "now":
        await cq.answer("Собираю дайджест и сценарий…")
        res = await run_video_pitch_once(cq.bot, chat_id=chat_id, trigger_source="manual")
        if not res.get("ok"):
            txt, kb = await _format_vpitch_panel(_format_pitch_skip_note(res))
            if cq.message:
                await cq.message.edit_text(txt, parse_mode="HTML", reply_markup=kb)
        return

    if act in ("cancel", "rej") and len(parts) >= 3 and parts[2].isdigit():
        bid = int(parts[2])
        is_plain_cancel = act == "cancel"
        reason_code = "" if is_plain_cancel else (parts[3].strip().lower() if len(parts) >= 4 else "")
        reason_pair = PITCH_REJECT_REASONS.get(reason_code)
        reason_text = "manual_cancel" if is_plain_cancel else (reason_pair[1] if reason_pair else ("manual_reject" if not reason_code else reason_code))
        reason_ui = "автосборка остановлена" if is_plain_cancel else (reason_pair[0].removeprefix("✖ ").strip() if reason_pair else "")
        batch = await st.get_video_pitch_batch(bid)
        if not batch:
            await cq.answer("Дайджест не найден", show_alert=True)
            return
        vctx = _ensure_video_router()
        active_jid = batch.get("active_job_id")
        sel_idx = int(batch.get("selected_idx") or 0)
        items = list(batch.get("items") or [])
        if active_jid:
            jid_int = int(active_jid)
            if jid_int in video_flow._YT_UPLOADING_JOBS:
                await cq.answer(
                    "⏳ Ролик прямо сейчас догружается в YouTube — проверь статус в YouTube Studio после завершения.",
                    show_alert=True,
                )
                return
            prev_job = await st.get_video_job(jid_int)
            if prev_job is not None:
                c_res = await st.cancel_video_job_atomic(prev_job.id)
                if not c_res.get("ok"):
                    rsn_b = str(c_res.get("reason") or "")
                    if rsn_b == "already_uploaded":
                        await cq.answer("⚠️ Ролик уже опубликован на YouTube — отмена недоступна.", show_alert=True)
                        await _sync_pitch_batch_digest_message(cq.bot, chat_id, bid)
                        return
                    if rsn_b == "uploading_yt":
                        await cq.answer(
                            "⏳ Ролик прямо сейчас догружается в YouTube — проверь статус в YouTube Studio.",
                            show_alert=True,
                        )
                        return
                old_u = str(c_res.get("unit_name") or "")
                new_st_c = str(c_res.get("new_state") or "cancelled")
                if old_u and vctx is not None:
                    res_stop = vctx.runner.stop(old_u)
                    if asyncio.iscoroutine(res_stop):
                        await res_stop
                if prev_job.card_msg_id and new_st_c == "cancelled":
                    rsn_tail = f" ({html.escape(reason_ui)})" if reason_ui else ""
                    reason_kb_opt = (
                        InlineKeyboardMarkup(
                            inline_keyboard=[
                                [
                                    InlineKeyboardButton(text="✖ Нет героя", callback_data=f"vpitch:jreason:{prev_job.id}:no_hero"),
                                    InlineKeyboardButton(text="✖ Сухой релиз", callback_data=f"vpitch:jreason:{prev_job.id}:dry_rel"),
                                ],
                                [
                                    InlineKeyboardButton(text="✖ Слабый факт", callback_data=f"vpitch:jreason:{prev_job.id}:weak_fact"),
                                    InlineKeyboardButton(text="✖ Уже было", callback_data=f"vpitch:jreason:{prev_job.id}:dup"),
                                    InlineKeyboardButton(text="✖ Мимо темы", callback_data=f"vpitch:jreason:{prev_job.id}:offtopic"),
                                ],
                            ]
                        )
                        if is_plain_cancel
                        else None
                    )
                    card_cancel_txt = (
                        f"🛑 Автосборка питча <b>#{prev_job.id}</b> отменена. <i>При желании отметь причину для питчера:</i>"
                        if is_plain_cancel
                        else f"✖ Питч <b>#{prev_job.id}</b> отклонён{rsn_tail} — причина запомнена для обучения питчера."
                    )
                    try:
                        await cq.bot.edit_message_text(
                            card_cancel_txt,
                            chat_id=chat_id,
                            message_id=int(prev_job.card_msg_id),
                            parse_mode="HTML",
                            reply_markup=reason_kb_opt,
                        )
                    except Exception:
                        pass
        if 0 <= sel_idx < len(items):
            it = items[sel_idx]
            await st.record_video_pitch_decision(
                batch_id=bid,
                event_key=str(it.get("event_key") or ""),
                decision="rejected",
                tweet_id=str(it.get("tweet_id") or ""),
                author=str(it.get("author") or ""),
                url=str(it.get("url") or ""),
                reason=reason_text,
                headline=str(it.get("headline_ru") or it.get("text") or ""),
                job_id=int(active_jid) if active_jid else None,
            )
        await st.update_video_pitch_batch(bid, active_job_id=None)
        await cq.answer("🛑 Автосборка отменена" if is_plain_cancel else (f"Отклонено: {reason_ui}" if reason_ui else "Сюжет отклонён"))
        b_after = await st.get_video_pitch_batch(bid)
        if b_after and cq.message:
            if reason_ui:
                b_after["_reject_reason_label"] = reason_ui
            txt, kb = _format_video_pitch_digest_card(b_after)
            await cq.message.edit_text(txt, parse_mode="HTML", reply_markup=kb, disable_web_page_preview=True)
        return

    if act == "jreason" and len(parts) >= 4 and parts[2].isdigit():
        jid_r = int(parts[2])
        r_code = parts[3].strip().lower()
        r_pair = PITCH_REJECT_REASONS.get(r_code)
        if not r_pair:
            await cq.answer("Неизвестная причина")
            return
        updated_ok = await st.update_video_pitch_decision_reason(job_id=jid_r, reason=r_pair[1])
        lbl_clean = r_pair[0].removeprefix("✖ ").strip()
        if not updated_ok:
            await cq.answer("Решение по этой задаче уже удалено или не найдено", show_alert=True)
            return
        await cq.answer(f"Запомнил: {lbl_clean}")
        if cq.message:
            try:
                await cq.message.edit_text(
                    f"✖ Задача <b>#{jid_r}</b> отменена (причина для питчера: <i>{html.escape(lbl_clean)}</i>).",
                    parse_mode="HTML",
                )
            except Exception:
                pass
        return

    if act == "pick" and len(parts) >= 4 and parts[2].isdigit() and parts[3].isdigit():
        bid = int(parts[2])
        new_idx = int(parts[3])
        batch = await st.get_video_pitch_batch(bid)
        if not batch:
            await cq.answer("Дайджест не найден", show_alert=True)
            return
        vctx = _ensure_video_router()
        prev_jid = batch.get("active_job_id")
        prev_idx = int(batch.get("selected_idx") or 0)
        items = list(batch.get("items") or [])
        prev_already_uploaded = False
        if prev_jid:
            prev_jid_int = int(prev_jid)
            if prev_jid_int in video_flow._YT_UPLOADING_JOBS:
                await cq.answer("⏳ Предыдущий сюжет прямо сейчас догружается в YouTube — подожди пару секунд.", show_alert=True)
                return
            prev_job = await st.get_video_job(prev_jid_int)
            if prev_job is not None:
                c_sw = await st.cancel_video_job_atomic(prev_job.id)
                if not c_sw.get("ok") and str(c_sw.get("reason") or "") == "already_uploaded":
                    prev_already_uploaded = True
                old_u = str(c_sw.get("unit_name") or "") if c_sw.get("ok") else ""
                if old_u and vctx is not None:
                    res_st_sw = vctx.runner.stop(old_u)
                    if asyncio.iscoroutine(res_st_sw):
                        await res_st_sw
                if prev_job.card_msg_id and c_sw.get("ok") and c_sw.get("new_state") == "cancelled":
                    try:
                        await cq.bot.edit_message_text(
                            f"🔄 Задача <b>#{prev_job.id}</b> заменена на сюжет №{new_idx + 1} из дайджеста #{bid}.",
                            chat_id=chat_id,
                            message_id=int(prev_job.card_msg_id),
                            parse_mode="HTML",
                        )
                    except Exception:
                        pass
        if 0 <= prev_idx < len(items) and prev_idx != new_idx and not prev_already_uploaded:
            pit = items[prev_idx]
            await st.record_video_pitch_decision(
                batch_id=bid,
                event_key=str(pit.get("event_key") or ""),
                decision="switched",
                tweet_id=str(pit.get("tweet_id") or ""),
                author=str(pit.get("author") or ""),
                url=str(pit.get("url") or ""),
                headline=str(pit.get("headline_ru") or pit.get("text") or ""),
                job_id=int(prev_jid) if prev_jid else None,
            )
        await cq.answer(f"Собираю сценарий по сюжету №{new_idx + 1}…")
        await _pitch_launch_selected_item(
            cq.bot,
            chat_id=chat_id,
            batch_id=bid,
            pick_idx=new_idx,
            auto_skip_disputed=False,
        )
        return


async def video_pitch_loop(bot: Bot) -> None:
    """Фоновый 12ч продюсер-таймер: дважды в сутки присылает дайджест БД + готовый сценарий Шага 1."""
    await asyncio.sleep(45)
    while True:
        try:
            if not os.environ.get("PYTEST_CURRENT_TEST"):
                vctx_auto = _ensure_video_router()
                if vctx_auto is not None:
                    auto_yt_global = (await st.get_setting("video_pitch_auto_youtube", "1")).strip() != "0"
                    if auto_yt_global:
                        try:
                            auto_trig = await vctx_auto.trigger_due_pitch_auto_jobs(bot)
                            if auto_trig:
                                log.info("video_pitch_loop: triggered Zero-HIL auto jobs: %s", auto_trig)
                        except Exception as auto_exc:
                            log.warning("video_pitch_loop auto-veto check error: %s", auto_exc)
                enabled = (await st.get_setting("video_pitch_enabled", "1")).strip() != "0"
                if enabled:
                    now_utc = datetime.now(timezone.utc)
                    slots_raw = await st.get_setting("video_pitch_slots_msk", ",".join(DEFAULT_VIDEO_PITCH_SLOTS_MSK))
                    last_raw = await st.get_setting("video_pitch_last_at", "")
                    last_slot = await st.get_setting("video_pitch_last_slot_msk", "")
                    slots = _parse_pitch_slots_msk(slots_raw)
                    due_slot_key: str | None = None
                    if slots:
                        due_slot_key = _due_video_pitch_slot_msk(
                            now_utc,
                            slots_raw,
                            last_slot_key=last_slot,
                            last_at_raw=last_raw,
                        )
                        should_fire = due_slot_key is not None
                    else:
                        # Резервный интервальный режим: дневное окно 08:30–22:30 МСК (05:30–19:30 UTC)
                        utc_hour_frac = now_utc.hour + now_utc.minute / 60.0
                        in_daytime_msk = 5.5 <= utc_hour_frac <= 19.5
                        hrs_raw = await st.get_setting("video_pitch_hours", str(DEFAULT_VIDEO_PITCH_HOURS))
                        freq_h = int(hrs_raw) if str(hrs_raw).isdigit() else DEFAULT_VIDEO_PITCH_HOURS
                        should_fire = in_daytime_msk and _is_due(last_raw or None, freq_h, now_utc)
                    if should_fire:
                        # Не перебиваем активную редактуру или идущий рендер
                        busy = await st.list_busy_video_jobs()
                        active_edit = await st.get_latest_active_video_job(ADMIN, max_age_minutes=30)
                        if not busy and active_edit is None:
                            res = await run_video_pitch_once(
                                bot,
                                chat_id=ADMIN,
                                trigger_source=f"auto_slot_{due_slot_key}" if due_slot_key else "auto_12h",
                            )
                            if res.get("ok"):
                                await st.set_setting("video_pitch_llm_fail_count", "0")
                                if due_slot_key:
                                    await st.set_setting("video_pitch_last_slot_msk", due_slot_key)
                                log.info(
                                    "video_pitch_loop: pitched batch #%s -> job #%s (slot=%s, pool=%s, osint=%s)",
                                    res.get("batch_id"),
                                    res.get("job_id"),
                                    due_slot_key or "interval",
                                    res.get("pool_size"),
                                    res.get("osint_status"),
                                )
                            else:
                                fail_reason = str(res.get("reason") or "empty_pool")
                                if fail_reason == "llm_unavailable":
                                    fc_raw = await st.get_setting("video_pitch_llm_fail_count", "0")
                                    fc = (int(fc_raw) if str(fc_raw).isdigit() else 0) + 1
                                    if fc < 2:
                                        await st.set_setting("video_pitch_llm_fail_count", str(fc))
                                        log.warning("video_pitch_loop: transient llm_unavailable (attempt %d/2), will retry next tick", fc)
                                    else:
                                        await st.set_setting("video_pitch_llm_fail_count", "0")
                                        await st.set_setting("video_pitch_last_at", datetime.now(timezone.utc).isoformat())
                                        if due_slot_key:
                                            await st.set_setting("video_pitch_last_slot_msk", due_slot_key)
                                        log.warning("video_pitch_loop: skipped slot=%s after 2 llm_unavailable attempts", due_slot_key or "interval")
                                        await _notify_pitch_skipped(bot, res, slot_key=due_slot_key)
                                else:
                                    await st.set_setting("video_pitch_llm_fail_count", "0")
                                    await st.set_setting("video_pitch_last_at", datetime.now(timezone.utc).isoformat())
                                    if due_slot_key and fail_reason in ("no_strong_topics", "empty_pool", "all_disputed"):
                                        await st.set_setting("video_pitch_last_slot_msk", due_slot_key)
                                    log.info(
                                        "video_pitch_loop: skipped slot=%s (reason=%s)",
                                        due_slot_key or "interval",
                                        fail_reason,
                                    )
                                    await _notify_pitch_skipped(bot, res, slot_key=due_slot_key)
        except Exception as exc:
            log.warning("video_pitch_loop tick error: %s", exc)
        await asyncio.sleep(VIDEO_PITCH_TICK_SECONDS)


def _find_outliers_sync(twidgest_db: str, min_mult: float = 10.0, limit: int = 8) -> list[dict]:
    import sys as _sys

    tw_root = str(video_flow.TWIDGEST_ROOT)
    if tw_root not in _sys.path:
        _sys.path.insert(0, tw_root)
    from core import canvas_story_engine as cse  # type: ignore[import-not-found]

    return cse.find_twidgest_account_outliers(
        twidgest_db,
        min_multiplier=min_mult,
        min_author_posts=4,
        max_author_median=1500.0,
        min_likes=40,
        days=45,
        limit=limit,
    )


@dp.message(Command("outliers"))
async def cmd_outliers(message: Message, command: CommandObject) -> None:
    """Радар нишевых выбросов `>= 10× медианы` конкретного аккаунта из `twidgest.db` (с отсевом мега-аккаунтов)."""
    uid = message.from_user.id
    if not (_is_admin(uid) or (_video_ctx is not None and _video_ctx.is_video_user(message.from_user))):
        return
    raw_arg = (command.args or "").strip()
    min_mult = 10.0
    if raw_arg:
        try:
            cand_m = float(raw_arg.rstrip("xXхХ"))
            if 2.0 <= cand_m <= 100.0:
                min_mult = cand_m
        except ValueError:
            pass
    hits = await asyncio.to_thread(_find_outliers_sync, TWIDGEST_DB, min_mult, 8)
    if not hits:
        await message.answer(
            f"🔎 Нишевых постов с выбросом <b>≥{min_mult:g}×</b> от медианы автора (при медиане ≤1500) за 45 дней не найдено.\n"
            "Попробуй мягче порог: <code>/outliers 5</code>.",
            parse_mode="HTML",
        )
        return
    rows = [
        f"🔥 <b>Нишевые выбросы ≥{min_mult:g}× к медиане аккаунта</b> "
        "<i>(мега-аккаунты с медианой &gt;1500 отсеяны)</i>:\n"
    ]
    for i, h in enumerate(hits, 1):
        u = html.escape(str(h.get("username") or ""))
        mult = float(h.get("multiplier") or 0.0)
        med = int(round(float(h.get("author_median") or 0.0)))
        lk = int(h.get("likes") or 0)
        txt = html.escape(str(h.get("text") or "")[:150])
        url = str(h.get("url") or "").strip()
        link_part = f' · <a href="{html.escape(url)}">пост</a>' if url.startswith("http") else ""
        rows.append(
            f"{i}. <b>{mult:.1f}×</b> @{u} (❤️ {lk} vs медиана {med}){link_part}\n"
            f"   <i>{txt}</i>"
        )
    rows.append("\n<i>Скопируй ссылку или текст любого выброса сюда в ЛС → «🎬 Видеоролик».</i>")
    await message.answer("\n".join(rows), parse_mode="HTML", disable_web_page_preview=True)


def _run_free_radar_sync(twidgest_db: str, channel_id: int = 11) -> dict:
    import sys as _sys

    tw_root = str(video_flow.TWIDGEST_ROOT)
    if tw_root not in _sys.path:
        _sys.path.insert(0, tw_root)
    from core import free_radar_ingest as fri  # type: ignore[import-not-found]

    return fri.ingest_free_radar_to_sqlite(twidgest_db, channel_id=channel_id)


@dp.message(Command("radar"))
async def cmd_radar(message: Message, command: CommandObject) -> None:
    """$0-радар техно-новостей и ИИ-аномалий (RSS + Hacker News AI/LLM + публичные TG-каналы + fxtwitter MP4)."""
    uid = message.from_user.id
    if not (_is_admin(uid) or (_video_ctx is not None and _video_ctx.is_video_user(message.from_user))):
        return
    raw_arg = (command.args or "").strip()
    ch_id = int(raw_arg) if raw_arg.isdigit() else int(os.environ.get("FREE_RADAR_CHANNEL_ID", "11") or 11)
    status_msg = await message.answer("📡 Обновляю $0-радар тем (RSS + Hacker News AI/LLM + TG + fxtwitter)…")
    try:
        res = await asyncio.to_thread(_run_free_radar_sync, TWIDGEST_DB, ch_id)
    except Exception as exc:
        await status_msg.edit_text(f"⚠️ Сбой $0-радара: {str(exc)[:200]}")
        return
    items = list(res.get("items") or [])
    items.sort(key=lambda x: (1 if getattr(x, "best_mp4_url", "") else 0, int(getattr(x, "likes", 0))), reverse=True)
    if not items:
        await status_msg.edit_text("📡 Свежих AI/техно-аномалий за последние 48ч не найдено.")
        return
    lines = [
        f"📡 <b>$0-Радар техно-новостей и аномалий</b> "
        f"(свежих: {res['fresh_count']}, новых в БД #{ch_id}: {res['enqueued']}, X-обогащено: {res['x_enriched']}, MP4: {res['mp4_found']}):\n"
    ]
    for i, it in enumerate(items[:8], 1):
        mp4_badge = " · 🎬MP4" if getattr(it, "best_mp4_url", "") else ""
        pts = f" · ❤️{it.likes}" if getattr(it, "likes", 0) > 0 else ""
        stream_lbl = html.escape(str(getattr(it, "source_stream", "")))
        title_s = html.escape(str(getattr(it, "title", "") or getattr(it, "text", ""))[:140])
        u_s = str(getattr(it, "url", "") or "").strip()
        link_s = f' <a href="{html.escape(u_s)}">источник</a>' if u_s.startswith("https://") else ""
        lines.append(f"{i}. [<code>{stream_lbl}</code>{pts}{mp4_badge}] {title_s}{link_s}")
    lines.append("\n<i>Отправь любую ссылку или текст сюда в ЛС → «🎬 Видеоролик».</i>")
    await status_msg.edit_text("\n".join(lines), parse_mode="HTML", disable_web_page_preview=True)


def _kb_leaderboard() -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(
        inline_keyboard=[[InlineKeyboardButton(text="🔄 Обновить доску", callback_data="lb:refresh")]]
    )


@dp.message(Command("leaderboard", "lb"))
async def cmd_leaderboard(message: Message, command: CommandObject) -> None:
    """Живая доска лидеров 3-стороннего YouTube Shorts AI Challenge."""
    uid = message.from_user.id
    if not (_is_admin(uid) or (_video_ctx is not None and _video_ctx.is_video_user(message.from_user))):
        return
    args = (command.args or "").strip()
    # Быстрая привязка моего канала: `/leaderboard set antigravity @handle [UC...]`
    if args.lower().startswith("set ") and _is_admin(uid):
        parts = args.split()
        if len(parts) < 3:
            await message.answer("Формат: <code>/leaderboard set antigravity @handle [UC...]</code>", parse_mode="HTML")
            return
        pid = parts[1].strip().lower()
        raw_ref = parts[2].strip()
        extra_cid = parts[3].strip() if len(parts) >= 4 else ""
        try:
            cfg = yt_leaderboard.load_leaderboard_config()
            found = False
            for p in cfg.get("participants") or []:
                if str(p.get("id") or "").lower() == pid:
                    if raw_ref.startswith("UC"):
                        p["channel_id"] = raw_ref
                    else:
                        p["handle"] = raw_ref.lstrip("@")
                        if extra_cid.startswith("UC"):
                            p["channel_id"] = extra_cid
                    p["status"] = "active"
                    found = True
                    break
            if not found:
                await message.answer(f"Участник <code>{html.escape(pid)}</code> не найден в конфиге.", parse_mode="HTML")
                return
            yt_leaderboard.save_leaderboard_config(cfg)
            await message.answer(f"✅ Привязал участника <code>{html.escape(pid)}</code> -> <code>{html.escape(raw_ref)}</code>. Загружаю свежий срез…", parse_mode="HTML")
        except Exception as exc:
            await message.answer(f"⚠️ Не удалось обновить конфиг: <code>{html.escape(str(exc)[:200])}</code>", parse_mode="HTML")
            return

    wait_msg = await message.answer("🏆 Собираю свежий срез YouTube Data API по всем каналам…")
    try:
        snap = await asyncio.to_thread(yt_leaderboard.fetch_leaderboard_snapshot)
        txt = yt_leaderboard.format_leaderboard_html(snap)
        await wait_msg.edit_text(txt, parse_mode="HTML", disable_web_page_preview=True, reply_markup=_kb_leaderboard())
    except Exception as exc:
        await wait_msg.edit_text(f"⚠️ Ошибка загрузки лидерборда: <code>{html.escape(str(exc)[:260])}</code>", parse_mode="HTML")


@dp.callback_query(F.data == "lb:refresh")
async def cb_leaderboard_refresh(cq: CallbackQuery) -> None:
    uid = cq.from_user.id
    if not (_is_admin(uid) or (_video_ctx is not None and _video_ctx.is_video_user(cq.from_user))):
        await cq.answer("Нет доступа", show_alert=True)
        return
    await cq.answer("Обновляю статистику YouTube…")
    try:
        snap = await asyncio.to_thread(yt_leaderboard.fetch_leaderboard_snapshot)
        txt = yt_leaderboard.format_leaderboard_html(snap)
        await cq.message.edit_text(txt, parse_mode="HTML", disable_web_page_preview=True, reply_markup=_kb_leaderboard())
    except Exception as exc:
        await cq.answer(f"Ошибка: {str(exc)[:120]}", show_alert=True)


@dp.message(Command("help"))
async def cmd_help(message: Message, command: CommandObject) -> None:
    uid = message.from_user.id
    base = (
        "Essayist — авторские разборы для каналов поверх TwidgestBot.\n\n"
        "• /start — регистрация у бота\n"
        "• /essay <id> — выбрать тему канала и собрать разбор\n"
        "   /essay <id> all — показать все темы (включая опубликованные)\n"
        "   /essay <id> <своя тема или ссылка> — разбор по своему тексту\n"
        "• /timer — автоподбор: вкл/выкл и частота по каналам\n\n"
        "В карточке разбора: ✅ Опубликовать · ✍️ Сменить угол · ❌ Отклонить.\n\n"
        f"💳 Доступ: триал 7 дней / 20 разборов на первом /start, дальше "
        f"{PRICE_STARS_ESSAY}⭐ за {PAID_DAYS} дней ({PAID_QUOTA} разборов). "
        "Любая генерация, включая «Сменить угол», = 1 разбор; неудачные не считаются. "
        "Остаток — в /start.")
    if _is_admin(uid):
        base += (
            "\n\nАдмин:\n"
            f"• /grant <user_id> [дни|forever] [заметка] — выдать доступ (по умолчанию {TRIAL_DAYS} дн.)\n"
            "• /revoke <user_id> — снять доступ\n"
            "• /grants — список допусков со сроками\n"
            "• /vgrant <@username|user_id> [заметка] — открыть доступ к генерации видео\n"
            "• /vrevoke <@username|user_id> — отозвать доступ к видео\n"
            "• /vusers — список тестировщиков видео\n"
            "• /vpub [job_id platform url views=N likes=N hold3s=P avg=P] — атрибуция публикаций и 10×-выбросы\n"
            "• /vstats [UC...] — $0-трекер YouTube RSS (просмотры и лайки на 6ч / 24ч / 48ч / 7д)\n"
            "• /outliers [10] — радар тем с ≥10× к медиане нишевых аккаунтов (из Twidgest)\n"
            "• /radar [channel_id] — $0-инжест свежих AI-новостей и аномалий (RSS + HN + TG + fxtwitter)\n"
            "• /vpitch [now] — 12ч видео-дайджест БД + авто-OSINT + готовый сценарий Шага 1\n"
            "• /costs [дни] — расходы (эссе + видео TTS)\n"
            "• /v <текст> — сразу в ветку 🎬 Видеоролик (⚡ ~20с / 📖 ~33с)\n"
            "• /e <текст> — сразу в ветку 📝 Разбор-эссе\n"
            "• Любое пересланное сообщение/фото в ЛС — развилка 🎬 | 📝 ($0.00)")
    elif _video_ctx is not None and _video_ctx.is_video_user(message.from_user):
        if getattr(message.from_user, "username", None):
            await st.bind_video_tester_uid(message.from_user.username, uid)
        base += (
            "\n\n🎬 Генерация видео:\n"
            "• Пришли текст, ссылку, пересланный пост или фото в ЛС → нажми «🎬 Видеоролик»\n"
            "• /v <тема или текст> — сразу перейти к написанию сценария (форматы ⚡ ~20с / 4 сцены и 📖 ~33с / 6 сцен)\n"
            "• После сценария доступны 5 шаблонов (🎬 Кино, 🎨 Мульт, 🎞 Мульт 35мм, 🕵️ True Crime, 🌋 Апокалипсис) и правки текстом")
    await message.answer(base)


@dp.message(Command("essay"))
async def cmd_essay(message: Message, command: CommandObject) -> None:
    uid = message.from_user.id
    if not await auth.is_entitled(st, uid, ADMIN):
        await message.answer(NO_PRO, reply_markup=_buy_kb())
        return
    arg = (command.args or "").strip()
    if not arg:
        chans = await auth.visible_channels(st, TWIDGEST_DB, uid, ADMIN)
        if not chans:
            await message.answer("У тебя нет подключённых каналов.")
            return
        lines = "\n".join(f"  /essay {c.channel_id} — {c.title} ({c.niche})" for c in chans)
        await message.answer("Укажи канал:\n" + lines)
        return
    parts = arg.split(maxsplit=1)
    try:
        channel_id = int(parts[0])
    except ValueError:
        await message.answer("Формат: /essay <channel_id> [all | своя тема или ссылка]")
        return

    ch, allowed = await _resolve_channel(uid, channel_id)
    if not ch or not ch.target_chat_id:
        await message.answer("Канал не найден или без target_chat_id.")
        return
    if not allowed:
        await message.answer(NO_ACCESS_CHANNEL)
        return
    owner = ch.user_id

    rest = parts[1].strip() if len(parts) > 1 else ""
    show_all = rest.lower() == "all"
    custom = "" if (not rest or show_all) else rest.strip(' "«»')

    if custom:
        ok_q, deny = await _quota_take(uid)
        if not ok_q:
            await message.answer(deny, reply_markup=_buy_kb())
            return
        await message.answer(f"🔎 Генерирую разбор по своей теме (ниша: {ch.niche})… ~минуту.")
        custom_tid = f"custom:{int(time.time())}"
        res = await _generate_with_crosslink(
            channel_id=channel_id,
            target_chat_id=ch.target_chat_id,
            tweet_id=custom_tid,
            tweet_url=None,
            tweet_text=custom,
            author=None,
            niche=ch.niche,
            channel_title=ch.title,
        )
        await st.record_cost(channel_id, uid, res.ok, res.total_searches,
                             res.tokens_in, res.tokens_out, cost_usd=res.cost_usd)
        if not res.ok:
            await st.refund_essay(uid)
            await message.answer(f"⚠️ Не получилось: {res.error}")
            if res.infra_error:
                await _alert_admin_infra(message.bot, res.error)
            return
        did = await st.create_draft(
            channel_id=channel_id, owner_user_id=owner,
            tweet_id=custom_tid, tweet_text=custom,
            author=None, niche=ch.niche, target_chat_id=ch.target_chat_id, title=ch.title,
            brief=res.brief, draft=res.draft, violations=res.violations,
            total_searches=res.total_searches,
            **_draft_crosslink_kwargs(res, custom, None),
        )
        for chunk in _chunks(res.draft):
            await message.answer(chunk)
        await message.answer(_card(ch.title, None, ch.niche, res), reply_markup=_kb_main(did))
        return

    cands = await candidates.top_candidates(TWIDGEST_DB, channel_id, limit=15)
    if not cands:
        await message.answer(f"Для канала {channel_id} нет кандидатов в digest_queue.")
        return
    if not show_all:
        published = await st.published_tweets(channel_id)
        cands = [c for c in cands if c.tweet_id not in published]
        if not cands:
            await message.answer(
                f"Свежих тем нет — все топовые уже опубликованы.\n"
                f"Показать полный список: /essay {channel_id} all")
            return
    cands = cands[:5]
    lines = ["Выбери тему разбора (топ по виральности):\n"]
    buttons = []
    for i, c in enumerate(cands, 1):
        text = (c.text or "").replace("\n", " ").strip()
        if len(text) > 350:
            text = text[:350] + "…"
        lines.append(f"{i}. @{c.author} · {c.likes}♥ · {c.retweets}🔁\n{text}\n")
        buttons.append(InlineKeyboardButton(text=str(i),
                                            callback_data=f"pick:{channel_id}:{c.tweet_id}"))
    await message.answer("\n".join(lines),
                         reply_markup=InlineKeyboardMarkup(inline_keyboard=[buttons]))


@dp.callback_query(F.data.startswith("pick:"))
async def cb_pick(cq: CallbackQuery) -> None:
    uid = cq.from_user.id
    _, sch, tweet_id = cq.data.split(":", 2)
    channel_id = int(sch)
    ch, allowed = await _resolve_channel(uid, channel_id)
    if not allowed:
        return await cq.answer(NO_ACCESS_CHANNEL, show_alert=True)
    cand = await candidates.get_by_tweet(TWIDGEST_DB, channel_id, tweet_id)
    if not cand:
        return await cq.answer("Кандидат не найден (очередь обновилась).", show_alert=True)
    if not cand.target_chat_id:
        return await cq.answer("У канала нет target_chat_id.", show_alert=True)
    owner = ch.user_id
    ok_q, deny = await _quota_take(cq.from_user.id)
    if not ok_q:
        await cq.answer("Лимит разборов исчерпан", show_alert=True)
        await cq.message.answer(deny, reply_markup=_buy_kb())
        return
    await cq.answer("Запускаю генерацию…")
    await cq.message.edit_text(f"🔎 Генерирую разбор по @{cand.author} (ниша: {cand.niche})… ~минуту.")
    res = await _generate_with_crosslink(
        channel_id=cand.channel_id,
        target_chat_id=cand.target_chat_id,
        tweet_id=cand.tweet_id,
        tweet_url=cand.url,
        tweet_text=cand.text,
        author=cand.author,
        niche=cand.niche,
        channel_title=cand.title,
    )
    await st.record_cost(cand.channel_id, cq.from_user.id, res.ok,
                         res.total_searches, res.tokens_in, res.tokens_out,
                         cost_usd=res.cost_usd)
    if not res.ok:
        await st.refund_essay(cq.from_user.id)
        await cq.message.answer(f"⚠️ Не получилось: {res.error}")
        if res.infra_error:
            await _alert_admin_infra(cq.bot, res.error)
        return
    did = await st.create_draft(
        channel_id=cand.channel_id, owner_user_id=owner, tweet_id=cand.tweet_id,
        tweet_text=cand.text, author=cand.author, niche=cand.niche,
        target_chat_id=cand.target_chat_id, title=cand.title, brief=res.brief,
        draft=res.draft, violations=res.violations, total_searches=res.total_searches,
        **_draft_crosslink_kwargs(res, cand.text, cand.author),
    )
    for ch_text in _chunks(res.draft):
        await cq.message.answer(ch_text)
    await cq.message.answer(_card(cand.title, cand.author, cand.niche, res),
                            reply_markup=_kb_main(did))


@dp.callback_query(F.data.startswith("pub:"))
async def cb_pub(cq: CallbackQuery) -> None:
    uid = cq.from_user.id
    did = int(cq.data.split(":")[1])
    d, allowed = await _owns_draft(uid, did)
    if not allowed:
        return await cq.answer(NO_ACCESS_DRAFT, show_alert=True)
    if not d.target_chat_id:
        return await cq.answer("Нет таргета для публикации.", show_alert=True)
    if not await st.claim_for_publish(did):
        return await cq.answer("Уже опубликовано или в процессе.", show_alert=True)
    try:
        try:
            info = await candidates.channel_attribution(TWIDGEST_DB, d.channel_id)
        except Exception:
            log.exception("attribution: канал %s не прочитан — публикую без подписи", d.channel_id)
            info = None

        tw_msg_id = d.twidgest_message_id
        tw_post_url = d.twidgest_post_url
        matched_cl_id = d.matched_cluster_id
        matched_xl_id = d.matched_crosslink_id
        tw_summary = d.twidgest_summary_1line
        topic_fp = d.topic_fingerprint
        if tw_msg_id is None:
            # На случай если новость Twidgest вышла, пока лонгрид ждал одобрения в предложке
            late_match = await crosslinks.find_matching_twidgest_story(
                TWIDGEST_DB,
                telegram_chat_id=d.target_chat_id,
                twidgest_channel_id=d.channel_id,
                tweet_id=d.tweet_id,
                tweet_text=d.tweet_text or "",
                author=d.author,
                allow_llm_fallback=False,
            )
            if late_match is not None:
                tw_msg_id = late_match.twidgest_message_id
                tw_post_url = late_match.twidgest_post_url or tw_post_url
                matched_cl_id = late_match.cluster_id or matched_cl_id
                matched_xl_id = late_match.crosslink_id or matched_xl_id
                tw_summary = late_match.summary_1line or tw_summary
                topic_fp = late_match.topic_fingerprint or topic_fp

        first_id = None
        first_msg = None
        for idx, (ch, mode) in enumerate(_publish_parts(d.draft, _footer_html(d, info))):
            send_kw: dict = {"parse_mode": mode, "disable_web_page_preview": True}
            if idx == 0 and tw_msg_id:
                try:
                    m = await cq.bot.send_message(
                        d.target_chat_id,
                        ch,
                        reply_parameters=ReplyParameters(
                            message_id=int(tw_msg_id),
                            allow_sending_without_reply=True,
                        ),
                        **send_kw,
                    )
                except (TelegramBadRequest, TypeError) as reply_exc:
                    err_low = str(reply_exc).lower()
                    if isinstance(reply_exc, TypeError) or any(
                        tok in err_low
                        for tok in (
                            "messagetoberepliednotfound",
                            "message to be replied not found",
                            "replied message not found",
                            "reply_message_id_invalid",
                            "message not found",
                        )
                    ):
                        log.warning(
                            "publish draft %s: reply target msg %s unavailable (%s), sending without reply",
                            did,
                            tw_msg_id,
                            reply_exc,
                        )
                        m = await cq.bot.send_message(d.target_chat_id, ch, **send_kw)
                    else:
                        raise
            else:
                m = await cq.bot.send_message(d.target_chat_id, ch, **send_kw)
            if first_id is None:
                first_id = m.message_id
                first_msg = m

        await st.finalize_publish(did, first_id)

        try:
            chat_uname = getattr(getattr(first_msg, "chat", None), "username", None)
            essayist_url = crosslinks.build_telegram_post_url(
                d.target_chat_id,
                first_id,
                chat_username=chat_uname,
                fallback_post_url=tw_post_url,
            )
            eff_hook = _essayist_mod.sanitize_bridge_hook(
                d.bridge_hook, draft=d.draft, brief=d.brief
            )
            await crosslinks.record_essayist_published(
                TWIDGEST_DB,
                draft_id=did,
                twidgest_channel_id=d.channel_id,
                telegram_chat_id=d.target_chat_id,
                essayist_message_id=first_id,
                essayist_post_url=essayist_url,
                bridge_hook=eff_hook,
                tweet_id=d.tweet_id,
                tweet_text=d.tweet_text or "",
                author=d.author,
                topic_fingerprint=topic_fp,
                matched_cluster_id=matched_cl_id,
                matched_crosslink_id=matched_xl_id,
                twidgest_message_id=tw_msg_id,
                twidgest_post_url=tw_post_url,
                twidgest_summary_1line=tw_summary,
            )
        except Exception:
            log.exception("crosslinks: не удалось записать связку для черновика %s", did)

        await cq.message.edit_reply_markup(reply_markup=None)
        await cq.message.answer(f"✅ Опубликовано в «{d.title}» (msg {first_id})")
        await cq.answer("Опубликовано")
    except Exception as exc:
        await st.revert_publish(did)
        log.exception("publish failed for draft %s", did)
        await cq.answer(f"Ошибка отправки: {exc}", show_alert=True)


@dp.callback_query(F.data.startswith("angle:"))
async def cb_angle(cq: CallbackQuery) -> None:
    uid = cq.from_user.id
    did = int(cq.data.split(":")[1])
    _, allowed = await _owns_draft(uid, did)
    if not allowed:
        return await cq.answer(NO_ACCESS_DRAFT, show_alert=True)
    if not await st.begin_revision(did):
        return await cq.answer("Сейчас нельзя (уже опубликовано/отклонено).", show_alert=True)
    d = await st.get(did)
    ok_q, deny = await _quota_take(cq.from_user.id)
    if not ok_q:
        await st.apply_revision(did, d.draft, d.violations)  # откат begin_revision
        await cq.answer("Лимит разборов исчерпан", show_alert=True)
        return await cq.message.answer(deny, reply_markup=_buy_kb())
    await cq.answer("Перегенерирую…")
    res = await _generate_with_crosslink(
        channel_id=d.channel_id,
        target_chat_id=d.target_chat_id,
        tweet_id=d.tweet_id,
        tweet_url=None,
        tweet_text=d.tweet_text or "",
        author=d.author,
        niche=d.niche,
        channel_title=d.title,
        preset_summary_1line=d.twidgest_summary_1line,
    )
    if d.twidgest_post_url and not res.matched_twidgest_post_url:
        res.matched_twidgest_post_url = d.twidgest_post_url
    if d.twidgest_message_id and not res.matched_twidgest_message_id:
        res.matched_twidgest_message_id = d.twidgest_message_id
    await st.record_cost(d.channel_id, cq.from_user.id, res.ok,
                         res.total_searches, res.tokens_in, res.tokens_out,
                         cost_usd=res.cost_usd)
    if not res.ok:
        await st.refund_essay(cq.from_user.id)
        await st.apply_revision(did, d.draft, d.violations)
        if res.infra_error:
            await _alert_admin_infra(cq.bot, res.error)
        return await cq.message.answer(f"⚠️ Перегенерация не вышла: {res.error}")
    await st.apply_revision(
        did,
        res.draft,
        res.violations,
        **_draft_crosslink_kwargs(res, d.tweet_text or "", d.author),
    )
    await cq.message.answer(f"🔁 Заход №{d.revision_count + 1}:")
    for ch in _chunks(res.draft):
        await cq.message.answer(ch)
    await cq.message.answer(_card(d.title, d.author, d.niche, res), reply_markup=_kb_main(did))


@dp.callback_query(F.data.startswith("rej:"))
async def cb_rej(cq: CallbackQuery) -> None:
    uid = cq.from_user.id
    did = int(cq.data.split(":")[1])
    _, allowed = await _owns_draft(uid, did)
    if not allowed:
        return await cq.answer(NO_ACCESS_DRAFT, show_alert=True)
    await cq.message.edit_reply_markup(reply_markup=_kb_reasons(did))
    await cq.answer("Почему отклоняешь?")


@dp.callback_query(F.data.startswith("back:"))
async def cb_back(cq: CallbackQuery) -> None:
    uid = cq.from_user.id
    did = int(cq.data.split(":")[1])
    _, allowed = await _owns_draft(uid, did)
    if not allowed:
        return await cq.answer(NO_ACCESS_DRAFT, show_alert=True)
    await cq.message.edit_reply_markup(reply_markup=_kb_main(did))
    await cq.answer()


@dp.callback_query(F.data.startswith("reason:"))
async def cb_reason(cq: CallbackQuery) -> None:
    uid = cq.from_user.id
    _, sid, code = cq.data.split(":", 2)
    did = int(sid)
    _, allowed = await _owns_draft(uid, did)
    if not allowed:
        return await cq.answer(NO_ACCESS_DRAFT, show_alert=True)
    reason = REASON_LABELS.get(code, "другое")
    if not await st.reject(did, reason):
        return await cq.answer("Сейчас нельзя.", show_alert=True)
    await cq.message.edit_reply_markup(reply_markup=None)
    await cq.message.answer(f"❌ Отклонено: {reason}")
    await cq.answer("Записал")


async def _timer_panel(uid: int) -> tuple[str, InlineKeyboardMarkup]:
    """Панель автоподбора: суперадмин видит все каналы, юзер — свои.

    Вкл/выкл и частота — per-channel (essay_config). По умолчанию канал выключен.
    """
    chans = await auth.visible_channels(st, TWIDGEST_DB, uid, ADMIN)
    rows, notes = [], []
    for c in chans:
        cfg = await st.get_essay_config(c.channel_id)
        on = bool(cfg and cfg["enabled"])
        freq = cfg["frequency_hours"] if cfg else DEFAULT_FREQ_HOURS
        mark = "✅" if on else "🚫"
        rows.append([InlineKeyboardButton(text=f"{mark} {c.title}",
                                          callback_data=f"estog:{c.channel_id}")])
        rows.append([InlineKeyboardButton(text=f"{'• ' if h == freq else ''}{h}ч",
                                          callback_data=f"esfreq:{c.channel_id}:{h}")
                     for h in INTERVAL_CHOICES])
        if on and cfg and cfg.get("last_error"):
            notes.append(f"⚠️ «{c.title}»: {cfg['last_error']}")
    if not rows:
        return ("У тебя нет подключённых каналов для Essayist Pro.",
                InlineKeyboardMarkup(inline_keyboard=[]))
    text = ("⏱ Автоподбор разборов\n\n"
            f"Проверка каждые {TICK_MINUTES} мин; частота ниже — как часто канал получает разбор.\n"
            "✅ вкл / 🚫 выкл — нажми на название канала.")
    if notes:
        text += "\n\n" + "\n".join(notes)
    return text, InlineKeyboardMarkup(inline_keyboard=rows)


async def _safe_edit(message: Message, text: str, kb: InlineKeyboardMarkup) -> None:
    try:
        await message.edit_text(text, reply_markup=kb)
    except Exception:
        pass


@dp.message(Command("timer"))
async def cmd_timer(message: Message, command: CommandObject) -> None:
    uid = message.from_user.id
    if not await auth.is_entitled(st, uid, ADMIN):
        await message.answer(NO_PRO, reply_markup=_buy_kb())
        return
    text, kb = await _timer_panel(uid)
    await message.answer(text, reply_markup=kb)


@dp.callback_query(F.data.startswith("estog:"))
async def cb_estog(cq: CallbackQuery) -> None:
    uid = cq.from_user.id
    cid = int(cq.data.split(":")[1])
    ch, allowed = await _resolve_channel(uid, cid)
    if not ch or not allowed:
        return await cq.answer(NO_ACCESS_CHANNEL, show_alert=True)
    cfg = await st.get_essay_config(cid)
    now_on = bool(cfg and cfg["enabled"])
    if not now_on:  # включаем — проверим, что бот реально может постить в этот канал
        try:
            me = await cq.bot.get_me()
            member = await cq.bot.get_chat_member(ch.target_chat_id, me.id)
        except Exception as exc:
            return await cq.answer(f"Не вижу канал ({exc}). Добавь бота админом.", show_alert=True)
        if not _bot_can_post(member):
            return await cq.answer(NEED_ADMIN_RIGHTS, show_alert=True)
    await st.set_essay_enabled(cid, ch.user_id, not now_on)
    if not now_on:
        await st.set_essay_error(cid, None)  # включили с правами — чистим старую ошибку
    text, kb = await _timer_panel(uid)
    await _safe_edit(cq.message, text, kb)
    await cq.answer("Включён" if not now_on else "Выключен")


@dp.callback_query(F.data.startswith("esfreq:"))
async def cb_esfreq(cq: CallbackQuery) -> None:
    uid = cq.from_user.id
    _, scid, sh = cq.data.split(":", 2)
    cid, hours = int(scid), int(sh)
    ch, allowed = await _resolve_channel(uid, cid)
    if not ch or not allowed:
        return await cq.answer(NO_ACCESS_CHANNEL, show_alert=True)
    await st.set_essay_frequency(cid, ch.user_id, hours)
    text, kb = await _timer_panel(uid)
    await _safe_edit(cq.message, text, kb)
    await cq.answer(f"Частота: {hours} ч")


async def _timer_send(bot: Bot, chat_id: int, cand, owner_user_id: int) -> bool:
    """Сгенерировать разбор и отправить карточку владельцу. True если карточка ушла."""
    ok_q, _deny = await _quota_take(owner_user_id)
    if not ok_q:
        log.info("timer: квота владельца %d исчерпана — пропускаю «%s»",
                 owner_user_id, cand.title)
        return False, None
    res = await _generate_with_crosslink(
        channel_id=cand.channel_id,
        target_chat_id=cand.target_chat_id,
        tweet_id=cand.tweet_id,
        tweet_url=cand.url,
        tweet_text=cand.text,
        author=cand.author,
        niche=cand.niche,
        channel_title=cand.title,
    )
    await st.record_cost(cand.channel_id, owner_user_id, res.ok,
                         res.total_searches, res.tokens_in, res.tokens_out,
                         cost_usd=res.cost_usd)
    if not res.ok:
        await st.refund_essay(owner_user_id)
        log.warning("timer: генерация не удалась «%s»: %s", cand.title, res.error)
        if res.infra_error:
            await _alert_admin_infra(bot, res.error)
        return False, res
    if any(v.get("type") == "low_substance" for v in res.violations or []):
        # Substance Gate: автоподбор пустой тизер владельцу не несёт — тема в skip,
        # квота назад, тик пробует следующую. Ручной /essay показывает это в карточке.
        await st.refund_essay(owner_user_id)
        await st.mark_skipped(cand.channel_id, cand.tweet_id, "rejected_low_substance")
        log.info("timer: «%s» @%s — rejected_low_substance, пробую следующую",
                 cand.title, cand.author)
        return False, res
    did = await st.create_draft(
        channel_id=cand.channel_id, owner_user_id=owner_user_id, tweet_id=cand.tweet_id,
        tweet_text=cand.text, author=cand.author, niche=cand.niche,
        target_chat_id=cand.target_chat_id, title=cand.title, brief=res.brief,
        draft=res.draft, violations=res.violations, total_searches=res.total_searches,
        **_draft_crosslink_kwargs(res, cand.text, cand.author),
    )
    await bot.send_message(chat_id, f"⏱ Автоподбор · «{cand.title}» · тема @{cand.author}")
    for ch in _chunks(res.draft):
        await bot.send_message(chat_id, ch)
    await bot.send_message(chat_id, _card(cand.title, cand.author, cand.niche, res),
                           reply_markup=_kb_main(did))
    return True, res


# Одновременных генераций в тике. Узкие места при росте: rate-limit ключа
# Anthropic (429 ловятся ретраями _Anthropic, но зачем их провоцировать) и
# флуд-лимиты Telegram при доставке владельцам. 3 — безопасно; при 50+ каналах
# тик ~50×75с/3 ≈ 21 мин, что нормально: timer_loop спит ПОСЛЕ тика, наложений нет.
TIMER_CONCURRENCY = 3


async def _tick_channel(bot: Bot, cfg: dict) -> None:
    """Полный тик ОДНОГО канала. Изолирован: любое падение — лог + last_error
    канала, остальные каналы тика не страдают."""
    cid = cfg["channel_id"]
    owner = cfg["user_id"]
    try:
        try:
            ch = await candidates.get_channel(TWIDGEST_DB, cid)
            if not ch or not ch.target_chat_id:
                await st.set_essay_error(cid, "канал пропал из twidgest или без target_chat_id")
                return
            cands = await candidates.top_candidates(TWIDGEST_DB, cid, limit=10,
                                                    max_age_hours=FRESH_HOURS,
                                                    strict_topic=True)
        except Exception:
            log.exception("timer: кандидаты не прочитались для %s", cid)
            return
        eligible = []
        for c in cands:
            if not c.target_chat_id:
                continue
            if await st.seen_tweet(c.channel_id, c.tweet_id):
                continue
            if await st.is_skipped(c.channel_id, c.tweet_id):
                continue
            eligible.append(c)
        if not eligible:
            return  # свежих новых тем нет — ждём следующего тика, ничего не тратим
        # предохранитель доставки (один раз на канал, до генерации)
        try:
            await bot.send_chat_action(owner, "typing")
        except Exception as exc:
            if not await st.is_started(owner):
                msg = "владелец не нажал Start у бота (нет диалога)"
            else:
                msg = f"не доставить владельцу: {exc}"
            log.warning("timer: владелец %s недоступен (канал %s): %s", owner, cid, msg)
            await st.set_essay_error(cid, msg)
            return
        # пробуем до MAX_PICK_ATTEMPTS кандидатов: непоисковые метим skip и идём дальше
        delivered = False
        stop_transient = False
        for c in eligible[:MAX_PICK_ATTEMPTS]:
            ok, res = await _timer_send(bot, owner, c, owner)
            if not ok and res is not None and res.ok:
                continue  # сгенерировано, но отбраковано гейтом — тема в skip, следующая
            if ok:
                await st.touch_essay_run(cid)
                await st.set_essay_error(cid, None)
                log.info("timer: канал %s, владелец %s, тема @%s", cid, owner, c.author)
                delivered = True
                break
            if _is_unsearchable(res):
                await st.mark_skipped(cid, c.tweet_id, "0 веб-поисков (непоисковая тема)")
                log.info("timer: канал %s — @%s непоисковая (0 поисков), пробую следующую", cid, c.author)
                continue
            # транзиентная ошибка генерации — тему НЕ метим, прекращаем тик, ретрай позже
            await st.touch_essay_run(cid)
            await st.set_essay_error(cid, f"генерация: {(res.error if res else 'сбой')[:80]}")
            log.warning("timer: канал %s — транзиентный сбой генерации, ретрай позже", cid)
            stop_transient = True
            break
        if not delivered and not stop_transient:
            await st.touch_essay_run(cid)
            await st.set_essay_error(cid, "подряд непоисковые темы — пропуск тика")
    except Exception:
        log.exception("timer: канал %s упал в тике", cid)
        try:
            await st.set_essay_error(cid, "внутренняя ошибка тика")
        except Exception:
            pass


async def run_timer_tick(bot: Bot) -> None:
    try:
        rows = await st.enabled_essay_channels()
    except Exception:
        log.exception("timer: чтение essay_config не удалось")
        return
    now = datetime.now(timezone.utc)
    due = [cfg for cfg in rows
           if _is_due(cfg.get("last_run_at"),
                      cfg.get("frequency_hours", DEFAULT_FREQ_HOURS), now)]
    if not due:
        return
    started = asyncio.get_event_loop().time()
    sem = asyncio.Semaphore(TIMER_CONCURRENCY)

    async def _guarded(cfg: dict) -> None:
        async with sem:
            await _tick_channel(bot, cfg)

    await asyncio.gather(*(_guarded(cfg) for cfg in due))
    log.info("timer: тик обработал %d каналов за %.0f с (конкурентность %d)",
             len(due), asyncio.get_event_loop().time() - started, TIMER_CONCURRENCY)


async def timer_loop(bot: Bot) -> None:
    while True:
        await asyncio.sleep(TICK_MINUTES * 60)
        try:
            await run_timer_tick(bot)
        except Exception:
            log.exception("timer tick failed")


def _unfurl_source_sync(raw_text: str, twidgest_db: str):
    """$0.00 распаковка ссылок (`x.com` / `t.me` / `https://`) для ветки `/e` и `📝 Разбор-эссе`."""
    import sys as _sys
    tw_root = str(video_flow.TWIDGEST_ROOT)
    if tw_root not in _sys.path:
        _sys.path.insert(0, tw_root)
    from core.source_unfurler import unfurl_source_urls  # type: ignore[import-not-found]
    return unfurl_source_urls(raw_text, twidgest_db=twidgest_db, download_media=False)


async def _run_custom_essay_for_channel(
    message: Message, uid: int, channel_id: int, custom: str
) -> None:
    """Общий запуск разбора по своей/пересланной теме для `/essay` и ветки `📝 Разбор-эссе`."""
    ch, allowed = await _resolve_channel(uid, channel_id)
    if not ch or not ch.target_chat_id:
        await message.answer("Канал не найден или без target_chat_id.")
        return
    if not allowed:
        await message.answer(NO_ACCESS_CHANNEL)
        return

    eff_text = custom
    eff_author: str | None = None
    eff_url: str | None = None
    unf_note = ""
    if re.search(r"https?://", custom or ""):
        try:
            unf = await asyncio.to_thread(_unfurl_source_sync, custom, TWIDGEST_DB)
            if unf.needs_source_text:
                await message.answer(
                    "🔒 Не удалось вытащить текст по ссылке (пост удалён, закрыт или недоступен). "
                    "Пришли текст поста командой <code>/e &lt;текст&gt;</code> или перешли сообщение сюда — "
                    "квота не списана.",
                    parse_mode="HTML",
                )
                return
            if unf.items:
                eff_text = unf.enriched_text
                eff_author = (unf.primary_author or "").lstrip("@") or None
                eff_url = unf.primary_url or None
                if unf.summary:
                    unf_note = f"\n🔗 Распаковано: {unf.summary}"
        except Exception as exc:
            log.warning("unfurl для разбора-эссе не удался (%s); продолжаю с исходным текстом", exc)

    ok_q, deny = await _quota_take(uid)
    if not ok_q:
        await message.answer(deny, reply_markup=_buy_kb())
        return
    await message.answer(
        f"🔎 Генерирую разбор по своей теме (канал «{ch.title}», ниша: {ch.niche})… ~минуту.{unf_note}"
    )
    custom_tid = f"custom:{int(time.time())}"
    res = await _generate_with_crosslink(
        channel_id=channel_id,
        target_chat_id=ch.target_chat_id,
        tweet_id=custom_tid,
        tweet_url=eff_url,
        tweet_text=eff_text,
        author=eff_author,
        niche=ch.niche,
        channel_title=ch.title,
    )
    await st.record_cost(
        channel_id, uid, res.ok, res.total_searches,
        res.tokens_in, res.tokens_out, cost_usd=res.cost_usd,
    )
    if not res.ok:
        await st.refund_essay(uid)
        await message.answer(f"⚠️ Не получилось: {res.error}")
        if res.infra_error:
            await _alert_admin_infra(message.bot, res.error)
        return
    did = await st.create_draft(
        channel_id=channel_id, owner_user_id=ch.user_id,
        tweet_id=custom_tid, tweet_text=eff_text,
        author=eff_author, niche=ch.niche, target_chat_id=ch.target_chat_id, title=ch.title,
        brief=res.brief, draft=res.draft, violations=res.violations,
        total_searches=res.total_searches,
        **_draft_crosslink_kwargs(res, eff_text, eff_author),
    )
    for chunk in _chunks(res.draft):
        await message.answer(chunk)
    await message.answer(_card(ch.title, eff_author, ch.niche, res), reply_markup=_kb_main(did))


_video_ctx: video_flow.VideoFlowContext | None = None


async def _unfurl_video_text_only(raw_text: str) -> str:
    """Быстрая `$0.00` пред-распаковка URL для проверки длины поста (<50 слов → OSINT)."""
    if os.environ.get("PYTEST_CURRENT_TEST"):
        return ""
    try:
        unf = await asyncio.to_thread(_unfurl_source_sync, raw_text, TWIDGEST_DB)
        if getattr(unf, "items", None) and getattr(unf, "enriched_text", ""):
            return str(unf.enriched_text)
    except Exception as exc:
        log.debug("video pre-unfurl skipped: %s", exc)
    return ""


async def _enrich_short_video_source(raw_text: str) -> tuple[str, float, int, int]:
    """Быстрый 1-запросный OSINT веб-поиск (~$0.002–$0.004) для коротких видео-постов (< 50 слов).

    Жёсткий предохранитель: 0 реальных `url_citation` -> пустой бриф (без выдумок).
    Заблокирован под `PYTEST_CURRENT_TEST`.
    """
    if os.environ.get("PYTEST_CURRENT_TEST"):
        return "", 0.0, 0, 0
    _essayist_mod.maybe_reload_env()
    api_key = _essayist_mod.resolve_llm_api_key()
    if not api_key:
        return "", 0.0, 0, 0
    base_url = _essayist_mod.resolve_llm_endpoint()
    default_fast = (
        _essayist_mod.POLZA_DEFAULT_MODEL_FAST
        if _essayist_mod.is_polza_gateway(base_url)
        else _essayist_mod.DEFAULT_MODEL_FAST
    )
    model_fast = (os.environ.get("OPENROUTER_MODEL_FAST") or default_fast).strip()
    client = _essayist_mod._OpenRouter(
        api_key,
        model_fast,
        max_attempts=2,
        base_delay=1.5,
        timeout=35,
    )
    sys_prompt = (
        "Ты фактчекер для короткого видеоролика. Проверь ключевое утверждение исходника веб-поиском.\n"
        "ПЕРВОЙ СТРОКОЙ выведи ровно один статус подтверждённости:\n"
        "- CLAIM_STATUS: confirmed — если ключевой факт подтверждён независимыми источниками;\n"
        "- CLAIM_STATUS: author_only — если факт/опыт опирается только на сам вирусный пост одного автора или сайт самого героя без независимой верификации (аналог TOPIC_PARTIAL);\n"
        "- CLAIM_STATUS: disputed — если в источниках есть опровержение, конфликт цифр или критика достоверности демо.\n"
        "Ниже дай 4–6 проверяемых сухих фактов буллитами: точное имя/должность ПРЯМЫХ участников события, даты, цифры, контекст и что именно не нашло независимого подтверждения. "
        "СТРОГО ЗАПРЕЩЕНО упоминать второстепенных журналистов, блогеров, авторов обзорных статей или случайных комментаторов, которых не было в исходнике. "
        "Пиши короткими буллитами на русском без воды и БЕЗ домыслов."
    )
    user_prompt = f"Короткий исходник:\n{raw_text[:1000]}\n\nВыдай только проверенные факты буллитами (до 900 символов)."
    try:
        answer, sources = await client.search(
            sys_prompt,
            user_prompt,
            max_tokens=420,
            max_results=5,
            temperature=0.1,
        )
    except Exception as exc:
        log.warning("video short-source OSINT search failed: %s", exc)
        return "", round(float(client.cost_usd), 6), int(client.usage_in), int(client.usage_out)

    cost_usd = round(float(client.cost_usd), 6)
    tin = int(client.usage_in)
    tout = int(client.usage_out)
    if not answer or not sources:
        return "", cost_usd, tin, tout
    src_lines = []
    for s in sources[:4]:
        u = getattr(s, "url", "") or ""
        t = getattr(s, "title", "") or ""
        if u:
            src_lines.append(f"- {t[:70]}: {u}" if t else f"- {u}")
    brief = answer.strip()[:1200]
    if src_lines:
        brief = brief + "\nИсточники:\n" + "\n".join(src_lines)
    return brief, cost_usd, tin, tout


async def _sync_pitch_batch_digest_message(bot: Bot, chat_id: int, batch_id: int) -> None:
    """Обновляет карточку дайджеста питчера после отмены с карточки Шага 1 или после публикации в YouTube (L5)."""
    batch = await st.get_video_pitch_batch(batch_id)
    if not batch or not batch.get("digest_msg_id"):
        return
    auto_yt_en = (await st.get_setting("video_pitch_auto_youtube", "1")).strip() != "0"
    raw_vm = await st.get_setting("video_pitch_veto_minutes", str(video_flow.DEFAULT_PITCH_AUTO_VETO_MINUTES))
    job_auto_active = auto_yt_en
    active_jid = batch.get("active_job_id")
    if active_jid:
        aj = await st.get_video_job(int(active_jid))
        if aj is not None:
            aov = aj.job_overrides()
            existing_pub = await video_flow._find_existing_yt_upload(st, aj)
            if existing_pub is not None or aov.get("__pitch_auto_status") == "uploaded_yt":
                batch["_active_job_uploaded"] = True
                job_auto_active = False
            elif aj.state == "cancelled" or aov.get("__pitch_auto_status") == "cancelled":
                batch["active_job_id"] = None
                job_auto_active = False
            else:
                job_auto_active = (
                    auto_yt_en
                    and str(aov.get("__pitch_auto_mode") or "") == "rhythm_yt"
                    and str(aov.get("__pitch_auto_status") or "") in ("waiting_script", "armed", "running_preview", "running_render")
                )
    batch["_auto_youtube_enabled"] = job_auto_active
    batch["_auto_veto_min"] = max(1, int(raw_vm) if str(raw_vm).isdigit() else video_flow.DEFAULT_PITCH_AUTO_VETO_MINUTES)
    txt, kb = _format_video_pitch_digest_card(batch)
    try:
        await bot.edit_message_text(
            txt,
            chat_id=chat_id,
            message_id=int(batch["digest_msg_id"]),
            parse_mode="HTML",
            reply_markup=kb,
            disable_web_page_preview=True,
        )
    except Exception:
        pass


def _ensure_video_router() -> video_flow.VideoFlowContext | None:
    """Подключает admin-only `video_flow` роутер ПОСЛЕ всех штатных хэндлеров `bot.py`."""
    global _video_ctx
    if _video_ctx is not None:
        return _video_ctx
    if ADMIN <= 0:
        return None
    _video_ctx = video_flow.VideoFlowContext(
        st=st,
        admin_id=ADMIN,
        list_channels_cb=lambda uid: auth.visible_channels(st, TWIDGEST_DB, uid, ADMIN),
        run_essay_cb=_run_custom_essay_for_channel,
        twidgest_db=str(Path(TWIDGEST_DB).resolve()),
        essayist_db=str(Path(ESSBOT_DB).resolve()),
        enrich_short_cb=_enrich_short_video_source,
        unfurl_text_cb=_unfurl_video_text_only,
        on_job_rendered_cb=_on_video_job_rendered,
        on_pitch_batch_sync_cb=_sync_pitch_batch_digest_message,
    )
    dp.include_router(video_flow.create_video_router(_video_ctx))
    return _video_ctx


async def main() -> None:
    if ADMIN == 0:
        raise SystemExit("ADMIN_USER_ID не задан в .env")
    token = os.environ.get("TELEGRAM_BOT_TOKEN")
    if not token:
        raise SystemExit("TELEGRAM_BOT_TOKEN не задан в .env")
    await st.init()
    await st.backfill_initial_scripts_from_disk()
    if not await st.get_setting("youtube_channel_id", ""):
        await st.set_setting("youtube_channel_id", DEFAULT_KELBIC_YOUTUBE_CHANNEL_ID)
    if not await st.get_setting("video_pitch_enabled", ""):
        await st.set_setting("video_pitch_enabled", "1")
    if not await st.get_setting("video_pitch_hours", ""):
        await st.set_setting("video_pitch_hours", str(DEFAULT_VIDEO_PITCH_HOURS))
    if not await st.get_setting("video_pitch_channel_id", ""):
        await st.set_setting("video_pitch_channel_id", str(DEFAULT_VIDEO_PITCH_CHANNEL_ID))
    await st.seed_default_video_testers(
        list(video_flow.DEFAULT_VIDEO_TESTER_USERNAMES),
        note="тестирование видео",
    )
    await crosslinks.ensure_crosslinks_table(TWIDGEST_DB)
    vctx = _ensure_video_router()
    if vctx is not None:
        vctx.sync_testers_from_rows(await st.list_video_testers())
    bot = Bot(token)
    if vctx is not None:
        rec = await vctx.recover_inflight_jobs(bot)
        if rec:
            log.info("video_flow recovery: %s", rec)
    asyncio.create_task(timer_loop(bot))
    asyncio.create_task(youtube_stats_loop())
    asyncio.create_task(video_pitch_loop(bot))
    await bot.set_my_commands([
        BotCommand(command="start", description="Начать / зарегистрироваться у бота"),
        BotCommand(command="vpitch", description="12ч видео-дайджест БД + авто-OSINT + сценарий Шага 1"),
        BotCommand(command="vloop", description="Граф автоулучшения Shorts и Playbook канала"),
        BotCommand(command="vstats", description="Динамика просмотров и лайков YouTube (6ч/24ч/48ч/7д)"),
        BotCommand(command="essay", description="Разбор: выбрать тему канала — /essay <id> [all]"),
        BotCommand(command="timer", description="Автоподбор: вкл/выкл и частота по каналам"),
        BotCommand(command="help", description="Справка по командам"),
    ])
    log.info("essayist-bot запущен; админ=%s, twidgest_db=%s, тик=%s мин",
             ADMIN, TWIDGEST_DB, TICK_MINUTES)
    await dp.start_polling(bot)


if __name__ == "__main__":
    asyncio.run(main())
