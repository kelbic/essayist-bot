"""Модульные тесты перевода EssayistBot на единый OpenRouter + Web Search + USD-косты:
1. Формирование запросов к OpenRouter (модели по шагам из env, provider.sort='price',
   отключение/настройка provider через env, плагин web search и engine + фолбэк).
2. Парсинг аннотаций url_citation (вложенных и плоских), очистка utm-параметров,
   передача очищенных URL и заголовков в SYNTHESIZER, жёсткий предохранитель при 0
   источниках (даже если в тексте ответа модель выдумала ссылку) + возврат квоты refund_essay.
3. Ретраи с экспоненциальным бэкоффом на 429/5xx, фолбэк при 404 'No endpoints found',
   учёт фактического usage.cost + расчётного фолбэка, автомиграция SQLite essay_costs.cost_usd
   с обратной совместимостью для старых записей и вывод /costs (пакет 20 разборов vs 1490 Stars).
"""
from __future__ import annotations

import asyncio
import json
import os
import sqlite3
import sys
import tempfile
from types import SimpleNamespace

from aiogram.filters import CommandObject

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)
_TMP = tempfile.mkdtemp(prefix="essayist-or-")
os.environ.setdefault("ESSBOT_DB", os.path.join(_TMP, "essayist.db"))
os.environ.setdefault("ADMIN_USER_ID", "1")
os.environ.setdefault("TWIDGEST_BOT_USERNAME", "TwidgestBot")

import aiohttp  # noqa: E402
import bot  # noqa: E402
import essayist  # noqa: E402
import store  # noqa: E402


class _FakeAdminMessage:
    def __init__(self, uid: int = 1):
        self.from_user = SimpleNamespace(id=uid, username=f"u{uid}")
        self.bot = SimpleNamespace(send_message=self._noop)
        self.answers: list[tuple[str, object, dict]] = []

    async def _noop(self, *a, **kw):
        return None

    async def answer(self, text: str, reply_markup=None, **kw):
        self.answers.append((text, reply_markup, kw))


def test_env_model_tiering_provider_routing_and_web_plugin(monkeypatch):
    monkeypatch.delenv("OPENROUTER_MODEL_FAST", raising=False)
    monkeypatch.delenv("OPENROUTER_MODEL_CRITIC", raising=False)
    monkeypatch.delenv("OPENROUTER_MODEL_STRONG", raising=False)
    monkeypatch.delenv("OPENROUTER_PROVIDER_SORT", raising=False)
    monkeypatch.delenv("OPENROUTER_ALLOW_FALLBACKS", raising=False)
    monkeypatch.setenv("OPENROUTER_WEB_ENGINE", "parallel")

    captured_payloads: list[dict] = []

    async def _fake_post(self, payload):
        captured_payloads.append(payload)
        sys_txt = payload["messages"][0]["content"][0]["text"]
        plugins = payload.get("plugins") or []
        if "планируешь фактчек" in sys_txt:
            return {
                "choices": [{"message": {"content": '{"questions": ["q1", "q2"]}'}}],
                "usage": {"prompt_tokens": 200, "completion_tokens": 40, "cost": 0.00004},
            }
        if plugins:
            return {
                "choices": [{
                    "message": {
                        "content": "- Релиз состоялся 1 декабря 2026 — [blog.example.com]",
                        "annotations": [{
                            "type": "url_citation",
                            "url_citation": {
                                "url": "https://blog.example.com/release?utm_source=openai&id=7",
                                "title": "Official Release Blog",
                                "content": "Shipped on Dec 1, 2026.",
                            },
                        }],
                    }
                }],
                "usage": {"prompt_tokens": 600, "completion_tokens": 90, "cost": 0.0012},
            }
        if "Сведи результаты поиска" in sys_txt:
            return {
                "choices": [{"message": {"content": "- Релиз 1 декабря 2026 — [blog.example.com]\nНЕ ПОДТВЕРЖДЕНО: нет"}}],
                "usage": {"prompt_tokens": 700, "completion_tokens": 80, "cost": 0.0004},
            }
        if "строгий редактор-фактчекер" in sys_txt:
            return {
                "choices": [{"message": {"content": '{"verdict":"ok","violations":[]}'}}],
                "usage": {"prompt_tokens": 900, "completion_tokens": 30, "cost": 0.0003},
            }
        return {
            "choices": [{"message": {"content": "1 декабря 2026 года компания выпустила обновление платформы."}}],
            "usage": {"prompt_tokens": 1100, "completion_tokens": 350, "cost": 0.00045},
        }

    monkeypatch.setattr(essayist._OpenRouter, "_post", _fake_post)

    res = asyncio.run(
        essayist.generate_essay(
            tweet_text="Platform v3 shipped on Dec 1",
            author="techcorp",
            niche="tech_ai",
            channel="AI Канал",
            api_key="or-test-key",
        )
    )
    assert res.ok is True
    # Все запросы содержат provider={"sort": "price", "allow_fallbacks": True}
    for p in captured_payloads:
        assert p["provider"] == {"sort": "price", "allow_fallbacks": True}

    # Дефолтные модели по шагам:
    assert captured_payloads[0]["model"] == "google/gemini-2.5-flash-lite"  # PLANNER
    search_payloads = [p for p in captured_payloads if p.get("plugins")]
    assert len(search_payloads) == 2
    for sp in search_payloads:
        assert sp["model"] == "google/gemini-2.5-flash-lite"
        assert sp["plugins"] == [{"id": "web", "max_results": 5, "engine": "parallel"}]

    synth_payload = next(
        p for p in captured_payloads if "Сведи результаты поиска" in p["messages"][0]["content"][0]["text"]
    )
    critic_payload = next(
        p for p in captured_payloads if "строгий редактор-фактчекер" in p["messages"][0]["content"][0]["text"]
    )
    draft_payload = next(
        p for p in captured_payloads if "ведущий автор русскоязычного медиа" in p["messages"][0]["content"][0]["text"]
    )
    assert synth_payload["model"] == "google/gemini-2.5-flash"
    assert critic_payload["model"] == "google/gemini-2.5-flash"
    assert draft_payload["model"] == "deepseek/deepseek-v3.2-exp"

    # Очищенный URL и заголовок переданы в SYNTHESIZER без utm_source:
    synth_user = synth_payload["messages"][1]["content"]
    assert "https://blog.example.com/release?id=7" in synth_user
    assert "utm_source" not in synth_user
    assert "Official Release Blog" in synth_user

    # Проверка переключения сильной модели одной строкой в .env на anthropic/claude-sonnet-4.5
    # и отключения provider-сортировки через OPENROUTER_PROVIDER_SORT=off:
    monkeypatch.setenv("OPENROUTER_MODEL_STRONG", "anthropic/claude-sonnet-4.5")
    monkeypatch.setenv("OPENROUTER_PROVIDER_SORT", "off")
    monkeypatch.delenv("OPENROUTER_WEB_ENGINE", raising=False)
    captured_payloads.clear()

    res2 = asyncio.run(
        essayist.generate_essay(
            tweet_text="Platform v3 shipped",
            author="techcorp",
            niche="tech_ai",
            channel="AI Канал",
            api_key="or-test-key",
            run_critic=False,
        )
    )
    assert res2.ok is True
    for p in captured_payloads:
        assert "provider" not in p
    sp2 = [p for p in captured_payloads if p.get("plugins")][0]
    assert sp2["plugins"] == [{"id": "web", "max_results": 5}]  # без непроверенного engine по умолчанию
    dp2 = next(
        p for p in captured_payloads if "ведущий автор русскоязычного медиа" in p["messages"][0]["content"][0]["text"]
    )
    assert dp2["model"] == "anthropic/claude-sonnet-4.5"


def test_web_plugin_falls_back_when_custom_engine_rejected(monkeypatch):
    seen_plugins: list[list[dict]] = []

    async def _fake_post(self, payload):
        seen_plugins.append(payload.get("plugins"))
        if "engine" in payload["plugins"][0]:
            return None  # имитация отказа HTTP 400 на неизвестный engine
        return {
            "choices": [{
                "message": {
                    "content": "- Подтверждённый факт",
                    "annotations": [{"type": "url_citation", "url": "https://reuters.com/tech/1", "title": "Reuters"}],
                }
            }],
            "usage": {"prompt_tokens": 100, "completion_tokens": 20, "cost": 0.005},
        }

    monkeypatch.setattr(essayist._OpenRouter, "_post", _fake_post)
    client = essayist._OpenRouter("k", "google/gemini-2.5-flash-lite")
    txt, srcs = asyncio.run(client.search("SYS", "USER", 500, max_results=5, engine="unknown_engine"))
    assert txt == "- Подтверждённый факт"
    assert len(srcs) == 1 and srcs[0].url == "https://reuters.com/tech/1"
    assert seen_plugins == [
        [{"id": "web", "max_results": 5, "engine": "unknown_engine"}],
        [{"id": "web", "max_results": 5}],
    ]


def test_extract_web_sources_and_zero_citations_circuit_breaker_with_quota_refund(tmp_path, monkeypatch):
    # 1. Парсинг и вложенного, и плоского url_citation + обогащение из верифицированных ссылок ответа
    sample = {
        "choices": [{
            "message": {
                "content": (
                    "Подробности в [Anthropic Engineering Blog](https://www.anthropic.com/engineering/claude-code) "
                    "и на [стороннем неподтверждённом домене](https://unverified.evil.tld/fake)."
                ),
                "annotations": [
                    {
                        "type": "url_citation",
                        "url_citation": {
                            "url": "https://www.anthropic.com/news/claude?utm_medium=referral&fbclid=123#top",
                            "title": "Anthropic News",
                            "content": "Latency dropped by 38%.",
                        },
                    },
                    {
                        "type": "url_citation",
                        "url": "https://arstechnica.com/ai/2026/12/bench/?utm_campaign=rss",
                        "title": "Ars Technica Review",
                    },
                ],
            }
        }]
    }
    sources = essayist.extract_web_sources(sample)
    urls = [s.url for s in sources]
    assert "https://www.anthropic.com/news/claude" in urls
    assert "https://arstechnica.com/ai/2026/12/bench/" in urls
    # Под-ссылка на верифицированном домене anthropic.com подхватилась с заголовком, а чужой домен отброшен:
    assert "https://www.anthropic.com/engineering/claude-code" in urls
    assert all("unverified.evil.tld" not in u for u in urls)

    # 2. Жёсткий предохранитель: если annotations пуст, даже ссылка внутри content НЕ обходит барьер!
    ungrounded = {
        "choices": [{
            "message": {
                "content": "- Якобы факт из памяти — [OpenAI](https://openai.com/blog/fake)",
                "annotations": [],
            }
        }]
    }
    assert essayist.extract_web_sources(ungrounded) == []

    # 3. Сквозная проверка generate_essay + возврата квоты (refund_essay) в bot.py при 0 url_citation
    async def _fake_post_zero_web(self, payload):
        sys_txt = payload["messages"][0]["content"][0]["text"]
        if "планируешь фактчек" in sys_txt:
            return {
                "choices": [{"message": {"content": '{"questions": ["q1", "q2"]}'}}],
                "usage": {"prompt_tokens": 150, "completion_tokens": 30, "cost": 0.00003},
            }
        if payload.get("plugins"):
            return {
                "choices": [{
                    "message": {
                        "content": "- Ответ из памяти без реального поиска https://openai.com",
                        "annotations": [],
                    }
                }],
                "usage": {"prompt_tokens": 300, "completion_tokens": 40, "cost": 0.00008},
            }
        raise AssertionError("SYNTHESIZER / DRAFTER не должны вызываться при 0 url_citation!")

    monkeypatch.setattr(essayist._OpenRouter, "_post", _fake_post_zero_web)

    tw_db = str(tmp_path / "tw_cb.db")
    conn = sqlite3.connect(tw_db)
    conn.executescript(
        """
        CREATE TABLE channels (
            id INTEGER PRIMARY KEY, user_id BIGINT, title TEXT, niche TEXT,
            target_chat_id BIGINT, is_active BOOLEAN, min_interest INTEGER
        );
        INSERT INTO channels VALUES (6, 555, 'AI News', 'tech_ai', -10077, 1, 6);
        """
    )
    conn.commit()
    conn.close()

    local_st = store.Store(str(tmp_path / "es_cb.db"), publish_log=str(tmp_path / "pub.jsonl"))
    asyncio.run(local_st.init())
    asyncio.run(local_st.ensure_trial(555))
    monkeypatch.setattr(bot, "TWIDGEST_DB", tw_db)
    monkeypatch.setattr(bot, "st", local_st)
    monkeypatch.setattr(bot, "OPENROUTER_KEY", "or-fake-key")

    msg = _FakeAdminMessage(uid=555)
    asyncio.run(
        bot.cmd_essay(
            msg,
            CommandObject(prefix="/", command="essay", mention=None, args="6 Неизвестный слух без источников"),
        )
    )
    # Генерация прервана предохранителем, черновика нет, списанная квота возвращена в 0, но расход записан!
    assert any("предохранитель" in t for t, _, _ in msg.answers)
    _plan, used, _quota, _exp = asyncio.run(local_st.quota_state(555))
    assert used == 0
    costs = asyncio.run(local_st.costs_since("2000-01-01T00:00:00+00:00"))
    assert len(costs) == 1 and costs[0]["ok_runs"] == 0
    assert abs(costs[0]["cost_usd"] - (0.00003 + 2 * 0.00008)) < 1e-6


def test_openrouter_retries_429_503_with_backoff_and_switches_dead_404_model(monkeypatch):
    sleeps: list[float] = []

    async def _fake_sleep(delay: float):
        sleeps.append(delay)

    monkeypatch.setattr(asyncio, "sleep", _fake_sleep)

    statuses = [
        (429, '{"error":{"message":"Rate limit exceeded","code":429}}'),
        (503, '{"error":{"message":"Provider overloaded","code":503}}'),
        (200, json.dumps({
            "choices": [{"message": {"content": "Успешный ответ с 3-й попытки"}}],
            "usage": {"prompt_tokens": 400, "completion_tokens": 100, "cost": 0.00031},
        })),
    ]
    posted_models: list[str] = []

    class _FakeResp:
        def __init__(self, status: int, body: str):
            self.status = status
            self._body = body

        async def __aenter__(self):
            return self

        async def __aexit__(self, *exc):
            return False

        async def text(self):
            return self._body

    class _FakeSession:
        def __init__(self, headers=None):
            self.headers = headers or {}

        async def __aenter__(self):
            assert self.headers.get("Authorization") == "Bearer secret-or-key"
            return self

        async def __aexit__(self, *exc):
            return False

        def post(self, url, json=None, timeout=None):
            assert url == essayist.OPENROUTER_URL
            posted_models.append(json["model"])
            st_code, body = statuses.pop(0)
            return _FakeResp(st_code, body)

    monkeypatch.setattr(aiohttp, "ClientSession", _FakeSession)

    client = essayist._OpenRouter("secret-or-key", "deepseek/deepseek-v3.2-exp", base_delay=2.0, max_attempts=4)
    out = asyncio.run(client.call("SYS", "USER", 300))
    assert out == "Успешный ответ с 3-й попытки"
    assert sleeps == [2.0, 4.0]  # экспоненциальный бэкофф 2.0 -> 4.0
    assert abs(client.cost_usd - 0.00031) < 1e-8

    # Проверка автоподхвата живого фолбэка при HTTP 404 "No endpoints found" (устаревший слаг модели)
    sleeps.clear()
    posted_models.clear()
    statuses.extend([
        (404, '{"error":{"message":"No endpoints found for google/gemini-2.5-flash.","code":404}}'),
        (200, json.dumps({
            "choices": [{"message": {"content": "Ответ от живой резервной модели"}}],
            "usage": {"prompt_tokens": 1000, "completion_tokens": 200},  # без cost -> расчётный фолбэк!
        })),
    ])
    dead_client = essayist._OpenRouter(
        "secret-or-key",
        "google/gemini-2.5-flash",
        fallback_model="deepseek/deepseek-v3.2",
        base_delay=2.0,
    )
    out2 = asyncio.run(dead_client.call("SYS", "USER", 300))
    assert out2 == "Ответ от живой резервной модели"
    assert posted_models == ["google/gemini-2.5-flash", "deepseek/deepseek-v3.2"]
    assert sleeps == []  # переключение мёртвого слага идёт сразу без паузы
    assert dead_client.cost_usd > 0.0  # сработал расчётный фолбэк по токенам


def test_sqlite_cost_usd_migration_legacy_compat_and_cmd_costs(tmp_path, monkeypatch):
    db_file = str(tmp_path / "legacy_essayist.db")
    # Создаём старую БД ДО миграции (без колонки cost_usd в essay_costs) со старой записью:
    raw = sqlite3.connect(db_file)
    raw.executescript(
        """
        CREATE TABLE essay_costs (
            id         INTEGER PRIMARY KEY AUTOINCREMENT,
            channel_id INTEGER NOT NULL,
            user_id    INTEGER NOT NULL,
            ok         INTEGER NOT NULL,
            searches   INTEGER NOT NULL DEFAULT 0,
            tokens_in  INTEGER NOT NULL DEFAULT 0,
            tokens_out INTEGER NOT NULL DEFAULT 0,
            created_at TEXT NOT NULL
        );
        """
    )
    from datetime import datetime, timezone
    now_iso = datetime.now(timezone.utc).isoformat()
    # Старая запись: 10k in ($0.03), 1k out ($0.015), 2 поиска ($0.02) => $0.065 расчётных
    raw.execute(
        "INSERT INTO essay_costs(channel_id, user_id, ok, searches, tokens_in, tokens_out, created_at) "
        "VALUES (6, 1, 1, 2, 10000, 1000, ?)",
        (now_iso,),
    )
    raw.commit()
    raw.close()

    # Инициализация Store должна аккуратно добавить колонку cost_usd REAL DEFAULT 0.0:
    st_mig = store.Store(db_file, publish_log=str(tmp_path / "pub.jsonl"))
    asyncio.run(st_mig.init())

    # Записываем 2 новые генерации на OpenRouter по $0.015 каждая:
    asyncio.run(st_mig.record_cost(6, 1, True, 4, 8000, 1200, cost_usd=0.015))
    asyncio.run(st_mig.record_cost(6, 1, True, 5, 9000, 1300, cost_usd=0.015))

    # Отдельный новый канал только с точными OpenRouter cost_usd ($0.014 за разбор):
    asyncio.run(st_mig.record_cost(9, 1, True, 4, 7500, 1100, cost_usd=0.014))

    monkeypatch.setattr(bot, "st", st_mig)
    admin_msg = _FakeAdminMessage(uid=1)
    asyncio.run(bot.cmd_costs(admin_msg, CommandObject(prefix="/", command="costs", mention=None, args="7")))
    assert len(admin_msg.answers) == 1
    report, _, kw = admin_msg.answers[0]
    assert kw.get("parse_mode") == "HTML"
    # Канал 6: $0.065 (legacy) + $0.030 (2×$0.015) = $0.095; Канал 9: $0.014 => Итого $0.109 за 4 шт.
    assert "Канал 6: 3 генераций" in report and "$0.095" in report
    assert "Канал 9: 1 генераций" in report and "$0.014" in report
    assert "Итого: 4 генераций, <b>$0.109</b>" in report
    assert "Пакет 20 разборов ≈ <b>$0.55</b> себестоимости против 1490⭐" in report
    assert "включая 1 старых записей" in report


def test_epistemic_modes_topic_partial_and_topic_unverified_preserved(monkeypatch):
    mode = {"synth": "TOPIC_UNVERIFIED\nСущность Fable 9 нигде не упоминается."}
    draft_prompts: list[str] = []

    async def _fake_post(self, payload):
        sys_txt = payload["messages"][0]["content"][0]["text"]
        if "планируешь фактчек" in sys_txt:
            return {
                "choices": [{"message": {"content": '{"questions": ["q1", "q2"]}'}}],
                "usage": {"prompt_tokens": 100, "completion_tokens": 20, "cost": 0.0001},
            }
        if payload.get("plugins"):
            return {
                "choices": [{
                    "message": {
                        "content": "- Упоминаний нет — [anthropic.com]",
                        "annotations": [{"type": "url_citation", "url": "https://anthropic.com/news", "title": "News"}],
                    }
                }],
                "usage": {"prompt_tokens": 200, "completion_tokens": 30, "cost": 0.0005},
            }
        if "Сведи результаты поиска" in sys_txt:
            return {
                "choices": [{"message": {"content": mode["synth"]}}],
                "usage": {"prompt_tokens": 200, "completion_tokens": 50, "cost": 0.0002},
            }
        if "строгий редактор-фактчекер" in sys_txt:
            return {
                "choices": [{"message": {"content": '{"verdict":"revise","violations":[{"type":"computed_number","quote":"в 3 раза","why":"вычислено"}]}'}}],
                "usage": {"prompt_tokens": 300, "completion_tokens": 40, "cost": 0.0002},
            }
        # DRAFTER / REVISE
        user_blocks = payload["messages"][1]["content"]
        draft_prompts.append(user_blocks[1]["text"] if isinstance(user_blocks, list) else str(user_blocks))
        return {
            "choices": [{"message": {"content": "Подтверждённый разбор с явной границей знания."}}],
            "usage": {"prompt_tokens": 500, "completion_tokens": 200, "cost": 0.0004},
        }

    monkeypatch.setattr(essayist._OpenRouter, "_post", _fake_post)

    # 1. TOPIC_UNVERIFIED -> честная остановка без генерации черновика
    r_unv = asyncio.run(
        essayist.generate_essay(
            tweet_text="Fable 9 leaked!", author="rumor", niche="tech_ai", channel="AI", api_key="k"
        )
    )
    assert r_unv.ok is False
    assert "не подтвердилась веб-поиском" in r_unv.error
    assert draft_prompts == []

    # 2. TOPIC_PARTIAL -> срезает маркер и передаёт РЕЖИМ «ЧАСТИЧНАЯ ВЕРИФИКАЦИЯ» и в _draft, и в _revise
    mode["synth"] = (
        "TOPIC_PARTIAL\n"
        "- Релиз состоялся в мае 2026 — [forklog.com]\n"
        "НЕ ПОДТВЕРЖДЕНО: цитата про гарантированную сингулярность не найдена."
    )
    r_part = asyncio.run(
        essayist.generate_essay(
            tweet_text="Claim about singularity", author="rumor", niche="tech_ai", channel="AI", api_key="k"
        )
    )
    assert r_part.ok is True
    assert not r_part.brief.startswith("TOPIC_PARTIAL")
    assert len(draft_prompts) == 2
    assert all("ЧАСТИЧНАЯ ВЕРИФИКАЦИЯ" in p for p in draft_prompts)

