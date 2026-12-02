"""Автотесты моста Twidgest -> Essayist:
- парсинг deep-link параметров (/start essay_p<id> и /start essay_<cid>_<tid>);
- ro-чтение кандидата из pending_posts и из digest_queue (включая строки с digested_at != NULL);
- проверка владения каналом, списание/возврат квоты и создание карточки разбора;
- зеркало расширенного Substance Gate на утвердительные мета-заглушки.
"""
from __future__ import annotations

import asyncio
import os
import sqlite3
import sys
import tempfile
from types import SimpleNamespace

from aiogram.filters import CommandObject

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)
_TMP = tempfile.mkdtemp(prefix="essayist-dl-")
os.environ.setdefault("ESSBOT_DB", os.path.join(_TMP, "essayist.db"))
os.environ.setdefault("ADMIN_USER_ID", "1")
os.environ.setdefault("TWIDGEST_BOT_USERNAME", "TwidgestBot")

import bot  # noqa: E402
import candidates  # noqa: E402
import store  # noqa: E402
from essayist import EssayResult, find_teaser_admission  # noqa: E402


def _build_twidgest_fixture(path: str) -> str:
    db = sqlite3.connect(path)
    db.executescript(
        """
        CREATE TABLE channels (
            id INTEGER PRIMARY KEY,
            user_id BIGINT,
            title TEXT,
            niche TEXT,
            target_chat_id BIGINT,
            is_active BOOLEAN,
            min_interest INTEGER,
            paid_until DATETIME,
            trial_until DATETIME,
            attribution_mode VARCHAR(16),
            publish_mode VARCHAR(16) DEFAULT 'suggest'
        );
        CREATE TABLE digest_queue (
            id INTEGER PRIMARY KEY,
            channel_id INTEGER,
            tweet_id TEXT,
            twitter_username TEXT,
            text TEXT,
            url TEXT,
            likes INTEGER,
            retweets INTEGER,
            interest_score INTEGER,
            substance VARCHAR(16),
            digested_at DATETIME,
            queued_at DATETIME DEFAULT CURRENT_TIMESTAMP
        );
        CREATE TABLE pending_posts (
            id INTEGER PRIMARY KEY,
            channel_id INTEGER,
            user_id BIGINT,
            tweet_id TEXT,
            twitter_username TEXT,
            tweet_url TEXT,
            raw_tweet_text TEXT,
            text_html TEXT,
            status VARCHAR(16) DEFAULT 'pending'
        );
        """
    )
    db.execute(
        "INSERT INTO channels (id, user_id, title, niche, target_chat_id, is_active, min_interest) "
        "VALUES (6, 777, 'AI & Tech новости', 'tech_ai', -1003984, 1, 6)"
    )
    # Строка в digest_queue УЖЕ побывала в сводке (digested_at != NULL), но должна читаться!
    db.execute(
        "INSERT INTO digest_queue (channel_id, tweet_id, twitter_username, text, url, likes, retweets, "
        "interest_score, substance, digested_at) "
        "VALUES (6, '2127999', 'anthropicai', 'Anthropic shipped Claude Code 2.1 (-38% latency)', "
        "'https://x.com/anthropicai/status/2127999', 420, 65, 9, 'ok', '2026-12-01 14:15:00')"
    )
    db.execute(
        "INSERT INTO pending_posts (id, channel_id, user_id, tweet_id, twitter_username, tweet_url, "
        "raw_tweet_text, text_html, status) "
        "VALUES (42, 6, 777, '2127999', 'anthropicai', 'https://x.com/anthropicai/status/2127999', "
        "'Anthropic shipped Claude Code 2.1 (-38% latency)', '<b>Anthropic</b>', 'pending')"
    )
    db.commit()
    db.close()
    return path


class _FakeMessage:
    def __init__(self, uid: int):
        self.from_user = SimpleNamespace(id=uid, username=f"u{uid}")
        self.bot = SimpleNamespace(send_message=self._noop)
        self.answers: list[tuple[str, object]] = []

    async def _noop(self, *a, **kw):
        return None

    async def answer(self, text: str, reply_markup=None, **kw):
        self.answers.append((text, reply_markup))


def test_parse_essay_deeplink_variants():
    assert bot.parse_essay_deeplink("essay_p42") == ("pending", 42, None)
    assert bot.parse_essay_deeplink("essay_6_2127999") == ("tweet", 6, "2127999")
    assert bot.parse_essay_deeplink("setup") is None
    assert bot.parse_essay_deeplink(None) is None


def test_candidates_read_pending_post_and_soft_digested_tweet(tmp_path):
    tw_db = _build_twidgest_fixture(str(tmp_path / "tw.db"))
    by_p = asyncio.run(candidates.get_by_pending_post(tw_db, 42))
    assert by_p is not None
    assert by_p.channel_id == 6
    assert by_p.tweet_id == "2127999"
    assert by_p.author == "anthropicai"
    assert "38% latency" in by_p.text
    assert by_p.likes == 420

    by_tw = asyncio.run(candidates.get_by_tweet(tw_db, 6, "2127999"))
    assert by_tw is not None and by_tw.tweet_id == "2127999"


def test_start_deeplink_checks_ownership_deducts_quota_and_creates_draft(tmp_path, monkeypatch):
    tw_db = _build_twidgest_fixture(str(tmp_path / "tw_dl.db"))
    es_db = str(tmp_path / "es_dl.db")
    local_store = store.Store(es_db, publish_log=str(tmp_path / "pub.jsonl"))
    asyncio.run(local_store.init())

    monkeypatch.setattr(bot, "TWIDGEST_DB", tw_db)
    monkeypatch.setattr(bot, "st", local_store)

    async def _fake_generate(**kwargs):
        return EssayResult(
            ok=True,
            brief="Бриф с фактами",
            draft="Длинный авторский разбор Claude Code 2.1 с цифрой 38%.",
            violations=[],
            total_searches=3,
            tokens_in=1200,
            tokens_out=800,
        )

    monkeypatch.setattr(bot, "generate_essay", _fake_generate)

    # 1. Чужой пользователь (uid=888 != owner=777) получает отказ доступа к каналу
    msg_foreign = _FakeMessage(888)
    asyncio.run(
        bot.cmd_start(
            msg_foreign,
            CommandObject(prefix="/", command="start", mention=None, args="essay_p42"),
        )
    )
    assert any("не твой" in t for t, _ in msg_foreign.answers)

    # 2. Владелец канала (uid=777) переходит по essay_p42 -> авто-триал + генерация + карточка
    msg_owner = _FakeMessage(777)
    asyncio.run(
        bot.cmd_start(
            msg_owner,
            CommandObject(prefix="/", command="start", mention=None, args="essay_p42"),
        )
    )
    texts = [t for t, _ in msg_owner.answers]
    assert any("Длинный авторский разбор Claude Code 2.1" in t for t in texts)
    assert any("📝 Разбор готов" in t for t in texts)
    last_kb = msg_owner.answers[-1][1]
    cbs = [b.callback_data for row in last_kb.inline_keyboard for b in row]
    assert cbs[0].startswith("pub:") and cbs[1].startswith("angle:") and cbs[2].startswith("rej:")

    # Квота списалась ровно на 1, черновик сохранён в pending_drafts
    _plan, used, _quota, _exp = asyncio.run(local_store.quota_state(777))
    assert used == 1
    assert asyncio.run(local_store.seen_tweet(6, "2127999")) is True

    # 3. Прямой deep-link essay_6_2127999 также работает даже при заполненном digested_at
    msg_owner2 = _FakeMessage(777)
    asyncio.run(
        bot.cmd_start(
            msg_owner2,
            CommandObject(prefix="/", command="start", mention=None, args="essay_6_2127999"),
        )
    )
    assert any("📝 Разбор готов" in t for t, _ in msg_owner2.answers)


def test_essayist_substance_gate_catches_affirmative_paper_stubs():
    assert find_teaser_admission("В твите указана исследовательская статья о новой архитектуре.")
    assert find_teaser_admission("Автор делится ссылкой на научную работу и препринт.")
