"""Чтение кандидатов из базы Twidgest — ТОЛЬКО НА ЧТЕНИЕ."""
from __future__ import annotations

from dataclasses import dataclass

import aiosqlite


@dataclass
class Candidate:
    channel_id: int
    title: str
    niche: str
    target_chat_id: int | None
    tweet_id: str
    author: str
    text: str
    url: str
    likes: int
    retweets: int


@dataclass
class ChannelInfo:
    channel_id: int
    user_id: int            # владелец канала в twidgest (tg_user_id) — для проверки прав
    title: str
    niche: str
    target_chat_id: int | None


def _ro_uri(path: str) -> str:
    return f"file:{path}?mode=ro"


async def _has_column(db, table: str, col: str) -> bool:
    """Колонка есть в базе twidgest? Новые колонки (substance, attribution_mode) доливает
    миграция twidgest на его рестарте — essayist не должен падать, если стартовал раньше."""
    rows = await (await db.execute(f"PRAGMA table_info({table})")).fetchall()
    return any(r[1] == col for r in rows)


async def _has_table(db, table: str) -> bool:
    """Таблица есть в базе twidgest? (например, pending_posts для режима предложки)."""
    row = await (await db.execute(
        "SELECT 1 FROM sqlite_master WHERE type='table' AND name=? LIMIT 1",
        (table,),
    )).fetchone()
    return row is not None


_SELECT = (
    "SELECT c.id, c.title, c.niche, c.target_chat_id, "
    "       q.tweet_id, q.twitter_username, q.text, q.url, q.likes, q.retweets "
    "FROM digest_queue q JOIN channels c ON c.id = q.channel_id "
)


def _row_to_candidate(r) -> Candidate:
    return Candidate(channel_id=r[0], title=r[1], niche=r[2], target_chat_id=r[3],
                     tweet_id=r[4], author=r[5], text=r[6], url=r[7], likes=r[8], retweets=r[9])


# Колонки канала в едином порядке — один _row_to_channel на все запросы.
_CH_COLS = "id, user_id, title, niche, target_chat_id"


def _row_to_channel(r) -> ChannelInfo:
    return ChannelInfo(channel_id=r[0], user_id=r[1], title=r[2], niche=r[3], target_chat_id=r[4])


async def list_channels(db_path: str) -> list[ChannelInfo]:
    """Все активные каналы (полный список — только для суперадмина)."""
    sql = (f"SELECT {_CH_COLS} FROM channels "
           "WHERE is_active = 1 AND target_chat_id IS NOT NULL ORDER BY id")
    async with aiosqlite.connect(_ro_uri(db_path), uri=True) as db:
        rows = await (await db.execute(sql)).fetchall()
    return [_row_to_channel(r) for r in rows]


async def channels_for_user(db_path: str, user_id: int) -> list[ChannelInfo]:
    """Только каналы, которыми владеет конкретный пользователь twidgest."""
    sql = (f"SELECT {_CH_COLS} FROM channels "
           "WHERE user_id = ? AND is_active = 1 AND target_chat_id IS NOT NULL ORDER BY id")
    async with aiosqlite.connect(_ro_uri(db_path), uri=True) as db:
        rows = await (await db.execute(sql, (user_id,))).fetchall()
    return [_row_to_channel(r) for r in rows]


async def top_candidates(db_path: str, channel_id: int, limit: int = 5,
                         max_age_hours: int | None = None,
                         strict_topic: bool = False) -> list[Candidate]:
    """Топ-N виральных твитов канала по (likes + retweets*3).

    max_age_hours: окно свежести по queued_at. None = без окна (любой возраст) —
    так работает ручной /essay. Автоподбор передаёт окно (берёт только свежее),
    чтобы залайканное старьё не всплывало само. int() защищает datetime-модификатор
    от инъекции (его нельзя забиндить плейсхолдером).

    strict_topic: для АВТОподбора. Берёт только темы, которые ранкер twidgest
    оценил (interest_score IS NOT NULL) и оценил не ниже порога канала
    (>= c.min_interest). Неоценённое (NULL) автоматически НЕ берём — оффтоп
    вроде виральной геополитики так не всплывает сам; человек закажет такую тему
    руками через /essay. Ручной путь strict_topic не передаёт (любая тема разрешена).
    """
    where = "WHERE q.channel_id = ? "
    params: list = [channel_id]
    if max_age_hours is not None:
        where += f"AND q.queued_at >= datetime('now', '-{int(max_age_hours)} hours') "
    if strict_topic:
        where += "AND q.interest_score IS NOT NULL AND q.interest_score >= c.min_interest "
    async with aiosqlite.connect(_ro_uri(db_path), uri=True) as db:
        if strict_topic and await _has_column(db, "digest_queue", "substance"):
            # Substance Gate twidgest: тизер/безымянная новость сама не всплывает
            # (NULL = ранкер оценил до появления гейта — берём)
            where += "AND COALESCE(q.substance, 'ok') = 'ok' "
        sql = _SELECT + where + "ORDER BY (q.likes + q.retweets * 3) DESC LIMIT ?"
        params.append(limit)
        rows = await (await db.execute(sql, params)).fetchall()
    return [_row_to_candidate(r) for r in rows]


async def top_candidate(db_path: str, channel_id: int,
                        max_age_hours: int | None = None,
                        strict_topic: bool = False) -> Candidate | None:
    res = await top_candidates(db_path, channel_id, limit=1,
                               max_age_hours=max_age_hours, strict_topic=strict_topic)
    return res[0] if res else None


async def get_by_tweet(db_path: str, channel_id: int, tweet_id: str) -> Candidate | None:
    """Конкретный твит по id — для генерации после выбора кнопкой или deep-link'а.

    Читает из digest_queue (включая строки с заполненным digested_at после мягкой
    очистки сводки), а при отсутствии — пробует найти в pending_posts.
    """
    sql = _SELECT + "WHERE q.channel_id = ? AND q.tweet_id = ? LIMIT 1"
    async with aiosqlite.connect(_ro_uri(db_path), uri=True) as db:
        row = await (await db.execute(sql, (channel_id, tweet_id))).fetchone()
        if row:
            return _row_to_candidate(row)
        if await _has_table(db, "pending_posts"):
            p_sql = (
                "SELECT c.id, c.title, c.niche, c.target_chat_id, "
                "       COALESCE(p.tweet_id, 'pending:' || p.id), "
                "       COALESCE(p.twitter_username, ''), "
                "       COALESCE(NULLIF(p.raw_tweet_text, ''), p.text_html), "
                "       COALESCE(p.tweet_url, ''), 0, 0 "
                "FROM pending_posts p JOIN channels c ON c.id = p.channel_id "
                "WHERE p.channel_id = ? AND p.tweet_id = ? "
                "ORDER BY p.id DESC LIMIT 1"
            )
            prow = await (await db.execute(p_sql, (channel_id, tweet_id))).fetchone()
            if prow:
                return _row_to_candidate(prow)
    return None


async def get_by_pending_post(db_path: str, pending_post_id: int) -> Candidate | None:
    """Читает кандидата по id карточки предложки Twidgest (deep-link essay_p<id>)."""
    async with aiosqlite.connect(_ro_uri(db_path), uri=True) as db:
        if not await _has_table(db, "pending_posts"):
            return None
        has_q = await _has_table(db, "digest_queue")
        if has_q:
            sql = (
                "SELECT c.id, c.title, c.niche, c.target_chat_id, "
                "       COALESCE(p.tweet_id, 'pending:' || p.id), "
                "       COALESCE(p.twitter_username, q.twitter_username, ''), "
                "       COALESCE(NULLIF(p.raw_tweet_text, ''), q.text, p.text_html), "
                "       COALESCE(p.tweet_url, q.url, ''), "
                "       COALESCE(q.likes, 0), COALESCE(q.retweets, 0) "
                "FROM pending_posts p "
                "JOIN channels c ON c.id = p.channel_id "
                "LEFT JOIN digest_queue q "
                "  ON q.channel_id = p.channel_id AND q.tweet_id = p.tweet_id "
                "WHERE p.id = ? LIMIT 1"
            )
        else:
            sql = (
                "SELECT c.id, c.title, c.niche, c.target_chat_id, "
                "       COALESCE(p.tweet_id, 'pending:' || p.id), "
                "       COALESCE(p.twitter_username, ''), "
                "       COALESCE(NULLIF(p.raw_tweet_text, ''), p.text_html), "
                "       COALESCE(p.tweet_url, ''), 0, 0 "
                "FROM pending_posts p "
                "JOIN channels c ON c.id = p.channel_id "
                "WHERE p.id = ? LIMIT 1"
            )
        row = await (await db.execute(sql, (int(pending_post_id),))).fetchone()
    return _row_to_candidate(row) if row else None


async def get_channel(db_path: str, channel_id: int) -> ChannelInfo | None:
    """Метаданные канала по id — для /essay со своей темой и проверки владения."""
    sql = f"SELECT {_CH_COLS} FROM channels WHERE id = ? LIMIT 1"
    async with aiosqlite.connect(_ro_uri(db_path), uri=True) as db:
        row = await (await db.execute(sql, (channel_id,))).fetchone()
    return _row_to_channel(row) if row else None


async def channel_attribution(db_path: str, channel_id: int) -> dict | None:
    """Поля канала twidgest для подписи «Собрано @бот»: владелец, оплата, триал, режим.
    attribution_mode = None, пока миграция twidgest колонку не добавила (= авто)."""
    async with aiosqlite.connect(_ro_uri(db_path), uri=True) as db:
        has = await _has_column(db, "channels", "attribution_mode")
        cols = "user_id, paid_until, trial_until" + (", attribution_mode" if has else "")
        row = await (await db.execute(
            f"SELECT {cols} FROM channels WHERE id = ? LIMIT 1", (channel_id,))).fetchone()
    if not row:
        return None
    return {"user_id": row[0], "paid_until": row[1], "trial_until": row[2],
            "attribution_mode": row[3] if has else None}
