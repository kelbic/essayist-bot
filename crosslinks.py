"""Кросс-линк мост Essayist <-> Twidgest через общую SQLite-таблицу `story_crosslinks` (WAL).

Принципы:
1. Никакие Telegram-токены между процессами не передаются: Essayist читает свежие
   опубликованные сюжеты канала (24ч) и после публикации своего лонгрида ставит
   `backlink_status = 'PENDING'` с `essayist_post_url` и `bridge_hook`.
2. Все обращения к `twidgest.db` идут с `PRAGMA journal_mode=WAL` и `busy_timeout=8000`.
3. Сначала выполняется мгновенный детерминированный матчинг по `tweet_id` и URL источников,
   а при отсутствии прямого совпадения — быстрый матчинг на `google/gemini-2.5-flash-lite`
   строго БЕЗ веб-поиска.
"""
from __future__ import annotations

import asyncio
import json
import logging
import os
import re
import sqlite3
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from typing import Any

import aiosqlite

import essayist as _essayist_mod

logger = logging.getLogger("essayist.crosslinks")

MATCH_WINDOW_HOURS = 24.0
SQLITE_BUSY_TIMEOUT_MS = 8000

_TME_PRIVATE_RE = re.compile(r"^(?:https?://)?t\.me/c/(\d+)(?:/\d+)?/?$", re.I)
_TME_PUBLIC_RE = re.compile(r"^(?:https?://)?t\.me/([A-Za-z0-9_]{3,64})(?:/\d+)?/?$", re.I)
_STATUS_TWEET_ID_RE = re.compile(r"(?:x\.com|twitter\.com)/[^/\s]+/status/(\d+)", re.I)
_URL_RE = re.compile(r"https?://[^\s<>()\"']+", re.I)

STORY_MATCHER_SYSTEM = """\
Ты быстрый новостной редактор-матчер. Сопоставь тему будущего аналитического разбора со списком коротких новостей, уже вышедших в ЭТОМ ЖЕ Telegram-канале за последние 24 часа.

Правила:
- Ставь `"matched": true` СТРОГО ТОЛЬКО если тема разбора и одна из опубликованных сводок описывают ОДНО И ТО ЖЕ конкретное событие, релиз, модель, миссию или инцидент.
- Если это разные продукты, разные компании или просто смежная отрасль — верни `"matched": false, "idx": null`.
- Верни СТРОГО JSON без markdown:
{"matched": true, "idx": 0, "topic_fingerprint": "vendor product action"}"""


_CROSSLINKS_DDL = """
CREATE TABLE IF NOT EXISTS story_crosslinks (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    twidgest_channel_id INTEGER,
    telegram_chat_id TEXT NOT NULL,
    cluster_id INTEGER,
    topic_fingerprint TEXT NOT NULL,
    source_tweet_ids_json TEXT NOT NULL DEFAULT '[]',
    twidgest_summary_1line TEXT,
    twidgest_message_id INTEGER,
    twidgest_post_url TEXT,
    essayist_post_id TEXT,
    essayist_message_id INTEGER,
    essayist_post_url TEXT,
    bridge_hook TEXT,
    backlink_status TEXT NOT NULL DEFAULT 'NONE',
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS ix_story_crosslinks_status_updated
    ON story_crosslinks (backlink_status, updated_at);
CREATE INDEX IF NOT EXISTS ix_story_crosslinks_chat_created
    ON story_crosslinks (telegram_chat_id, created_at);
"""


@dataclass
class TwidgestStoryMatch:
    cluster_id: int | None
    crosslink_id: int | None
    twidgest_channel_id: int | None
    telegram_chat_id: str
    topic_fingerprint: str
    summary_1line: str
    twidgest_message_id: int | None
    twidgest_post_url: str | None
    match_method: str = "deterministic"
    tokens_in: int = 0
    tokens_out: int = 0
    cost_usd: float = 0.0
    cost_rub: float = 0.0


def to_iso_utc(dt: datetime | None = None) -> str:
    d = dt or datetime.now(timezone.utc)
    if d.tzinfo is not None:
        d = d.astimezone(timezone.utc).replace(tzinfo=None)
    return d.strftime("%Y-%m-%dT%H:%M:%SZ")


def parse_iso_utc(raw: str | datetime | None) -> datetime | None:
    if raw is None:
        return None
    if isinstance(raw, datetime):
        return raw.astimezone(timezone.utc).replace(tzinfo=None) if raw.tzinfo else raw
    s = str(raw).strip()
    if not s:
        return None
    if s.endswith("Z"):
        s = s[:-1]
    if "+" in s:
        s = s.split("+", 1)[0].strip()
    for fmt in (
        "%Y-%m-%dT%H:%M:%S.%f",
        "%Y-%m-%dT%H:%M:%S",
        "%Y-%m-%d %H:%M:%S.%f",
        "%Y-%m-%d %H:%M:%S",
        "%Y-%m-%dT%H:%M",
        "%Y-%m-%d %H:%M",
    ):
        try:
            return datetime.strptime(s, fmt)
        except ValueError:
            continue
    return None


def normalize_telegram_chat_id(raw_chat_id: int | str | None) -> str:
    """Приводит `target_chat_id` или `@username` канала к канонической строке."""
    if raw_chat_id is None:
        return ""
    if isinstance(raw_chat_id, int):
        return str(raw_chat_id)
    s = str(raw_chat_id).strip()
    if not s:
        return ""
    m_priv = _TME_PRIVATE_RE.match(s)
    if m_priv:
        return f"-100{m_priv.group(1)}"
    m_pub = _TME_PUBLIC_RE.match(s)
    if m_pub and m_pub.group(1).lower() != "c":
        return f"@{m_pub.group(1).lower()}"
    if s.startswith("@"):
        uname = s[1:].strip().lower()
        return f"@{uname}" if uname else ""
    if s.lstrip("-").isdigit():
        return str(int(s))
    return s.lower()


def build_telegram_post_url(
    chat_id: int | str | None,
    message_id: int | None,
    chat_username: str | None = None,
    fallback_post_url: str | None = None,
) -> str | None:
    """Формирует прямую ссылку на сообщение для публичных и приватных (`-100...`) каналов."""
    if message_id is None:
        return None
    try:
        mid = int(message_id)
    except (TypeError, ValueError):
        return None
    if mid <= 0:
        return None

    uname = (chat_username or "").strip().lstrip("@")
    if uname:
        return f"https://t.me/{uname}/{mid}"

    if fallback_post_url:
        m_fb = _TME_PUBLIC_RE.match(fallback_post_url.strip())
        if m_fb and m_fb.group(1).lower() != "c":
            return f"https://t.me/{m_fb.group(1)}/{mid}"

    if chat_id is None:
        return None
    raw_cid = str(chat_id).strip()
    if raw_cid.startswith("@") and len(raw_cid) > 1:
        return f"https://t.me/{raw_cid[1:]}/{mid}"
    if raw_cid.startswith("-100") and raw_cid[4:].isdigit():
        return f"https://t.me/c/{raw_cid[4:]}/{mid}"
    if raw_cid.startswith("-") and raw_cid[1:].isdigit():
        return f"https://t.me/c/{raw_cid[1:]}/{mid}"
    return None


def is_real_tweet_id(raw_tid: str | int | None) -> bool:
    if raw_tid is None:
        return False
    s = str(raw_tid).strip()
    if not s or s.startswith(("custom:", "pending:")):
        return False
    return True


def fallback_topic_fingerprint(text: str | None, author: str | None = None) -> str:
    cleaned = re.sub(r"https?://\S+|\bt\.co/\S+", " ", text or "", flags=re.I)
    tokens = re.findall(r"[A-Za-zА-Яа-яЁё0-9][A-Za-zА-Яа-яЁё0-9._-]{1,20}", cleaned.lower())
    stop = {
        "the", "and", "for", "with", "that", "this", "from", "into", "over",
        "now", "new", "our", "are", "was", "were", "has", "have", "just",
        "today", "more", "out", "here", "live", "watch", "для", "что", "как", "про",
    }
    picked: list[str] = []
    if author:
        au = re.sub(r"[^a-z0-9]+", "", author.lower().lstrip("@"))
        if au:
            picked.append(au)
    for tok in tokens:
        t_clean = tok.strip("._-")
        if len(t_clean) < 2 or t_clean in stop or t_clean in picked:
            continue
        picked.append(t_clean)
        if len(picked) >= 4:
            break
    return " ".join(picked[:5]) or "general essay story"


def _extract_tweet_ids_and_urls(
    tweet_id: str | None,
    tweet_url: str | None,
    tweet_text: str | None,
) -> tuple[set[str], set[str]]:
    tids: set[str] = set()
    urls: set[str] = set()

    if is_real_tweet_id(tweet_id):
        tids.add(str(tweet_id).strip())

    for blob in (tweet_url or "", tweet_text or ""):
        for m in _STATUS_TWEET_ID_RE.finditer(blob):
            tids.add(m.group(1))
        for raw_u in _URL_RE.findall(blob):
            if "x.com/" in raw_u.lower() or "twitter.com/" in raw_u.lower() or "t.co/" in raw_u.lower():
                continue
            clean = _essayist_mod._clean_source_url(raw_u)
            if clean:
                urls.add(clean)
    return tids, urls


async def _open_wal_db(db_path: str) -> aiosqlite.Connection:
    conn = await aiosqlite.connect(db_path, timeout=SQLITE_BUSY_TIMEOUT_MS / 1000.0)
    await conn.execute(f"PRAGMA busy_timeout={SQLITE_BUSY_TIMEOUT_MS}")
    await conn.execute("PRAGMA journal_mode=WAL")
    await conn.execute("PRAGMA synchronous=NORMAL")
    return conn


async def _has_table(conn: aiosqlite.Connection, table_name: str) -> bool:
    row = await (
        await conn.execute(
            "SELECT 1 FROM sqlite_master WHERE type='table' AND name=? LIMIT 1",
            (table_name,),
        )
    ).fetchone()
    return row is not None


async def ensure_crosslinks_table(twidgest_db_path: str) -> bool:
    """Идемпотентно создаёт `story_crosslinks` и индексы в `twidgest.db` (если файл БД существует)."""
    path = (twidgest_db_path or "").strip()
    if not path or not os.path.exists(path):
        return False
    conn = await _open_wal_db(path)
    try:
        await conn.executescript(_CROSSLINKS_DDL)
        await conn.commit()
        return True
    finally:
        await conn.close()


async def _load_recent_published_stories(
    twidgest_db_path: str,
    *,
    norm_chat_id: str,
    twidgest_channel_id: int | None,
    cutoff_dt: datetime,
) -> list[dict[str, Any]]:
    path = (twidgest_db_path or "").strip()
    if not path or not os.path.exists(path) or not norm_chat_id:
        return []

    cutoff_iso = to_iso_utc(cutoff_dt)
    stories: list[dict[str, Any]] = []
    by_cluster_id: dict[int, dict[str, Any]] = {}

    conn = await _open_wal_db(path)
    try:
        conn.row_factory = aiosqlite.Row
        has_xl = await _has_table(conn, "story_crosslinks")
        has_sc = await _has_table(conn, "story_clusters")
        has_ch = await _has_table(conn, "channels")

        if has_xl:
            xl_rows = await (
                await conn.execute(
                    "SELECT * FROM story_crosslinks "
                    "WHERE telegram_chat_id = ? "
                    "AND twidgest_message_id IS NOT NULL "
                    "ORDER BY id DESC LIMIT 40",
                    (norm_chat_id,),
                )
            ).fetchall()
            for r in xl_rows:
                ref_dt = parse_iso_utc(r["created_at"]) or parse_iso_utc(r["updated_at"])
                if ref_dt is not None and ref_dt < cutoff_dt:
                    continue
                tids: set[str] = set()
                try:
                    raw_list = json.loads(r["source_tweet_ids_json"] or "[]")
                    if isinstance(raw_list, list):
                        tids.update(str(x).strip() for x in raw_list if is_real_tweet_id(x))
                except Exception:
                    pass
                entry: dict[str, Any] = {
                    "crosslink_id": int(r["id"]),
                    "cluster_id": int(r["cluster_id"]) if r["cluster_id"] is not None else None,
                    "twidgest_channel_id": (
                        int(r["twidgest_channel_id"]) if r["twidgest_channel_id"] is not None else twidgest_channel_id
                    ),
                    "telegram_chat_id": norm_chat_id,
                    "topic_fingerprint": str(r["topic_fingerprint"] or ""),
                    "summary_1line": str(r["twidgest_summary_1line"] or ""),
                    "twidgest_message_id": int(r["twidgest_message_id"]),
                    "twidgest_post_url": str(r["twidgest_post_url"] or "") or None,
                    "tweet_ids": tids,
                    "ext_urls": set(),
                }
                stories.append(entry)
                if entry["cluster_id"] is not None:
                    by_cluster_id[entry["cluster_id"]] = entry

        if has_sc and has_ch:
            date_prefix = cutoff_iso.replace("T", " ").rstrip("Z")[:10]
            if twidgest_channel_id is not None:
                sc_sql = (
                    "SELECT sc.id, sc.channel_id, sc.topic_fingerprint, sc.summary_1line, "
                    "       sc.sources_json, sc.telegram_message_id, sc.telegram_post_url, "
                    "       sc.published_at, sc.created_at, c.target_chat_id "
                    "FROM story_clusters sc "
                    "JOIN channels c ON c.id = sc.channel_id "
                    "WHERE sc.telegram_message_id IS NOT NULL "
                    "AND COALESCE(sc.published_at, sc.created_at) >= ? "
                    "AND (sc.channel_id = ? OR LOWER(TRIM(CAST(c.target_chat_id AS TEXT))) = ?) "
                    "ORDER BY sc.id DESC LIMIT 40"
                )
                sc_params: tuple[Any, ...] = (date_prefix, int(twidgest_channel_id), norm_chat_id)
            else:
                sc_sql = (
                    "SELECT sc.id, sc.channel_id, sc.topic_fingerprint, sc.summary_1line, "
                    "       sc.sources_json, sc.telegram_message_id, sc.telegram_post_url, "
                    "       sc.published_at, sc.created_at, c.target_chat_id "
                    "FROM story_clusters sc "
                    "JOIN channels c ON c.id = sc.channel_id "
                    "WHERE sc.telegram_message_id IS NOT NULL "
                    "AND COALESCE(sc.published_at, sc.created_at) >= ? "
                    "AND LOWER(TRIM(CAST(c.target_chat_id AS TEXT))) = ? "
                    "ORDER BY sc.id DESC LIMIT 40"
                )
                sc_params = (date_prefix, norm_chat_id)
            sc_rows = await (await conn.execute(sc_sql, sc_params)).fetchall()
            for r in sc_rows:
                row_chat = normalize_telegram_chat_id(r["target_chat_id"])
                if row_chat != norm_chat_id:
                    continue
                ref_dt = parse_iso_utc(r["published_at"] or r["created_at"])
                if ref_dt is not None and ref_dt < cutoff_dt:
                    continue
                cid = int(r["id"])
                tids_sc: set[str] = set()
                urls_sc: set[str] = set()
                try:
                    srcs = json.loads(r["sources_json"] or "[]")
                    if isinstance(srcs, list):
                        for s in srcs:
                            if not isinstance(s, dict):
                                continue
                            tid_v = str(s.get("tweet_id") or "").strip()
                            if is_real_tweet_id(tid_v):
                                tids_sc.add(tid_v)
                            raw_u = str(s.get("url") or "").strip()
                            m_st = _STATUS_TWEET_ID_RE.search(raw_u)
                            if m_st:
                                tids_sc.add(m_st.group(1))
                            elif raw_u:
                                cu = _essayist_mod._clean_source_url(raw_u)
                                if cu:
                                    urls_sc.add(cu)
                            for txt_u in _URL_RE.findall(str(s.get("text_excerpt") or "")):
                                if "x.com/" not in txt_u.lower() and "t.co/" not in txt_u.lower():
                                    cu2 = _essayist_mod._clean_source_url(txt_u)
                                    if cu2:
                                        urls_sc.add(cu2)
                except Exception:
                    pass

                if cid in by_cluster_id:
                    existing = by_cluster_id[cid]
                    existing["tweet_ids"].update(tids_sc)
                    existing["ext_urls"].update(urls_sc)
                    if r["summary_1line"]:
                        existing["summary_1line"] = str(r["summary_1line"])
                    if r["telegram_post_url"] and not existing["twidgest_post_url"]:
                        existing["twidgest_post_url"] = str(r["telegram_post_url"])
                else:
                    post_url = str(r["telegram_post_url"] or "").strip() or build_telegram_post_url(
                        r["target_chat_id"], r["telegram_message_id"]
                    )
                    entry_sc: dict[str, Any] = {
                        "crosslink_id": None,
                        "cluster_id": cid,
                        "twidgest_channel_id": int(r["channel_id"]),
                        "telegram_chat_id": norm_chat_id,
                        "topic_fingerprint": str(r["topic_fingerprint"] or ""),
                        "summary_1line": str(r["summary_1line"] or ""),
                        "twidgest_message_id": int(r["telegram_message_id"]),
                        "twidgest_post_url": post_url,
                        "tweet_ids": tids_sc,
                        "ext_urls": urls_sc,
                    }
                    stories.append(entry_sc)
                    by_cluster_id[cid] = entry_sc
    except Exception as exc:
        logger.warning("crosslinks: failed reading twidgest stories (%s): %s", path, exc)
    finally:
        await conn.close()

    return stories


async def find_matching_twidgest_story(
    twidgest_db_path: str,
    *,
    telegram_chat_id: int | str | None,
    twidgest_channel_id: int | None = None,
    tweet_id: str | None = None,
    tweet_url: str | None = None,
    tweet_text: str = "",
    author: str | None = None,
    api_key: str | None = None,
    fast_model: str | None = None,
    allow_llm_fallback: bool = True,
    now_utc: datetime | None = None,
) -> TwidgestStoryMatch | None:
    """Ищет опубликованную за последние 24ч новость Twidgest в том же `telegram_chat_id`."""
    norm_chat = normalize_telegram_chat_id(telegram_chat_id)
    if not norm_chat:
        return None

    now = now_utc or datetime.now(timezone.utc)
    if now.tzinfo is not None:
        now_naive = now.astimezone(timezone.utc).replace(tzinfo=None)
    else:
        now_naive = now
    cutoff_dt = now_naive - timedelta(hours=MATCH_WINDOW_HOURS)

    stories = await _load_recent_published_stories(
        twidgest_db_path,
        norm_chat_id=norm_chat,
        twidgest_channel_id=twidgest_channel_id,
        cutoff_dt=cutoff_dt,
    )
    if not stories:
        return None

    cand_tids, cand_urls = _extract_tweet_ids_and_urls(tweet_id, tweet_url, tweet_text)

    # 1. Детерминированный матчинг по пересечению tweet_id или внешних URL источников
    for st in stories:
        if (cand_tids and (cand_tids & st["tweet_ids"])) or (cand_urls and (cand_urls & st["ext_urls"])):
            return TwidgestStoryMatch(
                cluster_id=st["cluster_id"],
                crosslink_id=st["crosslink_id"],
                twidgest_channel_id=st["twidgest_channel_id"],
                telegram_chat_id=norm_chat,
                topic_fingerprint=st["topic_fingerprint"] or fallback_topic_fingerprint(tweet_text, author),
                summary_1line=st["summary_1line"],
                twidgest_message_id=st["twidgest_message_id"],
                twidgest_post_url=st["twidgest_post_url"],
                match_method="deterministic",
            )

    # 2. Быстрый LLM-матчер на google/gemini-2.5-flash-lite строго БЕЗ веб-поиска
    if not allow_llm_fallback or not (tweet_text or "").strip():
        return None
    eff_key = _essayist_mod.resolve_llm_api_key(api_key)
    if not eff_key:
        return None

    on_polza = _essayist_mod.is_polza_gateway()
    def_fast = (
        _essayist_mod.POLZA_DEFAULT_MODEL_FAST
        if on_polza
        else _essayist_mod.DEFAULT_MODEL_FAST
    )
    model_name = fast_model or os.environ.get("OPENROUTER_MODEL_FAST") or def_fast
    matcher = _essayist_mod._OpenRouter(eff_key, model_name)

    candidates_payload = [
        {
            "idx": idx,
            "topic_fingerprint": st["topic_fingerprint"],
            "summary_1line": st["summary_1line"],
        }
        for idx, st in enumerate(stories[:20])
    ]
    user_prompt = (
        f"Опубликованные в этом же канале новости за 24ч ({len(candidates_payload)} шт.):\n"
        f"{json.dumps(candidates_payload, ensure_ascii=False)}\n\n"
        f"Тема будущего лонгрида:\n"
        f"Автор сигнала: @{author.lstrip('@') if author else 'custom'}\n"
        f"Текст:\n{tweet_text[:900]}"
    )
    raw = await matcher.call(STORY_MATCHER_SYSTEM, user_prompt, max_tokens=180, temperature=0.0)
    parsed = _essayist_mod._parse_json(raw)
    if not parsed or not parsed.get("matched"):
        return None

    raw_idx = parsed.get("idx")
    if raw_idx is None or not str(raw_idx).lstrip("-").isdigit():
        return None
    idx_val = int(raw_idx)
    if idx_val < 0 or idx_val >= len(stories[:20]):
        return None

    chosen = stories[idx_val]
    fp_out = (
        str(parsed.get("topic_fingerprint") or "").strip().lower()
        or chosen["topic_fingerprint"]
        or fallback_topic_fingerprint(tweet_text, author)
    )
    return TwidgestStoryMatch(
        cluster_id=chosen["cluster_id"],
        crosslink_id=chosen["crosslink_id"],
        twidgest_channel_id=chosen["twidgest_channel_id"],
        telegram_chat_id=norm_chat,
        topic_fingerprint=fp_out,
        summary_1line=chosen["summary_1line"],
        twidgest_message_id=chosen["twidgest_message_id"],
        twidgest_post_url=chosen["twidgest_post_url"],
        match_method="llm_fast",
        tokens_in=matcher.usage_in,
        tokens_out=matcher.usage_out,
        cost_usd=round(matcher.cost_usd, 6),
        cost_rub=round(matcher.cost_rub, 4),
    )


async def record_essayist_published(
    twidgest_db_path: str,
    *,
    draft_id: int | str,
    twidgest_channel_id: int | None,
    telegram_chat_id: int | str,
    essayist_message_id: int,
    essayist_post_url: str | None,
    bridge_hook: str,
    tweet_id: str | None = None,
    tweet_text: str = "",
    author: str | None = None,
    topic_fingerprint: str | None = None,
    matched_cluster_id: int | None = None,
    matched_crosslink_id: int | None = None,
    twidgest_message_id: int | None = None,
    twidgest_post_url: str | None = None,
    twidgest_summary_1line: str | None = None,
    now_utc: datetime | None = None,
) -> int | None:
    """Регистрирует опубликованный лонгрид Essayist в `story_crosslinks` со статусом `PENDING`."""
    path = (twidgest_db_path or "").strip()
    norm_chat = normalize_telegram_chat_id(telegram_chat_id)
    clean_hook = (bridge_hook or "").strip()
    eff_post_url = (essayist_post_url or "").strip() or build_telegram_post_url(
        telegram_chat_id, essayist_message_id, fallback_post_url=twidgest_post_url
    )
    if not path or not os.path.exists(path) or not norm_chat or not eff_post_url or not clean_hook:
        return None

    now_iso = to_iso_utc(now_utc)
    cand_tids, _ = _extract_tweet_ids_and_urls(tweet_id, None, tweet_text)
    eff_fp = (topic_fingerprint or "").strip() or fallback_topic_fingerprint(tweet_text, author)

    for attempt in range(1, 4):
        conn = await _open_wal_db(path)
        try:
            conn.row_factory = aiosqlite.Row
            await conn.executescript(_CROSSLINKS_DDL)

            cur_cl_id = matched_cluster_id
            target_xl_id = int(matched_crosslink_id) if matched_crosslink_id is not None else None
            if target_xl_id is None and cur_cl_id is not None:
                row_xl = await (
                    await conn.execute(
                        "SELECT id FROM story_crosslinks WHERE cluster_id = ? ORDER BY id DESC LIMIT 1",
                        (int(cur_cl_id),),
                    )
                ).fetchone()
                if row_xl:
                    target_xl_id = int(row_xl["id"])

            sc_meta: dict[str, Any] = {}
            local_tids = set(cand_tids)
            if cur_cl_id is not None and await _has_table(conn, "story_clusters"):
                sc_row = await (
                    await conn.execute(
                        "SELECT channel_id, topic_fingerprint, summary_1line, sources_json, "
                        "       telegram_message_id, telegram_post_url, published_at, created_at "
                        "FROM story_clusters WHERE id = ? LIMIT 1",
                        (int(cur_cl_id),),
                    )
                ).fetchone()
                if sc_row:
                    sc_meta = dict(sc_row)
                    try:
                        for item in json.loads(sc_row["sources_json"] or "[]"):
                            if isinstance(item, dict) and is_real_tweet_id(item.get("tweet_id")):
                                local_tids.add(str(item["tweet_id"]).strip())
                    except Exception:
                        pass

            if cur_cl_id is None and local_tids and await _has_table(conn, "story_clusters"):
                q_rows = await (
                    await conn.execute(
                        "SELECT id, channel_id, topic_fingerprint, summary_1line, sources_json, "
                        "       telegram_message_id, telegram_post_url "
                        "FROM story_clusters WHERE channel_id = ? AND status IN ('QUEUED', 'PUBLISHED') "
                        "ORDER BY id DESC LIMIT 20",
                        (int(twidgest_channel_id or 0),),
                    )
                ).fetchall()
                for qr in q_rows:
                    try:
                        q_tids = {
                            str(it.get("tweet_id")).strip()
                            for it in json.loads(qr["sources_json"] or "[]")
                            if isinstance(it, dict) and is_real_tweet_id(it.get("tweet_id"))
                        }
                    except Exception:
                        q_tids = set()
                    if local_tids & q_tids:
                        cur_cl_id = int(qr["id"])
                        sc_meta = dict(qr)
                        local_tids.update(q_tids)
                        row_xl2 = await (
                            await conn.execute(
                                "SELECT id FROM story_crosslinks WHERE cluster_id = ? ORDER BY id DESC LIMIT 1",
                                (cur_cl_id,),
                            )
                        ).fetchone()
                        if row_xl2:
                            target_xl_id = int(row_xl2["id"])
                        break

            if target_xl_id is not None:
                prev = await (
                    await conn.execute(
                        "SELECT source_tweet_ids_json, twidgest_message_id, twidgest_post_url, "
                        "       twidgest_summary_1line, essayist_post_id, backlink_status "
                        "FROM story_crosslinks WHERE id = ?",
                        (target_xl_id,),
                    )
                ).fetchone()
                # Правило «один разбор на кластер»: если кластер уже LINKED с другим разбором — не перезатираем его
                if (
                    prev
                    and prev["backlink_status"] == "LINKED"
                    and prev["essayist_post_id"]
                    and str(prev["essayist_post_id"]) != str(draft_id)
                ):
                    return target_xl_id

                merged_tids: list[str] = []
                if prev:
                    try:
                        for x in json.loads(prev["source_tweet_ids_json"] or "[]"):
                            if is_real_tweet_id(x) and str(x).strip() not in merged_tids:
                                merged_tids.append(str(x).strip())
                    except Exception:
                        pass
                for t in sorted(local_tids):
                    if t not in merged_tids:
                        merged_tids.append(t)

                eff_tw_msg = (
                    twidgest_message_id
                    or (prev["twidgest_message_id"] if prev else None)
                    or sc_meta.get("telegram_message_id")
                )
                eff_tw_url = (
                    twidgest_post_url
                    or (prev["twidgest_post_url"] if prev else None)
                    or sc_meta.get("telegram_post_url")
                )
                eff_sum = (
                    twidgest_summary_1line
                    or (prev["twidgest_summary_1line"] if prev else None)
                    or sc_meta.get("summary_1line")
                )

                await conn.execute(
                    "UPDATE story_crosslinks "
                    "SET cluster_id = COALESCE(cluster_id, ?), "
                    "    source_tweet_ids_json = ?, "
                    "    twidgest_summary_1line = COALESCE(twidgest_summary_1line, ?), "
                    "    twidgest_message_id = COALESCE(twidgest_message_id, ?), "
                    "    twidgest_post_url = COALESCE(twidgest_post_url, ?), "
                    "    essayist_post_id = ?, "
                    "    essayist_message_id = ?, "
                    "    essayist_post_url = ?, "
                    "    bridge_hook = ?, "
                    "    backlink_status = 'PENDING', "
                    "    updated_at = ? "
                    "WHERE id = ?",
                    (
                        cur_cl_id,
                        json.dumps(merged_tids, ensure_ascii=False),
                        eff_sum,
                        eff_tw_msg,
                        eff_tw_url,
                        str(draft_id),
                        int(essayist_message_id),
                        eff_post_url,
                        clean_hook,
                        now_iso,
                        target_xl_id,
                    ),
                )
                await conn.commit()
                return target_xl_id

            eff_tw_msg_new = twidgest_message_id or sc_meta.get("telegram_message_id")
            eff_tw_url_new = (
                twidgest_post_url
                or sc_meta.get("telegram_post_url")
                or build_telegram_post_url(telegram_chat_id, eff_tw_msg_new)
            )
            eff_sum_new = twidgest_summary_1line or sc_meta.get("summary_1line")
            eff_fp_new = sc_meta.get("topic_fingerprint") or eff_fp
            eff_ch_new = twidgest_channel_id or sc_meta.get("channel_id")

            cur = await conn.execute(
                "INSERT INTO story_crosslinks ("
                "    twidgest_channel_id, telegram_chat_id, cluster_id, topic_fingerprint, "
                "    source_tweet_ids_json, twidgest_summary_1line, twidgest_message_id, twidgest_post_url, "
                "    essayist_post_id, essayist_message_id, essayist_post_url, bridge_hook, "
                "    backlink_status, created_at, updated_at"
                ") VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 'PENDING', ?, ?)",
                (
                    eff_ch_new,
                    norm_chat,
                    cur_cl_id,
                    eff_fp_new,
                    json.dumps(sorted(local_tids), ensure_ascii=False),
                    eff_sum_new,
                    eff_tw_msg_new,
                    eff_tw_url_new,
                    str(draft_id),
                    int(essayist_message_id),
                    eff_post_url,
                    clean_hook,
                    sc_meta.get("published_at") or sc_meta.get("created_at") or now_iso,
                    now_iso,
                ),
            )
            await conn.commit()
            return int(cur.lastrowid)
        except sqlite3.OperationalError as exc:
            if attempt < 3 and "locked" in str(exc).lower():
                logger.warning("crosslinks: sqlite busy on attempt %d, retrying...", attempt)
                await asyncio.sleep(0.3 * attempt)
                continue
            logger.exception("crosslinks: failed recording essayist publish: %s", exc)
            return None
        except Exception as exc:
            logger.exception("crosslinks: failed recording essayist publish: %s", exc)
            return None
        finally:
            await conn.close()
    return None
