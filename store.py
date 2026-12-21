"""Своя БД эссеист-бота (pending_drafts + tenant-слой). НИ БАЙТА в базу twidgest.

Ключевая защита (Момент 1): атомарный дедуп публикации через статус-машину.
claim_for_publish переводит pending→publishing ровно один раз; повторное нажатие
получит False и ничего не отправит. Плюс append-only аудит-лог опубликованного.

Tenant-слой (вариант B): допуск к Essayist Pro (essayist_users) и per-channel
конфиг автоподбора (essay_config) живут ЗДЕСЬ; владение каналом читается из
twidgest read-only (candidates). Связующий ключ — Telegram user id.
"""
from __future__ import annotations

import json
from datetime import datetime, timedelta, timezone
from dataclasses import dataclass

import aiosqlite

REJECT_REASONS = ("факт-ошибка", "стиль", "не интересно", "другое")


def _now() -> str:
    return datetime.now(timezone.utc).isoformat()


def _now_plus_days(days: int) -> str:
    return (datetime.now(timezone.utc) + timedelta(days=days)).isoformat()


def _not_expired(expires_at: str | None) -> bool:
    """True если срок не задан (бессрочно) или ещё не истёк. Битую дату трактуем как активную."""
    if not expires_at:
        return True
    try:
        exp = datetime.fromisoformat(expires_at)
    except ValueError:
        return True
    if exp.tzinfo is None:
        exp = exp.replace(tzinfo=timezone.utc)
    return exp > datetime.now(timezone.utc)


@dataclass
class Draft:
    id: int
    channel_id: int
    owner_user_id: int | None
    tweet_id: str
    tweet_text: str
    author: str | None
    niche: str
    target_chat_id: int | None
    title: str
    brief: str
    draft: str
    violations: list[dict]
    total_searches: int
    status: str
    revision_count: int
    reject_reason: str | None
    published_message_id: int | None
    bridge_hook: str = ""
    matched_cluster_id: int | None = None
    matched_crosslink_id: int | None = None
    twidgest_message_id: int | None = None
    twidgest_post_url: str | None = None
    twidgest_summary_1line: str | None = None
    topic_fingerprint: str | None = None


VIDEO_BUSY_STATES = ("scripting", "previewing", "revoicing", "rendering", "dubbing_en")
VIDEO_EDITABLE_STATES = ("script_edit", "preview_ready", "needs_source_text")
_ALLOWED_VIDEO_THEMES = ("dark", "paper", "cinema", "story", "cartoon", "three3d", "true_crime")


def extract_concept_passport_dict(script_json: dict | None) -> dict[str, str]:
    """Извлекает однострочный паспорт концепции ролика (`Формат · Угол · «Хук»`, метод @densancar)."""
    import re as _re

    sc = script_json if isinstance(script_json, dict) else {}
    variants = sc.get("variants") if isinstance(sc.get("variants"), list) else []
    if not variants and isinstance(sc.get("concept_passport"), dict) and sc["concept_passport"].get("concept_line"):
        cp0 = sc["concept_passport"]
        return {
            "format_tag": str(cp0.get("format_tag") or "digest_lead")[:32],
            "angle_label": str(cp0.get("angle_label") or "ФАКТЫ")[:36],
            "hook_text": str(cp0.get("hook_text") or "")[:120],
            "concept_line": str(cp0.get("concept_line") or "")[:200],
        }
    try:
        a_idx = max(0, min(len(variants) - 1, int(sc.get("active_variant") or 0))) if variants else 0
    except (TypeError, ValueError):
        a_idx = 0
    act_v = variants[a_idx] if (variants and isinstance(variants[a_idx], dict)) else {}
    fmt = _re.sub(r"[^a-z0-9_:-]", "", str(act_v.get("format") or sc.get("format") or "digest_lead").strip().lower())[:32] or "digest_lead"
    angle = str(act_v.get("angle_label") or sc.get("hud_tag") or "ФАКТЫ").replace("\u0301", "").strip()[:28] or "ФАКТЫ"
    vo = str(
        act_v.get("voiceover_ru")
        or act_v.get("voiceover_en")
        or sc.get("voiceover_ru")
        or sc.get("voiceover_en")
        or ""
    ).replace("\u0301", "").strip()
    vo = _re.sub(r"\s+", " ", vo).strip()
    first_sent = ""
    if vo:
        parts = _re.split(r"(?<=[.!?…])\s+", vo, maxsplit=1)
        first_sent = (parts[0] if parts else vo).strip()
    if not first_sent:
        first_sent = str(act_v.get("hook_moment") or sc.get("hud_title") or "").replace("\u0301", "").strip()
    hook_short = (first_sent[:104].rstrip(" ,;:-") + "…") if len(first_sent) > 105 else first_sent
    concept_line = f"{fmt} · {angle} · «{hook_short}»" if hook_short else f"{fmt} · {angle}"
    return {
        "format_tag": fmt,
        "angle_label": angle,
        "hook_text": hook_short,
        "concept_line": concept_line[:200],
    }


_extract_concept_passport_dict = extract_concept_passport_dict


@dataclass
class VideoJob:
    id: int
    user_id: int
    source_msg_id: int | None
    channel_id: int | None
    source_text: str
    media_json: str
    state: str
    script_json: str
    work_dir: str
    tts_path: str
    align_path: str
    sheet_path: str
    mp4_path: str
    cost_usd: float
    unit_name: str
    error_text: str
    created_at: str
    updated_at: str
    card_msg_id: int | None = None
    attempt: int = 0
    result_path: str = ""
    job_overrides_json: str = "{}"
    preview_mp3_path: str = ""
    scene_source: str = ""
    tts_model: str = "eleven_multilingual_v2"
    lang: str = "ru"
    theme: str = "dark"
    prompt_version: str = ""

    def media_paths(self) -> list[str]:
        try:
            v = json.loads(self.media_json or "[]")
            return [str(x) for x in v] if isinstance(v, list) else []
        except Exception:
            return []

    def script_dict(self) -> dict | None:
        try:
            v = json.loads(self.script_json or "")
            return v if isinstance(v, dict) else None
        except Exception:
            return None

    def job_overrides(self) -> dict[str, str]:
        try:
            v = json.loads(self.job_overrides_json or "{}")
            return {str(k): str(val) for k, val in v.items()} if isinstance(v, dict) else {}
        except Exception:
            return {}


_VIDEO_JOB_UPDATABLE_COLS = frozenset(
    {
        "channel_id",
        "source_text",
        "media_json",
        "state",
        "script_json",
        "work_dir",
        "tts_path",
        "align_path",
        "sheet_path",
        "mp4_path",
        "cost_usd",
        "unit_name",
        "error_text",
        "card_msg_id",
        "attempt",
        "result_path",
        "job_overrides_json",
        "preview_mp3_path",
        "scene_source",
        "tts_model",
        "lang",
        "theme",
        "prompt_version",
    }
)


_SCHEMA = """
CREATE TABLE IF NOT EXISTS pending_drafts (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    channel_id INTEGER NOT NULL,
    owner_user_id INTEGER,
    tweet_id TEXT,
    tweet_text TEXT,
    author TEXT,
    niche TEXT,
    target_chat_id INTEGER,
    title TEXT,
    brief TEXT DEFAULT '',
    draft TEXT DEFAULT '',
    violations_json TEXT DEFAULT '[]',
    total_searches INTEGER DEFAULT 0,
    status TEXT DEFAULT 'pending',
    revision_count INTEGER DEFAULT 0,
    reject_reason TEXT,
    published_message_id INTEGER,
    published_at TEXT,
    created_at TEXT,
    decided_at TEXT,
    bridge_hook TEXT DEFAULT '',
    matched_cluster_id INTEGER,
    matched_crosslink_id INTEGER,
    twidgest_message_id INTEGER,
    twidgest_post_url TEXT,
    twidgest_summary_1line TEXT,
    topic_fingerprint TEXT
);
"""


_SETTINGS_SCHEMA = """
CREATE TABLE IF NOT EXISTS settings (key TEXT PRIMARY KEY, value TEXT);
CREATE TABLE IF NOT EXISTS channel_flags (channel_id INTEGER PRIMARY KEY, enabled INTEGER DEFAULT 1);
"""


# Tenant-слой. Создаётся ПОСЛЕ миграции owner_user_id — индекс ниже на неё опирается.
_TENANT_SCHEMA = """
CREATE TABLE IF NOT EXISTS bot_users (
    user_id    INTEGER PRIMARY KEY,          -- нажал /start → боту можно писать первым
    started_at TEXT
);
CREATE TABLE IF NOT EXISTS essayist_users (
    user_id    INTEGER PRIMARY KEY,          -- == twidgest tg_user_id
    enabled    INTEGER NOT NULL DEFAULT 0,   -- допуск к Essayist Pro
    note       TEXT,
    granted_at TEXT,
    expires_at TEXT
);
CREATE TABLE IF NOT EXISTS essay_costs (
    id         INTEGER PRIMARY KEY AUTOINCREMENT,
    channel_id INTEGER NOT NULL,
    user_id    INTEGER NOT NULL,
    ok         INTEGER NOT NULL,
    searches   INTEGER NOT NULL DEFAULT 0,
    tokens_in  INTEGER NOT NULL DEFAULT 0,
    tokens_out INTEGER NOT NULL DEFAULT 0,
    cost_usd   REAL NOT NULL DEFAULT 0.0,
    created_at TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_costs_created ON essay_costs(created_at);
CREATE TABLE IF NOT EXISTS essay_config (
    channel_id      INTEGER PRIMARY KEY,      -- id канала в twidgest
    user_id         INTEGER NOT NULL,         -- владелец (кэш из twidgest, для фильтра)
    enabled         INTEGER NOT NULL DEFAULT 0,   -- ОПТ-ИН: по умолчанию выкл
    frequency_hours INTEGER NOT NULL DEFAULT 12,
    mode            TEXT NOT NULL DEFAULT 'hil',  -- hil | auto
    last_run_at     TEXT,
    last_error      TEXT
);
CREATE TABLE IF NOT EXISTS skipped_topics (
    channel_id INTEGER NOT NULL,
    tweet_id   TEXT NOT NULL,
    reason     TEXT,
    ts         TEXT,
    PRIMARY KEY (channel_id, tweet_id)
);
CREATE INDEX IF NOT EXISTS idx_essay_config_user ON essay_config(user_id);
CREATE INDEX IF NOT EXISTS idx_pending_owner ON pending_drafts(owner_user_id, status);
"""

_VIDEO_SCHEMA = """
CREATE TABLE IF NOT EXISTS video_jobs (
    id                 INTEGER PRIMARY KEY AUTOINCREMENT,
    user_id            INTEGER NOT NULL,
    source_msg_id      INTEGER,
    channel_id         INTEGER,
    source_text        TEXT NOT NULL DEFAULT '',
    media_json         TEXT NOT NULL DEFAULT '[]',
    state              TEXT NOT NULL DEFAULT 'choose_format',
    script_json        TEXT NOT NULL DEFAULT '',
    work_dir           TEXT NOT NULL DEFAULT '',
    tts_path           TEXT NOT NULL DEFAULT '',
    align_path         TEXT NOT NULL DEFAULT '',
    sheet_path         TEXT NOT NULL DEFAULT '',
    mp4_path           TEXT NOT NULL DEFAULT '',
    cost_usd           REAL NOT NULL DEFAULT 0.0,
    unit_name          TEXT NOT NULL DEFAULT '',
    error_text         TEXT NOT NULL DEFAULT '',
    created_at         TEXT NOT NULL,
    updated_at         TEXT NOT NULL,
    card_msg_id        INTEGER,
    attempt            INTEGER NOT NULL DEFAULT 0,
    result_path        TEXT NOT NULL DEFAULT '',
    job_overrides_json TEXT NOT NULL DEFAULT '{}',
    preview_mp3_path   TEXT NOT NULL DEFAULT '',
    scene_source       TEXT NOT NULL DEFAULT '',
    tts_model          TEXT NOT NULL DEFAULT 'eleven_multilingual_v2',
    lang               TEXT NOT NULL DEFAULT 'ru',
    theme              TEXT NOT NULL DEFAULT 'dark',
    prompt_version     TEXT NOT NULL DEFAULT ''
);
CREATE INDEX IF NOT EXISTS idx_video_jobs_user_state ON video_jobs(user_id, state, updated_at);
CREATE INDEX IF NOT EXISTS idx_video_jobs_card ON video_jobs(user_id, card_msg_id);
CREATE TABLE IF NOT EXISTS video_testers (
    key        TEXT PRIMARY KEY,
    username   TEXT NOT NULL DEFAULT '',
    user_id    INTEGER,
    enabled    INTEGER NOT NULL DEFAULT 1,
    note       TEXT,
    granted_at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS video_user_prefs (
    user_id          INTEGER PRIMARY KEY,
    username         TEXT NOT NULL DEFAULT '',
    preferred_voice  TEXT NOT NULL DEFAULT '',
    preferred_scenes INTEGER NOT NULL DEFAULT 0,
    updated_at       TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS video_publications (
    id             INTEGER PRIMARY KEY AUTOINCREMENT,
    job_id         INTEGER NOT NULL,
    platform       TEXT NOT NULL,
    url            TEXT NOT NULL DEFAULT '',
    published_at   TEXT NOT NULL,
    views          INTEGER NOT NULL DEFAULT 0,
    avg_view_pct   REAL,
    completion_pct REAL,
    hold_3s_pct    REAL,
    comments       INTEGER NOT NULL DEFAULT 0,
    script_profile TEXT NOT NULL DEFAULT 'hook_first',
    captions_mode  TEXT NOT NULL DEFAULT 'karaoke',
    theme          TEXT NOT NULL DEFAULT '',
    format_tag     TEXT NOT NULL DEFAULT '',
    angle_label    TEXT NOT NULL DEFAULT '',
    hook_text      TEXT NOT NULL DEFAULT '',
    concept_line   TEXT NOT NULL DEFAULT '',
    updated_at     TEXT NOT NULL,
    UNIQUE(job_id, platform)
);
CREATE INDEX IF NOT EXISTS idx_video_pubs_profile ON video_publications(script_profile, captions_mode, platform);
"""


class Store:
    """status: pending | publishing | published | rejected | regenerating"""

    def __init__(self, db_path: str, publish_log: str = "publish_log.jsonl") -> None:
        self.db_path = db_path
        self.publish_log = publish_log

    async def init(self) -> None:
        async with aiosqlite.connect(self.db_path, timeout=8.0) as db:
            await db.execute("PRAGMA busy_timeout=5000")
            await db.execute("PRAGMA journal_mode=WAL")
            await db.execute("PRAGMA synchronous=NORMAL")
            await db.executescript(_SCHEMA)
            await db.executescript(_SETTINGS_SCHEMA)
            await self._migrate_pending(db)  # owner_user_id и crosslink-поля в старой pending_drafts
            await db.executescript(_TENANT_SCHEMA)
            await self._migrate_tenant(db)   # last_error в старой essay_config + kind/chars в essay_costs
            await db.executescript(_VIDEO_SCHEMA)
            await self._migrate_video(db)
            await db.commit()

    async def _migrate_pending(self, db) -> None:
        """Идемпотентно: owner_user_id и поля кросс-линка в уже существующей pending_drafts."""
        cur = await db.execute("PRAGMA table_info(pending_drafts)")
        cols = {r[1] for r in await cur.fetchall()}
        extra_cols = (
            ("owner_user_id", "INTEGER"),
            ("bridge_hook", "TEXT DEFAULT ''"),
            ("matched_cluster_id", "INTEGER"),
            ("matched_crosslink_id", "INTEGER"),
            ("twidgest_message_id", "INTEGER"),
            ("twidgest_post_url", "TEXT"),
            ("twidgest_summary_1line", "TEXT"),
            ("topic_fingerprint", "TEXT"),
        )
        for col_name, col_type in extra_cols:
            if col_name not in cols:
                await db.execute(f"ALTER TABLE pending_drafts ADD COLUMN {col_name} {col_type}")

    async def _migrate_tenant(self, db) -> None:
        """Идемпотентно: last_error в essay_config и expires_at в essayist_users."""
        cur = await db.execute("PRAGMA table_info(essay_config)")
        cols = {r[1] for r in await cur.fetchall()}
        if "last_error" not in cols:
            await db.execute("ALTER TABLE essay_config ADD COLUMN last_error TEXT")
        cur = await db.execute("PRAGMA table_info(essayist_users)")
        ucols = {r[1] for r in await cur.fetchall()}
        if "expires_at" not in ucols:
            await db.execute("ALTER TABLE essayist_users ADD COLUMN expires_at TEXT")
        if "plan" not in ucols:
            await db.execute("ALTER TABLE essayist_users ADD COLUMN plan TEXT DEFAULT 'manual'")
        if "essays_used" not in ucols:
            await db.execute(
                "ALTER TABLE essayist_users ADD COLUMN essays_used INTEGER NOT NULL DEFAULT 0")
        cur = await db.execute("PRAGMA table_info(essay_costs)")
        ccols = {r[1] for r in await cur.fetchall()}
        if "cost_usd" not in ccols:
            await db.execute("ALTER TABLE essay_costs ADD COLUMN cost_usd REAL DEFAULT 0.0")
        if "kind" not in ccols:
            await db.execute("ALTER TABLE essay_costs ADD COLUMN kind TEXT DEFAULT 'essay'")
        if "chars" not in ccols:
            await db.execute("ALTER TABLE essay_costs ADD COLUMN chars INTEGER NOT NULL DEFAULT 0")

    async def _migrate_video(self, db) -> None:
        """Идемпотентная миграция доп. колонок `video_jobs`."""
        cur = await db.execute("PRAGMA table_info(video_jobs)")
        vcols = {r[1] for r in await cur.fetchall()}
        extra = (
            ("card_msg_id", "INTEGER"),
            ("attempt", "INTEGER NOT NULL DEFAULT 0"),
            ("result_path", "TEXT NOT NULL DEFAULT ''"),
            ("job_overrides_json", "TEXT NOT NULL DEFAULT '{}'"),
            ("preview_mp3_path", "TEXT NOT NULL DEFAULT ''"),
            ("scene_source", "TEXT NOT NULL DEFAULT ''"),
            ("tts_model", "TEXT NOT NULL DEFAULT 'eleven_multilingual_v2'"),
            ("lang", "TEXT NOT NULL DEFAULT 'ru'"),
            ("theme", "TEXT NOT NULL DEFAULT 'dark'"),
            ("prompt_version", "TEXT NOT NULL DEFAULT ''"),
        )
        for col, ctype in extra:
            if col not in vcols:
                await db.execute(f"ALTER TABLE video_jobs ADD COLUMN {col} {ctype}")
        cur_p = await db.execute("PRAGMA table_info(video_publications)")
        pcols = {r[1] for r in await cur_p.fetchall()}
        for col, ctype in (
            ("format_tag", "TEXT NOT NULL DEFAULT ''"),
            ("angle_label", "TEXT NOT NULL DEFAULT ''"),
            ("hook_text", "TEXT NOT NULL DEFAULT ''"),
            ("concept_line", "TEXT NOT NULL DEFAULT ''"),
        ):
            if col not in pcols:
                await db.execute(f"ALTER TABLE video_publications ADD COLUMN {col} {ctype}")

    async def create_draft(self, *, channel_id, tweet_id, tweet_text, author, niche,
                           target_chat_id, title, brief, draft, violations,
                           total_searches, owner_user_id=None,
                           bridge_hook: str = "",
                           matched_cluster_id: int | None = None,
                           matched_crosslink_id: int | None = None,
                           twidgest_message_id: int | None = None,
                           twidgest_post_url: str | None = None,
                           twidgest_summary_1line: str | None = None,
                           topic_fingerprint: str | None = None) -> int:
        async with aiosqlite.connect(self.db_path, timeout=8.0) as db:
            await db.execute("PRAGMA busy_timeout=5000")
            cur = await db.execute(
                "INSERT INTO pending_drafts (channel_id, owner_user_id, tweet_id, tweet_text, "
                "author, niche, target_chat_id, title, brief, draft, violations_json, "
                "total_searches, status, created_at, bridge_hook, matched_cluster_id, "
                "matched_crosslink_id, twidgest_message_id, twidgest_post_url, "
                "twidgest_summary_1line, topic_fingerprint) "
                "VALUES (?,?,?,?,?,?,?,?,?,?,?,?, 'pending', ?, ?,?,?,?,?,?,?)",
                (channel_id, owner_user_id, tweet_id, tweet_text, author, niche, target_chat_id,
                 title, brief, draft, json.dumps(violations, ensure_ascii=False),
                 total_searches, _now(), bridge_hook or "", matched_cluster_id,
                 matched_crosslink_id, twidgest_message_id, twidgest_post_url,
                 twidgest_summary_1line, topic_fingerprint),
            )
            await db.commit()
            return cur.lastrowid

    async def get(self, draft_id: int) -> Draft | None:
        async with aiosqlite.connect(self.db_path, timeout=8.0) as db:
            db.row_factory = aiosqlite.Row
            row = await (await db.execute(
                "SELECT * FROM pending_drafts WHERE id = ?", (draft_id,))).fetchone()
        if not row:
            return None
        row_keys = set(row.keys())
        return Draft(
            id=row["id"], channel_id=row["channel_id"], owner_user_id=row["owner_user_id"],
            tweet_id=row["tweet_id"], tweet_text=row["tweet_text"], author=row["author"],
            niche=row["niche"], target_chat_id=row["target_chat_id"], title=row["title"],
            brief=row["brief"], draft=row["draft"],
            violations=json.loads(row["violations_json"] or "[]"),
            total_searches=row["total_searches"], status=row["status"],
            revision_count=row["revision_count"], reject_reason=row["reject_reason"],
            published_message_id=row["published_message_id"],
            bridge_hook=(row["bridge_hook"] or "") if "bridge_hook" in row_keys else "",
            matched_cluster_id=row["matched_cluster_id"] if "matched_cluster_id" in row_keys else None,
            matched_crosslink_id=row["matched_crosslink_id"] if "matched_crosslink_id" in row_keys else None,
            twidgest_message_id=row["twidgest_message_id"] if "twidgest_message_id" in row_keys else None,
            twidgest_post_url=row["twidgest_post_url"] if "twidgest_post_url" in row_keys else None,
            twidgest_summary_1line=row["twidgest_summary_1line"] if "twidgest_summary_1line" in row_keys else None,
            topic_fingerprint=row["topic_fingerprint"] if "topic_fingerprint" in row_keys else None,
        )

    async def claim_for_publish(self, draft_id: int) -> bool:
        """Атомарно pending→publishing. True ровно один раз; повтор → False."""
        async with aiosqlite.connect(self.db_path) as db:
            cur = await db.execute(
                "UPDATE pending_drafts SET status='publishing' "
                "WHERE id=? AND status='pending'", (draft_id,))
            await db.commit()
            return cur.rowcount == 1

    async def finalize_publish(self, draft_id: int, message_id: int) -> None:
        async with aiosqlite.connect(self.db_path) as db:
            await db.execute(
                "UPDATE pending_drafts SET status='published', published_message_id=?, "
                "published_at=?, decided_at=? WHERE id=?",
                (message_id, _now(), _now(), draft_id))
            await db.commit()
            row = await (await db.execute(
                "SELECT channel_id, tweet_id, target_chat_id, owner_user_id FROM pending_drafts WHERE id=?",
                (draft_id,))).fetchone()
        with open(self.publish_log, "a", encoding="utf-8") as f:
            f.write(json.dumps({
                "ts": _now(), "draft_id": draft_id, "message_id": message_id,
                "channel_id": row[0], "tweet_id": row[1], "target_chat_id": row[2],
                "owner_user_id": row[3], "sender": "essayist-bot",
            }, ensure_ascii=False) + "\n")

    async def revert_publish(self, draft_id: int) -> None:
        """Откат publishing→pending, если отправка упала."""
        async with aiosqlite.connect(self.db_path) as db:
            await db.execute(
                "UPDATE pending_drafts SET status='pending' "
                "WHERE id=? AND status='publishing'", (draft_id,))
            await db.commit()

    async def reject(self, draft_id: int, reason: str) -> bool:
        async with aiosqlite.connect(self.db_path) as db:
            cur = await db.execute(
                "UPDATE pending_drafts SET status='rejected', reject_reason=?, decided_at=? "
                "WHERE id=? AND status IN ('pending','regenerating')",
                (reason, _now(), draft_id))
            await db.commit()
            return cur.rowcount == 1

    async def begin_revision(self, draft_id: int) -> bool:
        async with aiosqlite.connect(self.db_path) as db:
            cur = await db.execute(
                "UPDATE pending_drafts SET status='regenerating', "
                "revision_count=revision_count+1 WHERE id=? AND status='pending'",
                (draft_id,))
            await db.commit()
            return cur.rowcount == 1

    async def apply_revision(
        self,
        draft_id,
        new_draft,
        new_violations,
        *,
        bridge_hook: str | None = None,
        matched_cluster_id: int | None = None,
        matched_crosslink_id: int | None = None,
        twidgest_message_id: int | None = None,
        twidgest_post_url: str | None = None,
        twidgest_summary_1line: str | None = None,
        topic_fingerprint: str | None = None,
    ) -> None:
        async with aiosqlite.connect(self.db_path, timeout=8.0) as db:
            await db.execute("PRAGMA busy_timeout=5000")
            if bridge_hook is not None:
                await db.execute(
                    "UPDATE pending_drafts SET draft=?, violations_json=?, bridge_hook=?, "
                    "matched_cluster_id=COALESCE(?, matched_cluster_id), "
                    "matched_crosslink_id=COALESCE(?, matched_crosslink_id), "
                    "twidgest_message_id=COALESCE(?, twidgest_message_id), "
                    "twidgest_post_url=COALESCE(?, twidgest_post_url), "
                    "twidgest_summary_1line=COALESCE(?, twidgest_summary_1line), "
                    "topic_fingerprint=COALESCE(?, topic_fingerprint), "
                    "status='pending' WHERE id=?",
                    (
                        new_draft,
                        json.dumps(new_violations, ensure_ascii=False),
                        bridge_hook,
                        matched_cluster_id,
                        matched_crosslink_id,
                        twidgest_message_id,
                        twidgest_post_url,
                        twidgest_summary_1line,
                        topic_fingerprint,
                        draft_id,
                    ),
                )
            else:
                await db.execute(
                    "UPDATE pending_drafts SET draft=?, violations_json=?, status='pending' "
                    "WHERE id=?",
                    (new_draft, json.dumps(new_violations, ensure_ascii=False), draft_id),
                )
            await db.commit()

    async def get_setting(self, key: str, default: str | None = None) -> str | None:
        async with aiosqlite.connect(self.db_path) as db:
            row = await (await db.execute(
                "SELECT value FROM settings WHERE key=?", (key,))).fetchone()
        return row[0] if row else default

    async def set_setting(self, key: str, value: str) -> None:
        async with aiosqlite.connect(self.db_path) as db:
            await db.execute(
                "INSERT OR REPLACE INTO settings(key, value) VALUES(?, ?)", (key, value))
            await db.commit()

    async def seen_tweet(self, channel_id: int, tweet_id: str) -> bool:
        async with aiosqlite.connect(self.db_path) as db:
            row = await (await db.execute(
                "SELECT 1 FROM pending_drafts WHERE channel_id=? AND tweet_id=? LIMIT 1",
                (channel_id, tweet_id))).fetchone()
        return row is not None

    async def set_channel_enabled(self, channel_id: int, enabled: bool) -> None:
        async with aiosqlite.connect(self.db_path) as db:
            await db.execute(
                "INSERT OR REPLACE INTO channel_flags(channel_id, enabled) VALUES(?, ?)",
                (channel_id, 1 if enabled else 0))
            await db.commit()

    async def disabled_channels(self) -> set[int]:
        async with aiosqlite.connect(self.db_path) as db:
            rows = await (await db.execute(
                "SELECT channel_id FROM channel_flags WHERE enabled=0")).fetchall()
        return {r[0] for r in rows}

    async def published_tweets(self, channel_id: int) -> set[str]:
        """tweet_id уже опубликованных разборов канала — для фильтра /essay."""
        async with aiosqlite.connect(self.db_path) as db:
            rows = await (await db.execute(
                "SELECT tweet_id FROM pending_drafts "
                "WHERE channel_id=? AND status='published'", (channel_id,))).fetchall()
        return {r[0] for r in rows}

    # ---------------------------------------------------------------- tenant-слой
    # Допуск к Essayist Pro (entitlement). Управляет суперадмин; позже — биллинг.

    async def user_enabled(self, user_id: int) -> bool:
        """Допущен И срок не истёк. expires_at IS NULL = бессрочно."""
        async with aiosqlite.connect(self.db_path) as db:
            row = await (await db.execute(
                "SELECT enabled, expires_at FROM essayist_users WHERE user_id=?",
                (user_id,))).fetchone()
        if not row or not row[0]:
            return False
        return _not_expired(row[1])

    # ------------------------------------------------ квоты и триал (этап D)
    # plan: 'trial' (7д/20), 'paid' (30д/30), 'manual' (выдан руками: без квоты).
    PLAN_QUOTA = {"trial": 20, "paid": 20}

    async def ensure_trial(self, user_id: int, days: int = 7) -> bool:
        """Авто-триал при первом контакте. True — триал только что выдан.

        Сам факт строки в essayist_users = триал уже использован: повторный
        триал после истечения НЕ выдаётся (вернёт False, ничего не меняя).
        """
        async with aiosqlite.connect(self.db_path) as db:
            cur = await db.execute(
                "INSERT INTO essayist_users(user_id, enabled, note, granted_at, "
                "expires_at, plan, essays_used) "
                "VALUES(?,1,'auto-trial',?,?,'trial',0) "
                "ON CONFLICT(user_id) DO NOTHING",
                (user_id, _now(), _now_plus_days(days)))
            await db.commit()
            return cur.rowcount > 0

    async def quota_state(self, user_id: int) -> tuple[str, int, int, str | None]:
        """(plan, used, quota, expires_at). quota=-1 — безлимит (manual/нет строки)."""
        async with aiosqlite.connect(self.db_path) as db:
            row = await (await db.execute(
                "SELECT plan, essays_used, expires_at FROM essayist_users "
                "WHERE user_id=?", (user_id,))).fetchone()
        if not row:
            return ("none", 0, -1, None)
        plan = row[0] or "manual"
        quota = self.PLAN_QUOTA.get(plan, -1)
        return (plan, int(row[1] or 0), quota, row[2])

    async def consume_essay(self, user_id: int) -> tuple[bool, int, int]:
        """Атомарно списывает 1 разбор. (ok, used_after, quota).

        manual-план (выдан руками) — без квоты, всегда ok. Превышение —
        (False, used, quota), счётчик не растёт.
        """
        async with aiosqlite.connect(self.db_path) as db:
            row = await (await db.execute(
                "SELECT plan, essays_used FROM essayist_users WHERE user_id=?",
                (user_id,))).fetchone()
            if not row:
                return (False, 0, 0)
            plan = row[0] or "manual"
            quota = self.PLAN_QUOTA.get(plan, -1)
            if quota < 0:
                return (True, int(row[1] or 0), -1)
            cur = await db.execute(
                "UPDATE essayist_users SET essays_used = essays_used + 1 "
                "WHERE user_id=? AND essays_used < ?", (user_id, quota))
            await db.commit()
            if cur.rowcount == 0:
                return (False, int(row[1] or 0), quota)
            return (True, int(row[1] or 0) + 1, quota)

    # ------------------------------------------------ себестоимость (учёт)
    async def record_cost(self, channel_id: int, user_id: int, ok: bool,
                          searches: int, tokens_in: int, tokens_out: int,
                          cost_usd: float = 0.0, *, kind: str = "essay",
                          chars: int = 0) -> None:
        """Одна строка на каждую генерацию (включая неудачные и video_tts)."""
        async with aiosqlite.connect(self.db_path, timeout=8.0) as db:
            await db.execute("PRAGMA busy_timeout=5000")
            await db.execute(
                "INSERT INTO essay_costs(channel_id, user_id, ok, searches, "
                "tokens_in, tokens_out, cost_usd, kind, chars, created_at) "
                "VALUES(?,?,?,?,?,?,?,?,?,?)",
                (int(channel_id or 0), int(user_id), 1 if ok else 0,
                 int(searches or 0), int(tokens_in or 0), int(tokens_out or 0),
                 float(cost_usd or 0.0), str(kind or "essay"), int(chars or 0), _now()))
            await db.commit()

    async def costs_since(self, since_iso: str) -> list[dict]:
        """Агрегат по каналам для эссе (`kind='essay'`) с момента since.
        Для старых строк (до миграции cost_usd, где cost_usd == 0) сохраняет legacy_*."""
        async with aiosqlite.connect(self.db_path, timeout=8.0) as db:
            await db.execute("PRAGMA busy_timeout=5000")
            db.row_factory = aiosqlite.Row
            rows = await (await db.execute(
                "SELECT channel_id, COUNT(*) AS runs, SUM(ok) AS ok_runs, "
                "SUM(searches) AS searches, SUM(tokens_in) AS tin, "
                "SUM(tokens_out) AS tout, "
                "SUM(COALESCE(cost_usd, 0.0)) AS cost_usd, "
                "SUM(CASE WHEN COALESCE(cost_usd, 0.0) > 0 THEN cost_usd ELSE 0.0 END) AS tracked_usd, "
                "SUM(CASE WHEN COALESCE(cost_usd, 0.0) <= 0 THEN searches ELSE 0 END) AS legacy_searches, "
                "SUM(CASE WHEN COALESCE(cost_usd, 0.0) <= 0 THEN tokens_in ELSE 0 END) AS legacy_tin, "
                "SUM(CASE WHEN COALESCE(cost_usd, 0.0) <= 0 THEN tokens_out ELSE 0 END) AS legacy_tout, "
                "SUM(CASE WHEN COALESCE(cost_usd, 0.0) <= 0 "
                "AND (tokens_in > 0 OR tokens_out > 0 OR searches > 0) THEN 1 ELSE 0 END) AS legacy_runs "
                "FROM essay_costs "
                "WHERE created_at >= ? AND COALESCE(kind, 'essay') = 'essay' "
                "GROUP BY channel_id ORDER BY runs DESC",
                (since_iso,))).fetchall()
        return [dict(r) for r in rows]

    async def video_costs_since(self, since_iso: str) -> dict:
        """Агрегат расходов на видео (`video_tts` + `video_flux` + `video_search`) с момента since."""
        async with aiosqlite.connect(self.db_path, timeout=8.0) as db:
            await db.execute("PRAGMA busy_timeout=5000")
            db.row_factory = aiosqlite.Row
            row = await (await db.execute(
                "SELECT "
                "COALESCE(SUM(CASE WHEN kind = 'video_tts' THEN 1 ELSE 0 END), 0) AS runs, "
                "COALESCE(SUM(CASE WHEN kind = 'video_tts' THEN ok ELSE 0 END), 0) AS ok_runs, "
                "COALESCE(SUM(CASE WHEN kind = 'video_tts' THEN chars ELSE 0 END), 0) AS chars, "
                "COALESCE(SUM(CASE WHEN kind = 'video_tts' THEN COALESCE(cost_usd, 0.0) ELSE 0.0 END), 0.0) AS cost_usd, "
                "COALESCE(SUM(CASE WHEN kind = 'video_flux' THEN 1 ELSE 0 END), 0) AS flux_runs, "
                "COALESCE(SUM(CASE WHEN kind = 'video_flux' THEN ok ELSE 0 END), 0) AS flux_ok_runs, "
                "COALESCE(SUM(CASE WHEN kind = 'video_flux' THEN COALESCE(cost_usd, 0.0) ELSE 0.0 END), 0.0) AS flux_usd, "
                "COALESCE(SUM(CASE WHEN kind = 'video_search' THEN 1 ELSE 0 END), 0) AS search_runs, "
                "COALESCE(SUM(CASE WHEN kind = 'video_search' THEN ok ELSE 0 END), 0) AS search_ok_runs, "
                "COALESCE(SUM(CASE WHEN kind = 'video_search' THEN COALESCE(cost_usd, 0.0) ELSE 0.0 END), 0.0) AS search_usd, "
                "COALESCE(SUM(COALESCE(cost_usd, 0.0)), 0.0) AS total_cost_usd "
                "FROM essay_costs "
                "WHERE created_at >= ? AND kind IN ('video_tts', 'video_flux', 'video_search')",
                (since_iso,))).fetchone()
        return dict(row) if row else {
            "runs": 0, "ok_runs": 0, "chars": 0, "cost_usd": 0.0,
            "flux_runs": 0, "flux_ok_runs": 0, "flux_usd": 0.0,
            "search_runs": 0, "search_ok_runs": 0, "search_usd": 0.0,
            "total_cost_usd": 0.0,
        }

    async def refund_essay(self, user_id: int) -> None:
        """Возврат списания (генерация не удалась). Безопасно для любых планов."""
        async with aiosqlite.connect(self.db_path) as db:
            await db.execute(
                "UPDATE essayist_users SET essays_used = MAX(essays_used - 1, 0) "
                "WHERE user_id=?", (user_id,))
            await db.commit()

    async def activate_paid(self, user_id: int, days: int = 30) -> str:
        """Оплата: +days от конца текущего срока (или от now), квота 30, счётчик 0."""
        async with aiosqlite.connect(self.db_path) as db:
            row = await (await db.execute(
                "SELECT expires_at FROM essayist_users WHERE user_id=?",
                (user_id,))).fetchone()
        base = datetime.now(timezone.utc)
        if row and row[0]:
            try:
                cur_exp = datetime.fromisoformat(row[0])
                if cur_exp.tzinfo is None:
                    cur_exp = cur_exp.replace(tzinfo=timezone.utc)
                base = max(base, cur_exp)
            except ValueError:
                pass
        new_exp = (base + timedelta(days=days)).isoformat()
        async with aiosqlite.connect(self.db_path) as db:
            await db.execute(
                "INSERT INTO essayist_users(user_id, enabled, note, granted_at, "
                "expires_at, plan, essays_used) VALUES(?,1,'paid',?,?,'paid',0) "
                "ON CONFLICT(user_id) DO UPDATE SET enabled=1, plan='paid', "
                "essays_used=0, expires_at=?, note='paid'",
                (user_id, _now(), new_exp, new_exp))
            await db.commit()
        return new_exp

    async def set_user_enabled(self, user_id: int, enabled: bool, note: str | None = None,
                               days: int | None = None) -> None:
        """Выдать/снять допуск. days=N → срок now+N; days=None → бессрочно (expires_at NULL).
        При снятии (enabled=False) срок обнуляется."""
        expires = _now_plus_days(days) if (enabled and days is not None) else None
        async with aiosqlite.connect(self.db_path) as db:
            await db.execute(
                "INSERT INTO essayist_users(user_id, enabled, note, granted_at, expires_at) "
                "VALUES(?,?,?,?,?) "
                "ON CONFLICT(user_id) DO UPDATE SET enabled=excluded.enabled, "
                "note=excluded.note, expires_at=excluded.expires_at",
                (user_id, 1 if enabled else 0, note, _now(), expires))
            await db.commit()

    async def list_entitled(self) -> list[dict]:
        async with aiosqlite.connect(self.db_path) as db:
            db.row_factory = aiosqlite.Row
            rows = await (await db.execute(
                "SELECT user_id, enabled, note, granted_at, expires_at FROM essayist_users "
                "ORDER BY user_id")).fetchall()
        return [dict(r) for r in rows]

    async def get_entitlement(self, user_id: int) -> dict | None:
        async with aiosqlite.connect(self.db_path) as db:
            db.row_factory = aiosqlite.Row
            row = await (await db.execute(
                "SELECT user_id, enabled, note, granted_at, expires_at FROM essayist_users "
                "WHERE user_id=?", (user_id,))).fetchone()
        return dict(row) if row else None

    # Реестр /start: кому бот может писать первым (Telegram запрещает иначе).

    async def mark_started(self, user_id: int) -> None:
        async with aiosqlite.connect(self.db_path) as db:
            await db.execute(
                "INSERT OR IGNORE INTO bot_users(user_id, started_at) VALUES(?, ?)",
                (user_id, _now()))
            await db.commit()

    async def is_started(self, user_id: int) -> bool:
        async with aiosqlite.connect(self.db_path) as db:
            row = await (await db.execute(
                "SELECT 1 FROM bot_users WHERE user_id=?", (user_id,))).fetchone()
        return row is not None

    # Per-channel конфиг автоподбора (заменяет глобальные settings/channel_flags).

    async def _ensure_cfg(self, db, channel_id: int, user_id: int) -> None:
        await db.execute(
            "INSERT OR IGNORE INTO essay_config(channel_id, user_id) VALUES(?, ?)",
            (channel_id, user_id))

    async def get_essay_config(self, channel_id: int) -> dict | None:
        async with aiosqlite.connect(self.db_path) as db:
            db.row_factory = aiosqlite.Row
            row = await (await db.execute(
                "SELECT * FROM essay_config WHERE channel_id=?", (channel_id,))).fetchone()
        return dict(row) if row else None

    async def set_essay_enabled(self, channel_id: int, user_id: int, enabled: bool) -> None:
        async with aiosqlite.connect(self.db_path) as db:
            await self._ensure_cfg(db, channel_id, user_id)
            await db.execute("UPDATE essay_config SET enabled=?, user_id=? WHERE channel_id=?",
                             (1 if enabled else 0, user_id, channel_id))
            await db.commit()

    async def set_essay_frequency(self, channel_id: int, user_id: int, hours: int) -> None:
        async with aiosqlite.connect(self.db_path) as db:
            await self._ensure_cfg(db, channel_id, user_id)
            await db.execute("UPDATE essay_config SET frequency_hours=? WHERE channel_id=?",
                             (hours, channel_id))
            await db.commit()

    async def set_essay_mode(self, channel_id: int, user_id: int, mode: str) -> None:
        async with aiosqlite.connect(self.db_path) as db:
            await self._ensure_cfg(db, channel_id, user_id)
            await db.execute("UPDATE essay_config SET mode=? WHERE channel_id=?",
                             (mode, channel_id))
            await db.commit()

    async def touch_essay_run(self, channel_id: int) -> None:
        async with aiosqlite.connect(self.db_path) as db:
            await db.execute("UPDATE essay_config SET last_run_at=? WHERE channel_id=?",
                             (_now(), channel_id))
            await db.commit()

    async def set_essay_error(self, channel_id: int, error: str | None) -> None:
        """Отметка последней ошибки доставки (None — очистить). Для /timer-диагностики."""
        async with aiosqlite.connect(self.db_path) as db:
            await db.execute("UPDATE essay_config SET last_error=? WHERE channel_id=?",
                             (error, channel_id))
            await db.commit()

    async def enabled_essay_channels(self) -> list[dict]:
        """Каналы с включённым автоподбором — для таймера (с владельцем и расписанием)."""
        async with aiosqlite.connect(self.db_path) as db:
            db.row_factory = aiosqlite.Row
            rows = await (await db.execute(
                "SELECT channel_id, user_id, frequency_hours, mode, last_run_at "
                "FROM essay_config WHERE enabled=1")).fetchall()
        return [dict(r) for r in rows]

    # Пропущенные темы автоподбора (напр. непоисковые мемы) — чтобы таймер
    # не возвращался к ним в следующих тиках.

    async def mark_skipped(self, channel_id: int, tweet_id: str, reason: str) -> None:
        async with aiosqlite.connect(self.db_path) as db:
            await db.execute(
                "INSERT OR IGNORE INTO skipped_topics(channel_id, tweet_id, reason, ts) "
                "VALUES(?,?,?,?)", (channel_id, tweet_id, reason, _now()))
            await db.commit()

    async def is_skipped(self, channel_id: int, tweet_id: str) -> bool:
        async with aiosqlite.connect(self.db_path) as db:
            row = await (await db.execute(
                "SELECT 1 FROM skipped_topics WHERE channel_id=? AND tweet_id=? LIMIT 1",
                (channel_id, tweet_id))).fetchone()
        return row is not None

    # ------------------------------------------------ Canvas v2 video_jobs
    @staticmethod
    def _row_to_video_job(row: aiosqlite.Row) -> VideoJob:
        d = dict(row)
        return VideoJob(
            id=int(d["id"]),
            user_id=int(d["user_id"]),
            source_msg_id=d.get("source_msg_id"),
            channel_id=d.get("channel_id"),
            source_text=str(d.get("source_text") or ""),
            media_json=str(d.get("media_json") or "[]"),
            state=str(d.get("state") or "choose_format"),
            script_json=str(d.get("script_json") or ""),
            work_dir=str(d.get("work_dir") or ""),
            tts_path=str(d.get("tts_path") or ""),
            align_path=str(d.get("align_path") or ""),
            sheet_path=str(d.get("sheet_path") or ""),
            mp4_path=str(d.get("mp4_path") or ""),
            cost_usd=float(d.get("cost_usd") or 0.0),
            unit_name=str(d.get("unit_name") or ""),
            error_text=str(d.get("error_text") or ""),
            created_at=str(d.get("created_at") or ""),
            updated_at=str(d.get("updated_at") or ""),
            card_msg_id=d.get("card_msg_id"),
            attempt=int(d.get("attempt") or 0),
            result_path=str(d.get("result_path") or ""),
            job_overrides_json=str(d.get("job_overrides_json") or "{}"),
            preview_mp3_path=str(d.get("preview_mp3_path") or ""),
            scene_source=str(d.get("scene_source") or ""),
            tts_model=str(d.get("tts_model") or "eleven_multilingual_v2"),
            lang=("en" if str(d.get("lang") or "ru").strip().lower() == "en" else "ru"),
            theme=(str(d.get("theme") or "dark").strip().lower() if str(d.get("theme") or "dark").strip().lower() in _ALLOWED_VIDEO_THEMES else "dark"),
            prompt_version=str(d.get("prompt_version") or ""),
        )

    async def create_video_job(
        self,
        *,
        user_id: int,
        source_text: str,
        source_msg_id: int | None = None,
        channel_id: int | None = None,
        media_paths: list[str] | None = None,
        state: str = "choose_format",
        work_dir: str = "",
        tts_model: str = "eleven_multilingual_v2",
        lang: str = "ru",
        theme: str = "dark",
        prompt_version: str = "",
    ) -> int:
        now = _now()
        lang_norm = "en" if str(lang or "ru").strip().lower() == "en" else "ru"
        theme_norm = str(theme or "dark").strip().lower() if str(theme or "dark").strip().lower() in _ALLOWED_VIDEO_THEMES else "dark"
        pver_norm = str(prompt_version or "").strip()[:64]
        media_json = json.dumps(list(media_paths or []), ensure_ascii=False)
        async with aiosqlite.connect(self.db_path, timeout=8.0) as db:
            await db.execute("PRAGMA busy_timeout=5000")
            cur = await db.execute(
                "INSERT INTO video_jobs("
                "user_id, source_msg_id, channel_id, source_text, media_json, "
                "state, work_dir, tts_model, lang, theme, prompt_version, created_at, updated_at"
                ") VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?)",
                (int(user_id), source_msg_id, channel_id, source_text or "",
                 media_json, state, work_dir, tts_model, lang_norm, theme_norm, pver_norm, now, now),
            )
            await db.commit()
            return int(cur.lastrowid)

    async def get_video_job(self, job_id: int) -> VideoJob | None:
        async with aiosqlite.connect(self.db_path, timeout=8.0) as db:
            await db.execute("PRAGMA busy_timeout=5000")
            db.row_factory = aiosqlite.Row
            row = await (await db.execute(
                "SELECT * FROM video_jobs WHERE id=?", (int(job_id),)
            )).fetchone()
        return self._row_to_video_job(row) if row else None

    async def get_video_job_by_card_msg(self, user_id: int, card_msg_id: int) -> VideoJob | None:
        async with aiosqlite.connect(self.db_path, timeout=8.0) as db:
            await db.execute("PRAGMA busy_timeout=5000")
            db.row_factory = aiosqlite.Row
            row = await (await db.execute(
                "SELECT * FROM video_jobs WHERE user_id=? AND card_msg_id=? "
                "ORDER BY id DESC LIMIT 1",
                (int(user_id), int(card_msg_id)),
            )).fetchone()
        return self._row_to_video_job(row) if row else None

    async def get_latest_active_video_job(
        self, user_id: int, *, max_age_minutes: int = 30
    ) -> VideoJob | None:
        cutoff = (datetime.now(timezone.utc) - timedelta(minutes=max_age_minutes)).isoformat()
        placeholders = ",".join("?" for _ in VIDEO_EDITABLE_STATES)
        async with aiosqlite.connect(self.db_path, timeout=8.0) as db:
            await db.execute("PRAGMA busy_timeout=5000")
            db.row_factory = aiosqlite.Row
            row = await (await db.execute(
                f"SELECT * FROM video_jobs "
                f"WHERE user_id=? AND state IN ({placeholders}) AND updated_at >= ? "
                f"ORDER BY updated_at DESC, id DESC LIMIT 1",
                (int(user_id), *VIDEO_EDITABLE_STATES, cutoff),
            )).fetchone()
        return self._row_to_video_job(row) if row else None

    async def list_busy_video_jobs(self) -> list[VideoJob]:
        placeholders = ",".join("?" for _ in VIDEO_BUSY_STATES)
        async with aiosqlite.connect(self.db_path, timeout=8.0) as db:
            await db.execute("PRAGMA busy_timeout=5000")
            db.row_factory = aiosqlite.Row
            rows = await (await db.execute(
                f"SELECT * FROM video_jobs WHERE state IN ({placeholders}) ORDER BY id ASC",
                VIDEO_BUSY_STATES,
            )).fetchall()
        return [self._row_to_video_job(r) for r in rows]

    async def claim_video_job_transition(
        self,
        job_id: int,
        allowed_from: tuple[str, ...] | list[str],
        new_state: str,
        *,
        check_global_busy: bool = True,
        unit_name: str = "",
        result_path: str = "",
        bump_attempt: bool = True,
    ) -> tuple[bool, int, str]:
        """Атомарный переход `state` под `BEGIN IMMEDIATE` (защита от двойного клика и OOM-гонок).

        Возвращает `(claimed, new_attempt, reason)` где `reason` in `('ok', 'not_found',
        'bad_state:<cur>', 'busy:<other_id>')`.
        """
        async with aiosqlite.connect(self.db_path, timeout=8.0, isolation_level=None) as db:
            await db.execute("PRAGMA busy_timeout=5000")
            await db.execute("BEGIN IMMEDIATE")
            try:
                cur_row = await (await db.execute(
                    "SELECT state, attempt FROM video_jobs WHERE id=?", (int(job_id),)
                )).fetchone()
                if not cur_row:
                    await db.execute("ROLLBACK")
                    return False, 0, "not_found"
                cur_state, cur_att = str(cur_row[0]), int(cur_row[1] or 0)
                if cur_state not in allowed_from:
                    await db.execute("ROLLBACK")
                    return False, cur_att, f"bad_state:{cur_state}"
                if check_global_busy:
                    ph = ",".join("?" for _ in VIDEO_BUSY_STATES)
                    busy_row = await (await db.execute(
                        f"SELECT id FROM video_jobs WHERE state IN ({ph}) AND id != ? LIMIT 1",
                        (*VIDEO_BUSY_STATES, int(job_id)),
                    )).fetchone()
                    if busy_row:
                        await db.execute("ROLLBACK")
                        return False, cur_att, f"busy:{busy_row[0]}"
                next_att = cur_att + 1 if bump_attempt else cur_att
                await db.execute(
                    "UPDATE video_jobs SET state=?, attempt=?, unit_name=?, result_path=?, "
                    "error_text='', updated_at=? WHERE id=? AND state=?",
                    (new_state, next_att, unit_name, result_path, _now(), int(job_id), cur_state),
                )
                await db.execute("COMMIT")
                return True, next_att, "ok"
            except Exception:
                await db.execute("ROLLBACK")
                raise

    async def update_video_job(self, job_id: int, **fields) -> None:
        if not fields:
            return
        bad = set(fields.keys()) - _VIDEO_JOB_UPDATABLE_COLS
        if bad:
            raise ValueError(f"Non-updatable video_jobs columns: {sorted(bad)}")
        cols = list(fields.keys())
        sets = ", ".join(f"{c}=?" for c in cols) + ", updated_at=?"
        vals = [fields[c] for c in cols] + [_now(), int(job_id)]
        async with aiosqlite.connect(self.db_path, timeout=8.0) as db:
            await db.execute("PRAGMA busy_timeout=5000")
            await db.execute(f"UPDATE video_jobs SET {sets} WHERE id=?", vals)
            await db.commit()

    async def update_video_job_if_state(
        self,
        job_id: int,
        allowed_states: tuple[str, ...] | list[str],
        **fields,
    ) -> bool:
        """CAS-обновление: применяет поля только если `state IN allowed_states` (защита от cancel-гонки)."""
        if not fields or not allowed_states:
            return False
        bad = set(fields.keys()) - _VIDEO_JOB_UPDATABLE_COLS
        if bad:
            raise ValueError(f"Non-updatable video_jobs columns: {sorted(bad)}")
        cols = list(fields.keys())
        sets = ", ".join(f"{c}=?" for c in cols) + ", updated_at=?"
        ph = ",".join("?" for _ in allowed_states)
        vals = [fields[c] for c in cols] + [_now(), int(job_id), *allowed_states]
        async with aiosqlite.connect(self.db_path, timeout=8.0) as db:
            await db.execute("PRAGMA busy_timeout=5000")
            cur = await db.execute(
                f"UPDATE video_jobs SET {sets} WHERE id=? AND state IN ({ph})",
                vals,
            )
            await db.commit()
            return cur.rowcount > 0

    async def add_video_job_cost(self, job_id: int, delta_usd: float) -> None:
        if not delta_usd:
            return
        async with aiosqlite.connect(self.db_path, timeout=8.0) as db:
            await db.execute("PRAGMA busy_timeout=5000")
            await db.execute(
                "UPDATE video_jobs SET cost_usd = COALESCE(cost_usd, 0.0) + ?, updated_at=? WHERE id=?",
                (float(delta_usd), _now(), int(job_id)),
            )
            await db.commit()

    # ------------------------------------------------ Допуски тестировщиков видео (@username / user_id)
    @staticmethod
    def _norm_tester_target(target: str | int) -> tuple[str, str, int | None]:
        raw = str(target or "").strip()
        if raw.lstrip("-").isdigit():
            uid = int(raw)
            return f"id:{uid}", "", uid
        uname = raw.lstrip("@").strip().lower()
        return f"u:{uname}", uname, None

    async def seed_default_video_testers(self, usernames: list[str] | tuple[str, ...], note: str = "video-tester") -> None:
        now = _now()
        async with aiosqlite.connect(self.db_path, timeout=8.0) as db:
            await db.execute("PRAGMA busy_timeout=5000")
            for u in usernames:
                key, uname, _ = self._norm_tester_target(u)
                if not uname:
                    continue
                await db.execute(
                    "INSERT OR IGNORE INTO video_testers(key, username, user_id, enabled, note, granted_at) "
                    "VALUES(?, ?, NULL, 1, ?, ?)",
                    (key, uname, note, now),
                )
            await db.commit()

    async def set_video_tester(self, target: str | int, enabled: bool, note: str | None = None) -> dict:
        key, uname, uid = self._norm_tester_target(target)
        if not uname and uid is None:
            raise ValueError("Пустой username/user_id")
        now = _now()
        async with aiosqlite.connect(self.db_path, timeout=8.0) as db:
            await db.execute("PRAGMA busy_timeout=5000")
            if not enabled and uid is not None:
                # Если отзывают по user_id — выключаем и запись с привязанным username без дубля
                cur = await db.execute("UPDATE video_testers SET enabled=0 WHERE user_id=? OR key=?", (uid, key))
                if cur.rowcount > 0:
                    await db.commit()
                    return {"key": key, "username": uname, "user_id": uid, "enabled": enabled}
            await db.execute(
                "INSERT INTO video_testers(key, username, user_id, enabled, note, granted_at) "
                "VALUES(?, ?, ?, ?, ?, ?) "
                "ON CONFLICT(key) DO UPDATE SET enabled=excluded.enabled, "
                "note=COALESCE(excluded.note, video_testers.note), "
                "user_id=COALESCE(excluded.user_id, video_testers.user_id)",
                (key, uname, uid, 1 if enabled else 0, note, now),
            )
            await db.commit()
        return {"key": key, "username": uname, "user_id": uid, "enabled": enabled}

    async def bind_video_tester_uid(self, username: str, user_id: int) -> None:
        uname = str(username or "").lstrip("@").strip().lower()
        if not uname or not user_id:
            return
        async with aiosqlite.connect(self.db_path, timeout=8.0) as db:
            await db.execute("PRAGMA busy_timeout=5000")
            await db.execute(
                "UPDATE video_testers SET user_id=? WHERE key=? AND (user_id IS NULL OR user_id != ?)",
                (int(user_id), f"u:{uname}", int(user_id)),
            )
            await db.commit()

    async def list_video_testers(self) -> list[dict]:
        async with aiosqlite.connect(self.db_path, timeout=8.0) as db:
            await db.execute("PRAGMA busy_timeout=5000")
            db.row_factory = aiosqlite.Row
            rows = await (await db.execute(
                "SELECT key, username, user_id, enabled, note, granted_at FROM video_testers ORDER BY granted_at ASC"
            )).fetchall()
        return [dict(r) for r in rows]

    async def get_video_user_prefs(self, user_id: int) -> dict:
        """Возвращает липкие настройки пользователя (`preferred_voice`, `preferred_scenes`, `username`)."""
        uid = int(user_id)
        async with aiosqlite.connect(self.db_path, timeout=8.0) as db:
            await db.execute("PRAGMA busy_timeout=5000")
            db.row_factory = aiosqlite.Row
            row = await (
                await db.execute(
                    "SELECT user_id, username, preferred_voice, preferred_scenes, updated_at "
                    "FROM video_user_prefs WHERE user_id=?",
                    (uid,),
                )
            ).fetchone()
            t_row = await (
                await db.execute(
                    "SELECT username FROM video_testers WHERE user_id=? AND username != '' "
                    "ORDER BY enabled DESC, granted_at DESC LIMIT 1",
                    (uid,),
                )
            ).fetchone()
        tester_uname = str(t_row["username"] if t_row else "").lstrip("@").strip().lower()
        if row is None:
            return {
                "user_id": uid,
                "username": tester_uname,
                "preferred_voice": "",
                "preferred_scenes": 0,
                "updated_at": "",
            }
        pref_uname = str(row["username"] or "").lstrip("@").strip().lower() or tester_uname
        return {
            "user_id": uid,
            "username": pref_uname,
            "preferred_voice": str(row["preferred_voice"] or "").strip().lower(),
            "preferred_scenes": int(row["preferred_scenes"] or 0),
            "updated_at": str(row["updated_at"] or ""),
        }

    async def set_video_user_prefs(
        self,
        user_id: int,
        *,
        preferred_voice: str | None = None,
        preferred_scenes: int | None = None,
        username: str | None = None,
    ) -> dict:
        """Сохраняет выбранный пользователем голос (`author_male`/`sister_female`) и/или формат длины (`4`/`6`)."""
        uid = int(user_id)
        cur = await self.get_video_user_prefs(uid)
        new_voice = (
            str(preferred_voice).strip().lower()
            if preferred_voice is not None
            else str(cur.get("preferred_voice") or "")
        )
        if new_voice not in ("", "author_male", "sister_female"):
            new_voice = str(cur.get("preferred_voice") or "")
        new_scenes = (
            int(preferred_scenes)
            if preferred_scenes is not None
            else int(cur.get("preferred_scenes") or 0)
        )
        if new_scenes not in (0, 4, 6):
            new_scenes = int(cur.get("preferred_scenes") or 0)
        clean_uname = str(username or "").lstrip("@").strip().lower() or str(cur.get("username") or "")
        now = _now()
        async with aiosqlite.connect(self.db_path, timeout=8.0) as db:
            await db.execute("PRAGMA busy_timeout=5000")
            await db.execute(
                "INSERT INTO video_user_prefs(user_id, username, preferred_voice, preferred_scenes, updated_at) "
                "VALUES(?, ?, ?, ?, ?) "
                "ON CONFLICT(user_id) DO UPDATE SET "
                "username=CASE WHEN excluded.username != '' THEN excluded.username ELSE video_user_prefs.username END, "
                "preferred_voice=excluded.preferred_voice, "
                "preferred_scenes=excluded.preferred_scenes, "
                "updated_at=excluded.updated_at",
                (uid, clean_uname, new_voice, new_scenes, now),
            )
            await db.commit()
        return {
            "user_id": uid,
            "username": clean_uname,
            "preferred_voice": new_voice,
            "preferred_scenes": new_scenes,
            "updated_at": now,
        }

    async def get_tester_daily_usage(
        self,
        user_id: int,
        *,
        day_prefix: str | None = None,
        exclude_job_id: int | None = None,
    ) -> dict[str, int | str]:
        """Считает дневной расход внешнего тестера за UTC-сутки (`videos_used`, `scenes_used`)."""
        if day_prefix:
            day_dt = datetime.strptime(str(day_prefix).strip()[:10], "%Y-%m-%d").replace(tzinfo=timezone.utc)
        else:
            day_dt = datetime.now(timezone.utc)
        day_s = day_dt.strftime("%Y-%m-%d")
        next_day_s = (day_dt + timedelta(days=1)).strftime("%Y-%m-%d")
        since_ts = f"{day_s} 00:00:00"
        until_ts = f"{next_day_s} 00:00:00"

        excl_clause = " AND id != ?" if exclude_job_id is not None else ""
        v_params: tuple = (
            (int(user_id), since_ts, until_ts, int(exclude_job_id))
            if exclude_job_id is not None
            else (int(user_id), since_ts, until_ts)
        )
        async with aiosqlite.connect(self.db_path, timeout=8.0) as db:
            await db.execute("PRAGMA busy_timeout=5000")
            v_row = await (await db.execute(
                "SELECT COUNT(*) FROM video_jobs "
                "WHERE user_id=? AND created_at >= ? AND created_at < ?"
                + excl_clause +
                " AND ("
                "state NOT IN ('choose_format', 'choose_lang', 'choose_length', 'choose_essay_channel', 'routed_essay', 'cancelled') "
                "OR COALESCE(cost_usd, 0.0) > 0 OR tts_path != '' OR mp4_path != ''"
                ")",
                v_params,
            )).fetchone()
            s_row = await (await db.execute(
                "SELECT COUNT(*) FROM essay_costs "
                "WHERE user_id=? AND kind='video_flux' "
                "AND (ok=1 OR COALESCE(cost_usd, 0.0) > 0) "
                "AND created_at >= ? AND created_at < ?",
                (int(user_id), since_ts, until_ts),
            )).fetchone()
            i2v_row = await (await db.execute(
                "SELECT COUNT(*) FROM essay_costs "
                "WHERE user_id=? AND kind='video_veo' "
                "AND (ok=1 OR COALESCE(cost_usd, 0.0) > 0) "
                "AND (COALESCE(cost_usd, 0.0) > 0 OR chars > 0) "
                "AND created_at >= ? AND created_at < ?",
                (int(user_id), since_ts, until_ts),
            )).fetchone()
            i2v_sec_row = await (await db.execute(
                "SELECT COALESCE(SUM("
                "CASE "
                "WHEN chars > 0 THEN chars "
                "WHEN COALESCE(cost_usd, 0.0) > 0 THEN CAST(ROUND(cost_usd / 0.08) AS INTEGER) "
                "ELSE 0 END"
                "), 0) FROM essay_costs "
                "WHERE user_id=? AND kind='video_veo' "
                "AND (ok=1 OR COALESCE(cost_usd, 0.0) > 0) "
                "AND created_at >= ? AND created_at < ?",
                (int(user_id), since_ts, until_ts),
            )).fetchone()
        return {
            "day": day_s,
            "videos_used": int(v_row[0] or 0) if v_row else 0,
            "scenes_used": int(s_row[0] or 0) if s_row else 0,
            "i2v_renders_used": int(i2v_row[0] or 0) if i2v_row else 0,
            "i2v_sec_used": int(i2v_sec_row[0] or 0) if i2v_sec_row else 0,
        }

    # ------------------------------------------------ WP9: Ручной трекер публикаций и метрик удержания
    async def upsert_video_publication(
        self,
        job_id: int,
        platform: str,
        *,
        url: str = "",
        views: int | None = None,
        avg_view_pct: float | None = None,
        completion_pct: float | None = None,
        hold_3s_pct: float | None = None,
        comments: int | None = None,
        script_profile: str | None = None,
        captions_mode: str | None = None,
        theme: str | None = None,
        format_tag: str | None = None,
        angle_label: str | None = None,
        hook_text: str | None = None,
        concept_line: str | None = None,
    ) -> dict:
        plat = str(platform or "").strip().lower()
        if not plat:
            raise ValueError("platform is required")
        now = _now()
        job = await self.get_video_job(job_id)
        ov = job.job_overrides() if job else {}
        sc = job.script_dict() if job else None
        cp = _extract_concept_passport_dict(sc)
        eff_profile = str(script_profile or ov.get("script_profile") or ov.get("__script_profile") or "hook_first").strip()
        eff_caps = str(captions_mode or ov.get("captions_mode") or ov.get("__captions_mode") or "karaoke").strip()
        eff_theme = str(theme or (job.theme if job else "") or "").strip()
        eff_fmt = str(format_tag if format_tag is not None else cp["format_tag"]).strip()[:32]
        eff_ang = str(angle_label if angle_label is not None else cp["angle_label"]).strip()[:36]
        eff_hook = str(hook_text if hook_text is not None else cp["hook_text"]).strip()[:120]
        eff_line = str(concept_line if concept_line is not None else cp["concept_line"]).strip()[:200]
        async with aiosqlite.connect(self.db_path, timeout=8.0) as db:
            await db.execute("PRAGMA busy_timeout=5000")
            await db.execute(
                "INSERT INTO video_publications("
                "job_id, platform, url, published_at, views, avg_view_pct, completion_pct, hold_3s_pct, comments, "
                "script_profile, captions_mode, theme, format_tag, angle_label, hook_text, concept_line, updated_at"
                ") VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?) "
                "ON CONFLICT(job_id, platform) DO UPDATE SET "
                "url=CASE WHEN excluded.url != '' THEN excluded.url ELSE video_publications.url END, "
                "views=COALESCE(?, video_publications.views), "
                "avg_view_pct=COALESCE(?, video_publications.avg_view_pct), "
                "completion_pct=COALESCE(?, video_publications.completion_pct), "
                "hold_3s_pct=COALESCE(?, video_publications.hold_3s_pct), "
                "comments=COALESCE(?, video_publications.comments), "
                "script_profile=excluded.script_profile, "
                "captions_mode=excluded.captions_mode, "
                "theme=CASE WHEN excluded.theme != '' THEN excluded.theme ELSE video_publications.theme END, "
                "format_tag=CASE WHEN excluded.format_tag != '' THEN excluded.format_tag ELSE video_publications.format_tag END, "
                "angle_label=CASE WHEN excluded.angle_label != '' THEN excluded.angle_label ELSE video_publications.angle_label END, "
                "hook_text=CASE WHEN excluded.hook_text != '' THEN excluded.hook_text ELSE video_publications.hook_text END, "
                "concept_line=CASE WHEN excluded.concept_line != '' THEN excluded.concept_line ELSE video_publications.concept_line END, "
                "updated_at=excluded.updated_at",
                (
                    int(job_id), plat, str(url or "").strip(), now,
                    int(views or 0), avg_view_pct, completion_pct, hold_3s_pct, int(comments or 0),
                    eff_profile, eff_caps, eff_theme, eff_fmt, eff_ang, eff_hook, eff_line, now,
                    views, avg_view_pct, completion_pct, hold_3s_pct, comments,
                ),
            )
            await db.commit()
            db.row_factory = aiosqlite.Row
            row = await (await db.execute(
                "SELECT * FROM video_publications WHERE job_id=? AND platform=?", (int(job_id), plat)
            )).fetchone()
        return dict(row) if row else {}

    async def analyze_video_publication_outliers(self, *, outlier_mult: float = 10.0) -> dict:
        """Считает медиану просмотров по каждой платформе, отмечает выбросы `>= 10×` (и `>= 3×`) и повторяющиеся форматы."""
        import statistics as _stats

        pubs = await self.list_video_publications(limit=200)
        by_plat: dict[str, list[int]] = {}
        for p in pubs:
            v = max(0, int(p.get("views") or 0))
            if v > 0:
                by_plat.setdefault(str(p.get("platform") or ""), []).append(v)
        medians: dict[str, float] = {
            plat: float(_stats.median(vals)) for plat, vals in by_plat.items() if vals
        }
        annotated: list[dict] = []
        format_hits: dict[str, dict] = {}
        for p in pubs:
            plat = str(p.get("platform") or "")
            med = medians.get(plat, 0.0)
            v = max(0, int(p.get("views") or 0))
            mult = round(v / med, 1) if med > 0 and v > 0 else 0.0
            is_10x = mult >= float(outlier_mult)
            is_3x = mult >= 3.0
            item = {**p, "platform_median": round(med, 1), "outlier_mult": mult, "is_10x": is_10x, "is_3x": is_3x}
            annotated.append(item)
            fmt = str(p.get("format_tag") or "").strip()
            if fmt:
                fh = format_hits.setdefault(fmt, {"format_tag": fmt, "n": 0, "hits_10x": 0, "hits_3x": 0, "max_mult": 0.0})
                fh["n"] += 1
                if is_10x:
                    fh["hits_10x"] += 1
                if is_3x:
                    fh["hits_3x"] += 1
                fh["max_mult"] = max(float(fh["max_mult"]), mult)
        proven_formats = [
            {**fh, "is_proven_10x": fh["hits_10x"] >= 2, "is_proven_3x": fh["hits_3x"] >= 2}
            for fh in sorted(format_hits.values(), key=lambda x: (x["hits_10x"], x["hits_3x"], x["max_mult"]), reverse=True)
            if fh["hits_10x"] >= 1 or fh["hits_3x"] >= 2
        ]
        return {
            "medians": medians,
            "publications": annotated,
            "proven_formats": proven_formats,
        }

    async def list_video_publications(self, limit: int = 30) -> list[dict]:
        async with aiosqlite.connect(self.db_path, timeout=8.0) as db:
            await db.execute("PRAGMA busy_timeout=5000")
            db.row_factory = aiosqlite.Row
            rows = await (await db.execute(
                "SELECT * FROM video_publications ORDER BY updated_at DESC LIMIT ?", (int(limit),)
            )).fetchall()
        return [dict(r) for r in rows]

    async def summarize_video_publications_by_profile(self) -> list[dict]:
        async with aiosqlite.connect(self.db_path, timeout=8.0) as db:
            await db.execute("PRAGMA busy_timeout=5000")
            db.row_factory = aiosqlite.Row
            rows = await (await db.execute(
                "SELECT script_profile, captions_mode, COUNT(*) AS n, "
                "SUM(views) AS total_views, AVG(views) AS avg_views, "
                "AVG(hold_3s_pct) AS avg_hold_3s, AVG(avg_view_pct) AS avg_view_pct, "
                "AVG(completion_pct) AS avg_completion "
                "FROM video_publications "
                "GROUP BY script_profile, captions_mode "
                "ORDER BY n DESC, script_profile ASC"
            )).fetchall()
        return [dict(r) for r in rows]
