"""Модульные тесты Прохода 2 (`TASK-20261202-TWIDGEST-ESSAYIST-CROSSLINK`) на стороне Essayist:
1. Поиск утренней «молнии» Twidgest за 24ч строго внутри того же `telegram_chat_id`:
   - детерминированный матчинг по `tweet_id` / URL источников (0 LLM-вызовов);
   - фолбэк на быстрый матчер `google/gemini-2.5-flash-lite` строго БЕЗ веб-поиска;
   - изоляция по `telegram_chat_id` и окну 24 часа.
2. Анти-повтор новостной шапки (`twidgest_summary_1line`), `EDITORIAL_STYLE_GUARD` в промптах
   DRAFTER и CRITIC, генерация и валидация `bridge_hook` (45–85 видимых символов, без точки и
   эмодзи на краях, жёсткий отсев штампов) + превью в карточке владельца `_card`.
3. Публикация лонгрида нативным ответом (`ReplyParameters(..., allow_sending_without_reply=True)`),
   безопасный фолбэк на отправку без reply при `MessageToBeRepliedNotFound`, формирование
   `essayist_post_url` (публичный и приватный `-100...`) и перевод `story_crosslinks` в `PENDING`.
"""
from __future__ import annotations

import asyncio
import json
import os
import sqlite3
import sys
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace

from aiogram.exceptions import TelegramBadRequest
from aiogram.methods import SendMessage

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if ROOT not in sys.path:
    sys.path.insert(0, ROOT)

import bot  # noqa: E402
import crosslinks  # noqa: E402
import essayist  # noqa: E402
import store  # noqa: E402


def _seed_twidgest_db(path: str, now_utc: datetime) -> str:
    conn = sqlite3.connect(path)
    conn.execute("PRAGMA journal_mode=WAL")
    conn.executescript(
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
            attribution_mode VARCHAR(16)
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
            queued_at DATETIME DEFAULT CURRENT_TIMESTAMP
        );
        CREATE TABLE story_clusters (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            channel_id INTEGER NOT NULL,
            topic_fingerprint TEXT NOT NULL,
            status TEXT NOT NULL,
            summary_1line TEXT NOT NULL,
            core_body_html TEXT NOT NULL,
            sources_json TEXT NOT NULL DEFAULT '[]',
            has_media INTEGER NOT NULL DEFAULT 0,
            telegram_message_id INTEGER,
            telegram_post_url TEXT,
            enrichment_count INTEGER NOT NULL DEFAULT 0,
            edit_disabled INTEGER NOT NULL DEFAULT 0,
            created_at TEXT NOT NULL,
            published_at TEXT,
            updated_at TEXT
        );
        """
    )
    fresh_iso = crosslinks.to_iso_utc(now_utc - timedelta(hours=2))
    stale_iso = crosslinks.to_iso_utc(now_utc - timedelta(hours=27))

    conn.execute(
        "INSERT INTO channels VALUES (6, 777, 'AI & Tech новости', 'tech_ai', -1003984174905, 1, 6, NULL, NULL, 'off')"
    )
    conn.execute(
        "INSERT INTO channels VALUES (5, 777, 'Космос', 'general', -1003362389322, 1, 6, NULL, NULL, 'off')"
    )
    # Свежий опубликованный кластер GLM-5.4 в канале 6 (-1003984174905)
    srcs_glm = json.dumps([
        {
            "username": "MistralAI",
            "tweet_id": "2128172448981885077",
            "url": "https://x.com/MistralAI/status/2128172448981885077",
            "role": "vendor",
            "text_excerpt": "GLM-5.4 is available on Mistral Cloud with Loop Transformer.",
        },
        {
            "username": "arena",
            "tweet_id": "2128166903113978057",
            "url": "https://x.com/arena/status/2128166903113978057",
            "role": "radar",
            "text_excerpt": "GLM-5.4 (Max) landed in Code Arena WebDev with 1692 pts.",
        },
    ])
    conn.execute(
        "INSERT INTO story_clusters (id, channel_id, topic_fingerprint, status, summary_1line, "
        "core_body_html, sources_json, has_media, telegram_message_id, telegram_post_url, "
        "created_at, published_at, updated_at) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
        (
            2,
            6,
            "mistralai glm-5.4 launch",
            "PUBLISHED",
            "Zhipu AI выпустила GLM-5.4 с архитектурой Loop Transformer и 1692 баллами в Code Arena.",
            "<b>Zhipu AI выпустила GLM-5.4</b>",
            srcs_glm,
            1,
            1542,
            "https://t.me/ai_digest_5min/1542",
            fresh_iso,
            fresh_iso,
            fresh_iso,
        ),
    )
    # Протухший кластер старше 24ч в том же канале -> НЕ должен матчиться!
    conn.execute(
        "INSERT INTO story_clusters (id, channel_id, topic_fingerprint, status, summary_1line, "
        "core_body_html, sources_json, has_media, telegram_message_id, telegram_post_url, "
        "created_at, published_at, updated_at) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
        (
            1,
            6,
            "old qwen release",
            "EXPIRED",
            "Старый релиз старше суток.",
            "<b>Старый релиз</b>",
            json.dumps([{"username": "QwenLM", "tweet_id": "999111", "url": "https://x.com/QwenLM/status/999111"}]),
            0,
            1400,
            "https://t.me/ai_digest_5min/1400",
            stale_iso,
            stale_iso,
            stale_iso,
        ),
    )
    conn.commit()
    conn.close()
    return path


def test_editorial_style_guard_and_bridge_hook_validation():
    for prompt in (essayist.DRAFTER_SYSTEM, essayist.CRITIC_SYSTEM):
        assert "EDITORIAL_STYLE_GUARD" in prompt
        for cliche in essayist.BANNED_EDITORIAL_CLICHES:
            assert cliche in prompt
        for tail in essayist.BANNED_PR_FORECAST_TAILS:
            assert tail in prompt
        assert "женский род" in prompt

    # 1. Извлечение и чистка BRIDGE_HOOK из конца черновика
    raw_llm = (
        "Архитектура Loop Transformer в GLM-5.4 прогоняет скрытые состояния через один и тот же блок весов.\n\n"
        "Это экономит видеопамять на хранении параметров, но линейно увеличивает задержку каждого токена.\n"
        "BRIDGE_HOOK: 🔥 Почему Loop Transformer экономит память весов ценой задержки токена. →"
    )
    clean_draft, raw_hook = essayist.extract_draft_and_bridge_hook(raw_llm)
    assert "BRIDGE_HOOK" not in clean_draft
    valid_hook = essayist.sanitize_bridge_hook(raw_hook, draft=clean_draft)
    assert 45 <= len(valid_hook) <= 85
    assert not valid_hook.endswith(".")
    assert "🔥" not in valid_hook and "→" not in valid_hook
    assert valid_hook == "Почему Loop Transformer экономит память весов ценой задержки токена"

    # 2. Жёсткий отсев пустых штампов («Подробный разбор новости», «Читайте полный анализ», «Что это значит для рынка»)
    for bad_stamp in (
        "Подробный разбор новости и всех деталей релиза новой модели",
        "Читайте полный анализ нового релиза и его влияния на индустрию",
        "Что это значит для рынка открытых языковых моделей сегодня",
    ):
        rescued = essayist.sanitize_bridge_hook(bad_stamp, draft=clean_draft)
        assert 45 <= len(rescued) <= 85
        assert not essayist.is_banned_bridge_hook_stamp(rescued)
        assert not rescued.endswith(".")

    # 3. Вариант «Bridge hook — ⭐ ...» вырезается без утечки в текст, а «полный анализ логов» не банится ложно
    alt_raw = (
        "Подробный инженерный разбор инцидента с логами.\n"
        "Bridge hook — ⭐ Почему полный анализ логов контейнера не выявил утечку сокета ⭐"
    )
    clean_alt, raw_alt_hook = essayist.extract_draft_and_bridge_hook(alt_raw)
    assert "Bridge hook" not in clean_alt
    valid_alt = essayist.sanitize_bridge_hook(raw_alt_hook, draft=clean_alt)
    assert valid_alt == "Почему полный анализ логов контейнера не выявил утечку сокета"


def test_deterministic_and_fast_llm_story_matching_24h_same_channel(tmp_path, monkeypatch):
    now = datetime(2026, 12, 2, 19, 0, 0, tzinfo=timezone.utc)
    tw_db = _seed_twidgest_db(str(tmp_path / "tw_match.db"), now)

    def _forbid_llm(self, payload):
        raise AssertionError("Детерминированный матч по tweet_id не должен вызывать LLM!")

    monkeypatch.setattr(essayist._OpenRouter, "_post", _forbid_llm)

    # A) Прямое совпадение по tweet_id радарного твита @arena -> мгновенный deterministic match
    m_det = asyncio.run(
        crosslinks.find_matching_twidgest_story(
            tw_db,
            telegram_chat_id=-1003984174905,
            twidgest_channel_id=6,
            tweet_id="2128166903113978057",
            tweet_text="GLM-5.4 WebDev 1692 pts",
            author="arena",
            now_utc=now,
        )
    )
    assert m_det is not None
    assert m_det.match_method == "deterministic"
    assert m_det.cluster_id == 2
    assert m_det.twidgest_message_id == 1542
    assert m_det.twidgest_post_url == "https://t.me/ai_digest_5min/1542"
    assert "GLM-5.4" in m_det.summary_1line

    # B) Другой Telegram-канал (-1003362389322) -> строго НЕ матчится даже с тем же tweet_id!
    m_wrong_chat = asyncio.run(
        crosslinks.find_matching_twidgest_story(
            tw_db,
            telegram_chat_id=-1003362389322,
            twidgest_channel_id=5,
            tweet_id="2128166903113978057",
            tweet_text="GLM-5.4",
            allow_llm_fallback=False,
            now_utc=now,
        )
    )
    assert m_wrong_chat is None

    # C) Пост старше 24 часов (27ч назад, tweet_id=999111) -> строго НЕ матчится!
    m_stale = asyncio.run(
        crosslinks.find_matching_twidgest_story(
            tw_db,
            telegram_chat_id=-1003984174905,
            twidgest_channel_id=6,
            tweet_id="999111",
            tweet_text="Old Qwen",
            allow_llm_fallback=False,
            now_utc=now,
        )
    )
    assert m_stale is None

    # D) Кастомная тема без общего tweet_id -> фолбэк на google/gemini-2.5-flash-lite БЕЗ веб-поиска!
    seen_matcher_payloads: list[dict] = []

    async def _fake_fast_matcher(self, payload):
        seen_matcher_payloads.append(payload)
        assert "plugins" not in payload
        assert payload["model"] == "google/gemini-2.5-flash-lite"
        return {
            "choices": [{
                "message": {
                    "content": '{"matched": true, "idx": 0, "topic_fingerprint": "zhipu glm-5.4 loop transformer"}'
                }
            }],
            "usage": {"prompt_tokens": 180, "completion_tokens": 25, "cost": 0.00003},
        }

    monkeypatch.setattr(essayist._OpenRouter, "_post", _fake_fast_matcher)
    m_llm = asyncio.run(
        crosslinks.find_matching_twidgest_story(
            tw_db,
            telegram_chat_id=-1003984174905,
            twidgest_channel_id=6,
            tweet_id="custom:1700000",
            tweet_text="Разбор архитектуры Loop Transformer в новой модели Zhipu GLM-5.4",
            api_key="or-test",
            now_utc=now,
        )
    )
    assert m_llm is not None
    assert m_llm.match_method == "llm_fast"
    assert m_llm.cluster_id == 2
    assert m_llm.twidgest_message_id == 1542
    assert len(seen_matcher_payloads) == 1


def test_anti_repeat_prompt_card_preview_native_reply_and_deleted_fallback(tmp_path, monkeypatch):
    now = datetime(2026, 12, 2, 19, 0, 0, tzinfo=timezone.utc)
    tw_db = _seed_twidgest_db(str(tmp_path / "tw_pub.db"), now)
    es_db = str(tmp_path / "es_pub.db")
    local_store = store.Store(es_db, publish_log=str(tmp_path / "pub.jsonl"))
    asyncio.run(local_store.init())

    monkeypatch.setattr(bot, "TWIDGEST_DB", tw_db)
    monkeypatch.setattr(bot, "st", local_store)

    drafter_user_prompts: list[str] = []

    async def _fake_llm_post(self, payload):
        sys_txt = payload["messages"][0]["content"][0]["text"]
        plugins = payload.get("plugins") or []
        if "планируешь фактчек" in sys_txt:
            return {
                "choices": [{"message": {"content": '{"questions": ["GLM-5.4 Loop Transformer official announcement", "GLM-5.4 Code Arena 1692"]}'}}],
                "usage": {"prompt_tokens": 150, "completion_tokens": 30, "cost": 0.00003},
            }
        if plugins:
            return {
                "choices": [{
                    "message": {
                        "content": "- GLM-5.4 использует рекуррентный Loop Transformer и набрала 1692 балла в Code Arena — [mistral.ai]",
                        "annotations": [{
                            "type": "url_citation",
                            "url": "https://mistral.ai/news/glm-5-4",
                            "title": "GLM-5.4 on Mistral Cloud",
                        }],
                    }
                }],
                "usage": {"prompt_tokens": 400, "completion_tokens": 60, "cost": 0.001},
            }
        if "Сведи результаты поиска" in sys_txt:
            return {
                "choices": [{"message": {"content": "- GLM-5.4 использует Loop Transformer и набрала 1692 балла — [mistral.ai]\nНЕ ПОДТВЕРЖДЕНО: нет"}}],
                "usage": {"prompt_tokens": 400, "completion_tokens": 60, "cost": 0.0002},
            }
        if "строгий редактор-фактчекер" in sys_txt:
            return {
                "choices": [{"message": {"content": '{"verdict":"ok","violations":[]}'}}],
                "usage": {"prompt_tokens": 500, "completion_tokens": 20, "cost": 0.0002},
            }
        # DRAFTER
        u_content = payload["messages"][1]["content"]
        drafter_user_prompts.append(u_content[1]["text"] if isinstance(u_content, list) else str(u_content))
        return {
            "choices": [{
                "message": {
                    "content": (
                        "Рекуррентный проход весов в Loop Transformer смещает узкое место GLM-5.4 с объёма памяти на последовательные вычисления.\n\n"
                        "При 1692 баллах в WebDev модель выигрывает по плотности качества на параметр, но требует батчинга для удержания низкой задержки.\n"
                        "BRIDGE_HOOK: Почему Loop Transformer экономит видеопамять ценой латентности инференса"
                    )
                }
            }],
            "usage": {"prompt_tokens": 900, "completion_tokens": 220, "cost": 0.0004},
        }

    monkeypatch.setattr(essayist._OpenRouter, "_post", _fake_llm_post)

    res = asyncio.run(
        bot._generate_with_crosslink(
            channel_id=6,
            target_chat_id=-1003984174905,
            tweet_id="2128172448981885077",
            tweet_url="https://x.com/MistralAI/status/2128172448981885077",
            tweet_text="GLM-5.4 is available on Mistral Cloud with Loop Transformer.",
            author="MistralAI",
            niche="tech_ai",
            channel_title="AI & Tech новости",
        )
    )
    assert res.ok is True
    assert len(drafter_user_prompts) == 1
    assert "АНТИ-ПОВТОР НОВОСТНОЙ ШАПКИ" in drafter_user_prompts[0]
    assert "Zhipu AI выпустила GLM-5.4" in drafter_user_prompts[0]
    assert "НЕ пересказывай базовый анонс в первых двух абзацах с нуля" in drafter_user_prompts[0]
    assert "BRIDGE_HOOK" not in res.draft
    assert res.bridge_hook == "Почему Loop Transformer экономит видеопамять ценой латентности инференса"

    card_text = bot._card("AI & Tech новости", "MistralAI", "tech_ai", res)
    assert "https://t.me/ai_digest_5min/1542" in card_text
    assert "Почему Loop Transformer экономит видеопамять ценой латентности инференса →" in card_text

    # Сохраняем черновик и проверяем публикацию через cb_pub с нативным ReplyParameters!
    did = asyncio.run(
        local_store.create_draft(
            channel_id=6,
            owner_user_id=777,
            tweet_id="2128172448981885077",
            tweet_text="GLM-5.4",
            author="MistralAI",
            niche="tech_ai",
            target_chat_id=-1003984174905,
            title="AI & Tech новости",
            brief=res.brief,
            draft=res.draft,
            violations=[],
            total_searches=1,
            **bot._draft_crosslink_kwargs(res, "GLM-5.4", "MistralAI"),
        )
    )

    sent_calls: list[dict] = []

    class _PubBot:
        async def send_message(self, chat_id, text, **kw):
            sent_calls.append({"chat_id": chat_id, "text": text, **kw})
            return SimpleNamespace(
                message_id=1555,
                chat=SimpleNamespace(id=chat_id, username="ai_digest_5min"),
            )

    class _FakeCQ:
        def __init__(self, draft_id: int, bot_obj):
            self.from_user = SimpleNamespace(id=777)
            self.data = f"pub:{draft_id}"
            self.bot = bot_obj
            self.alerts: list[tuple[str, bool]] = []
            self.message = SimpleNamespace(
                edit_reply_markup=self._noop,
                answer=self._noop,
            )

        async def _noop(self, *a, **kw):
            return None

        async def answer(self, text: str = "", show_alert: bool = False):
            self.alerts.append((text, show_alert))

    cq1 = _FakeCQ(did, _PubBot())
    asyncio.run(bot.cb_pub(cq1))

    assert len(sent_calls) == 1
    rp = sent_calls[0].get("reply_parameters")
    assert rp is not None
    assert rp.message_id == 1542
    assert rp.allow_sending_without_reply is True

    # Проверяем запись в story_crosslinks БД Twidgest: статус PENDING, URL и bridge_hook заполнены!
    conn = sqlite3.connect(tw_db)
    conn.row_factory = sqlite3.Row
    xl_row = conn.execute("SELECT * FROM story_crosslinks WHERE cluster_id = 2").fetchone()
    conn.close()
    assert xl_row is not None
    assert xl_row["backlink_status"] == "PENDING"
    assert xl_row["essayist_message_id"] == 1555
    assert xl_row["essayist_post_url"] == "https://t.me/ai_digest_5min/1555"
    assert xl_row["bridge_hook"] == "Почему Loop Transformer экономит видеопамять ценой латентности инференса"
    assert xl_row["twidgest_message_id"] == 1542

    # Проверка безопасного фолбэка при удалённой молнии (MessageToBeRepliedNotFound) на приватном канале
    did2 = asyncio.run(
        local_store.create_draft(
            channel_id=5,
            owner_user_id=777,
            tweet_id="tw_space_1",
            tweet_text="Starship",
            author="SpaceX",
            niche="general",
            target_chat_id=-1003362389322,
            title="Космос",
            brief="Бриф",
            draft="Разбор теплозащиты второй ступени Starship после входа в плотные слои атмосферы.",
            violations=[],
            total_searches=1,
            bridge_hook="Почему плитки теплозащиты Starship теряют прочность на стыках отсеков",
            twidgest_message_id=9999,
        )
    )
    fallback_calls: list[dict] = []

    class _DeletedReplyBot:
        async def send_message(self, chat_id, text, **kw):
            fallback_calls.append(dict(kw))
            if "reply_parameters" in kw:
                raise TelegramBadRequest(
                    method=SendMessage(chat_id=chat_id, text="x"),
                    message="Bad Request: message to be replied not found",
                )
            return SimpleNamespace(message_id=2201, chat=SimpleNamespace(id=chat_id, username=None))

    cq2 = _FakeCQ(did2, _DeletedReplyBot())
    asyncio.run(bot.cb_pub(cq2))
    assert len(fallback_calls) == 2
    assert "reply_parameters" in fallback_calls[0]
    assert "reply_parameters" not in fallback_calls[1]

    conn2 = sqlite3.connect(tw_db)
    conn2.row_factory = sqlite3.Row
    xl_priv = conn2.execute(
        "SELECT * FROM story_crosslinks WHERE essayist_message_id = 2201"
    ).fetchone()
    conn2.close()
    assert xl_priv is not None
    assert xl_priv["essayist_post_url"] == "https://t.me/c/3362389322/2201"
    assert xl_priv["backlink_status"] == "PENDING"
