"""Модульные тесты Polza.ai шлюза, рублёвого usage.cost и hot-reload .env в EssayistBot:
1. Маршрутизация на https://polza.ai/api/v1/chat/completions и приоритет POLZA_API_KEY
   с сохранением обратной совместимости с OPENROUTER_API_KEY до ввода нового ключа.
2. Конвертация рублёвого usage.cost / usage.cost_rub через USD_RUB_RATE без завышения в 100 раз
   + рублёво-долларовый вывод /costs (включая цену 1 лонгрида и пакета из 20 разборов).
3. Плагин веб-поиска на Polza.ai: запрет OpenRouter-специфичного engine='parallel',
   поддержка engine='google' (лимит до 10 результатов) и парсинг url_citation Polza.ai.
4. Безопасный фолбэк при HTTP 400 (сброс опциональных полей provider / cache_control).
5. Hot-reload .env по mtime с троттлингом 5 секунд без перезапуска демона.
"""
from __future__ import annotations

import asyncio
import json
import os
import sys
from pathlib import Path
from types import SimpleNamespace

from aiogram.filters import CommandObject

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if ROOT not in sys.path:
    sys.path.insert(0, ROOT)

import aiohttp  # noqa: E402
import bot  # noqa: E402
import essayist  # noqa: E402
import store  # noqa: E402


class _FakeAdminMsg:
    def __init__(self, uid: int = 1):
        self.from_user = SimpleNamespace(id=uid, username=f"u{uid}")
        self.bot = SimpleNamespace(send_message=self._noop)
        self.answers: list[tuple[str, object, dict]] = []

    async def _noop(self, *a, **kw):
        return None

    async def answer(self, text: str, reply_markup=None, **kw):
        self.answers.append((text, reply_markup, kw))


def test_polza_gateway_routing_and_key_priority(monkeypatch):
    # 1. При заданном POLZA_API_KEY ходит на https://polza.ai/api/v1/chat/completions с POLZA_API_KEY,
    # даже если в окружении остались старые OPENROUTER_API_KEY и OPENROUTER_BASE_URL:
    monkeypatch.setenv("POLZA_API_KEY", "pza_test_priority_key")
    monkeypatch.setenv("OPENROUTER_API_KEY", "sk-or-v1-legacy")
    monkeypatch.setenv("OPENROUTER_BASE_URL", "https://openrouter.ai/api/v1")
    monkeypatch.delenv("LLM_BASE_URL", raising=False)
    monkeypatch.delenv("OPENROUTER_MODEL_FAST", raising=False)
    monkeypatch.delenv("OPENROUTER_MODEL_CRITIC", raising=False)
    monkeypatch.delenv("OPENROUTER_MODEL_STRONG", raising=False)

    assert essayist.resolve_llm_api_key() == "pza_test_priority_key"
    assert essayist.resolve_llm_endpoint() == "https://polza.ai/api/v1/chat/completions"
    assert essayist.is_polza_gateway() is True

    client = essayist._OpenRouter(essayist.resolve_llm_api_key(), essayist.POLZA_DEFAULT_MODEL_STRONG)
    assert client.base_url == "https://polza.ai/api/v1/chat/completions"
    assert client._headers["Authorization"] == "Bearer pza_test_priority_key"

    # 2. Если POLZA_API_KEY пуст, но LLM_BASE_URL указывает на https://polza.ai/api/v1:
    monkeypatch.delenv("POLZA_API_KEY", raising=False)
    monkeypatch.setenv("LLM_BASE_URL", "https://polza.ai/api/v1")
    assert essayist.resolve_llm_endpoint() == "https://polza.ai/api/v1/chat/completions"
    assert essayist.is_polza_gateway() is True
    assert essayist.resolve_llm_api_key() == "sk-or-v1-legacy"

    # 3. Пока POLZA_API_KEY не задан и URL не polza.ai — совместимость со старым OpenRouter:
    monkeypatch.delenv("LLM_BASE_URL", raising=False)
    monkeypatch.delenv("OPENROUTER_BASE_URL", raising=False)
    assert essayist.resolve_llm_endpoint() == "https://openrouter.ai/api/v1/chat/completions"
    assert essayist.is_polza_gateway() is False
    assert essayist.resolve_llm_api_key() == "sk-or-v1-legacy"


def test_polza_web_plugin_strips_parallel_and_parses_polza_annotations(monkeypatch):
    monkeypatch.setenv("POLZA_API_KEY", "pza_web_test")
    monkeypatch.setenv("LLM_BASE_URL", "https://polza.ai/api/v1")

    # OpenRouter-специфичный 'parallel' НЕ передаётся на Polza.ai!
    monkeypatch.setenv("OPENROUTER_WEB_ENGINE", "parallel")
    p_parallel = essayist.build_web_plugin(max_results=5)
    assert p_parallel == {"id": "web", "max_results": 5}
    assert "engine" not in p_parallel

    # Поддерживаемый на Polza 'google' передаётся и ограничивает max_results <= 10 по доке Polza:
    monkeypatch.setenv("OPENROUTER_WEB_ENGINE", "google")
    p_google = essayist.build_web_plugin(max_results=15)
    assert p_google == {"id": "web", "max_results": 10, "engine": "google"}

    # Дефолтный вызов без engine -> {"id": "web", "max_results": 5}:
    monkeypatch.delenv("OPENROUTER_WEB_ENGINE", raising=False)
    assert essayist.build_web_plugin(max_results=5) == {"id": "web", "max_results": 5}

    # Парсинг формата annotations Polza.ai (start_index=0, end_index=0, content=...):
    polza_resp = {
        "choices": [{
            "message": {
                "role": "assistant",
                "content": "Официальный анонс состоялся 2 декабря 2026 года.",
                "annotations": [
                    {
                        "type": "url_citation",
                        "url_citation": {
                            "url": "https://polza.ai/blog/update?utm_source=tg",
                            "title": "Polza Update",
                            "content": "Выдержка из страницы...",
                            "start_index": 0,
                            "end_index": 0,
                        },
                    }
                ],
            }
        }]
    }
    srcs = essayist.extract_web_sources(polza_resp)
    assert len(srcs) == 1
    assert srcs[0].url == "https://polza.ai/blog/update"
    assert srcs[0].title == "Polza Update"
    assert srcs[0].snippet == "Выдержка из страницы..."


def test_polza_rub_usage_cost_conversion_and_cmd_costs_rub_output(tmp_path, monkeypatch):
    monkeypatch.setenv("POLZA_API_KEY", "pza_cost_test")
    monkeypatch.setenv("LLM_BASE_URL", "https://polza.ai/api/v1")
    monkeypatch.setenv("USD_RUB_RATE", "100.0")
    monkeypatch.setenv("OPENROUTER_WEB_ENGINE", "google")

    async def _fake_post(self, payload):
        assert self.base_url == "https://polza.ai/api/v1/chat/completions"
        sys_part = payload["messages"][0]["content"]
        sys_txt = sys_part[0]["text"] if isinstance(sys_part, list) else str(sys_part)
        if "планируешь фактчек" in sys_txt:
            return {
                "choices": [{"message": {"content": '{"questions": ["q1", "q2"]}'}}],
                "usage": {"prompt_tokens": 200, "completion_tokens": 40, "cost_rub": 0.10, "cost": 0.10},
            }
        if payload.get("plugins"):
            assert payload["plugins"] == [{"id": "web", "max_results": 5, "engine": "google"}]
            return {
                "choices": [{
                    "message": {
                        "content": "- Подтверждённый релиз 2 декабря 2026 — [example.org]",
                        "annotations": [{
                            "type": "url_citation",
                            "url_citation": {
                                "url": "https://example.org/news",
                                "title": "Example News",
                                "content": "Confirmed Dec 2, 2026",
                                "start_index": 0,
                                "end_index": 0,
                            },
                        }],
                    }
                }],
                # 0.55 ₽ за поиск (0.50 ₽ плагин + 0.05 ₽ токены) × 2 пакета = 1.10 ₽
                "usage": {"prompt_tokens": 800, "completion_tokens": 90, "cost_rub": 0.55, "cost": 0.55},
            }
        if "Сведи результаты поиска" in sys_txt:
            return {
                "choices": [{"message": {"content": "- Релиз 2 декабря 2026 — [example.org]\nНЕ ПОДТВЕРЖДЕНО: нет"}}],
                "usage": {"prompt_tokens": 700, "completion_tokens": 80, "cost_rub": 0.10, "cost": 0.10},
            }
        return {
            "choices": [{"message": {"content": "2 декабря 2026 года вышло крупное обновление платформы."}}],
            "usage": {"prompt_tokens": 1100, "completion_tokens": 350, "cost_rub": 0.20, "cost": 0.20},
        }

    monkeypatch.setattr(essayist._OpenRouter, "_post", _fake_post)

    res = asyncio.run(
        essayist.generate_essay(
            tweet_text="Big platform update",
            author="news",
            niche="tech_ai",
            channel="AI Канал",
            run_critic=False,
        )
    )
    assert res.ok is True
    # Суммарно в рублях: 0.10 + 0.55 + 0.55 + 0.10 + 0.20 = 1.50 ₽
    # В USD при курсе 100.0 ДОЛЖНО быть $0.015 (НЕ $1.50 — никакого завышения в 100 раз!)
    assert abs(res.cost_rub - 1.50) < 1e-4
    assert abs(res.cost_usd - 0.015) < 1e-6

    # Записываем в SQLite и проверяем вывод /costs при активном Polza.ai:
    es_db = store.Store(str(tmp_path / "polza_costs.db"), publish_log=str(tmp_path / "pub.jsonl"))
    asyncio.run(es_db.init())
    asyncio.run(es_db.record_cost(6, 1, True, res.total_searches, res.tokens_in, res.tokens_out, cost_usd=res.cost_usd))
    asyncio.run(es_db.record_cost(6, 1, True, res.total_searches, res.tokens_in, res.tokens_out, cost_usd=res.cost_usd))

    monkeypatch.setattr(bot, "st", es_db)
    msg = _FakeAdminMsg(uid=1)
    asyncio.run(bot.cmd_costs(msg, CommandObject(prefix="/", command="costs", mention=None, args="7")))
    assert len(msg.answers) == 1
    report, _, kw = msg.answers[0]
    assert kw.get("parse_mode") == "HTML"
    assert "Polza.ai" in report
    assert "3.00 ₽" in report       # 2 разбора × 1.50 ₽ = 3.00 ₽
    assert "$0.030" in report       # эквивалент в USD ($0.030, а не $3.00!)
    assert "1 лонгрид ≈ <b>1.50 ₽</b> ($0.0150)" in report
    assert "Пакет 20 разборов ≈ <b>30.00 ₽</b> (<b>$0.30</b>)" in report


def test_polza_http_400_optional_fields_safe_fallback(monkeypatch):
    monkeypatch.setenv("POLZA_API_KEY", "pza_fb_400")
    monkeypatch.setenv("LLM_BASE_URL", "https://polza.ai/api/v1")

    seen_payloads: list[dict] = []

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
            return self

        async def __aexit__(self, *exc):
            return False

        def post(self, url, json=None, timeout=None):
            assert url == "https://polza.ai/api/v1/chat/completions"
            seen_payloads.append(json)
            if "provider" in json or isinstance(json["messages"][0]["content"], list):
                return _FakeResp(400, '{"error":{"code":"BAD_REQUEST","message":"Unsupported field cache_control"}}')
            return _FakeResp(
                200,
                '{"choices":[{"message":{"content":"Успех после сброса опциональных полей"}}],'
                '"usage":{"prompt_tokens":50,"completion_tokens":10,"cost_rub":0.05,"cost":0.05}}',
            )

    monkeypatch.setattr(aiohttp, "ClientSession", _FakeSession)
    client = essayist._OpenRouter("pza_fb_400", "deepseek/deepseek-v3.2", base_delay=0.01)
    out = asyncio.run(client.call("SYS_PROMPT", "USER_PROMPT", 200, cached_context="CTX"))
    assert out == "Успех после сброса опциональных полей"
    assert len(seen_payloads) == 2
    assert "provider" in seen_payloads[0]
    assert "provider" not in seen_payloads[1]
    assert isinstance(seen_payloads[1]["messages"][0]["content"], str)
    assert isinstance(seen_payloads[1]["messages"][1]["content"], str)
    assert abs(client.cost_usd - 0.0005) < 1e-8


def test_essayist_hot_reload_env_by_mtime_with_5s_throttle(tmp_path, monkeypatch):
    env_file = tmp_path / ".env"
    env_file.write_text(
        "OPENROUTER_API_KEY=sk-or-old-key\n"
        "OPENROUTER_MODEL_FAST=google/gemini-2.0-flash\n"
        "OPENROUTER_MODEL_STRONG=anthropic/claude-sonnet-4\n",
        encoding="utf-8",
    )
    monkeypatch.setenv("ESSAYIST_ENV_PATH", str(env_file))
    monkeypatch.delenv("POLZA_API_KEY", raising=False)
    monkeypatch.delenv("LLM_BASE_URL", raising=False)
    monkeypatch.delenv("OPENROUTER_BASE_URL", raising=False)

    fake_clock = {"t": 1000.0}
    monkeypatch.setattr(essayist.time, "monotonic", lambda: fake_clock["t"])

    assert essayist.maybe_reload_env(force=True) is True
    assert os.environ.get("OPENROUTER_API_KEY") == "sk-or-old-key"
    assert essayist.is_polza_gateway() is False

    # Обновляем .env на диске (как делает /setpolza) и сдвигаем mtime вперёд:
    env_file.write_text(
        "POLZA_API_KEY=pza_hot_reloaded_9999\n"
        "OPENROUTER_API_KEY=pza_hot_reloaded_9999\n"
        "LLM_BASE_URL=https://polza.ai/api/v1\n"
        "OPENROUTER_BASE_URL=https://polza.ai/api/v1\n"
        "OPENROUTER_WEB_ENGINE=google\n"
        "OPENROUTER_MODEL_FAST=google/gemini-2.5-flash-lite\n"
        "OPENROUTER_MODEL_CRITIC=deepseek/deepseek-v3.2\n"
        "OPENROUTER_MODEL_STRONG=deepseek/deepseek-v3.2\n",
        encoding="utf-8",
    )
    st = env_file.stat()
    os.utime(env_file, ns=(st.st_mtime_ns + 5_000_000, st.st_mtime_ns + 5_000_000))

    # Через 2 секунды (< 5с) троттлинг не дёргает диск:
    fake_clock["t"] = 1002.0
    assert essayist.maybe_reload_env() is False
    assert os.environ.get("POLZA_API_KEY") is None

    # Через 6 секунд (>= 5с) _active_api_key() / maybe_reload_env() автоматически подхватывает Polza:
    fake_clock["t"] = 1006.0
    key_now = bot._active_api_key()
    assert key_now == "pza_hot_reloaded_9999"
    assert essayist.is_polza_gateway() is True
    assert essayist.resolve_llm_endpoint() == "https://polza.ai/api/v1/chat/completions"
    assert os.environ.get("OPENROUTER_MODEL_STRONG") == "deepseek/deepseek-v3.2"


def test_polza_models_auto_resolver_russian_400_online_suffix_and_max1_retry(tmp_path, monkeypatch, caplog):
    monkeypatch.setenv("ESSAYIST_ENV_PATH", str(tmp_path / "nonexistent.env"))
    monkeypatch.setenv("POLZA_API_KEY", "pza_auto_res_key")
    monkeypatch.setenv("LLM_BASE_URL", "https://polza.ai/api/v1")
    monkeypatch.setenv("OPENROUTER_BASE_URL", "https://polza.ai/api/v1")
    monkeypatch.setenv("USD_RUB_RATE", "100.0")
    essayist._MODELS_CATALOG_CACHE.clear()
    essayist._DEAD_MODEL_REMAP.clear()

    # 1. Числовая сортировка версий (major, minor, patch), фильтрация спец-веток и потолка цены для FAST:
    sample_catalog = [
        {"id": "google/gemini-3.1-flash-lite", "top_provider": {"pricing": {"prompt_per_million": "20.0", "currency": "RUB"}}},
        {"id": "google/gemini-3.5-flash-lite", "top_provider": {"pricing": {"prompt_per_million": "25.0", "currency": "RUB"}}},
        {"id": "google/gemini-3.10-flash-lite", "top_provider": {"pricing": {"prompt_per_million": "30.0", "currency": "RUB"}}},
        {"id": "google/gemini-3.12-flash-image", "top_provider": {"pricing": {"prompt_per_million": "20.0", "currency": "RUB"}}},
        {"id": "google/gemini-3.12-flash-tts", "top_provider": {"pricing": {"prompt_per_million": "20.0", "currency": "RUB"}}},
        {"id": "google/gemini-3.12-flash-thinking", "top_provider": {"pricing": {"prompt_per_million": "20.0", "currency": "RUB"}}},
        {"id": "google/gemini-3.12-pro", "top_provider": {"pricing": {"prompt_per_million": "20.0", "currency": "RUB"}}},
        {"id": "google/gemini-3.99-flash-lite", "top_provider": {"pricing": {"prompt_per_million": "500.0", "currency": "RUB"}}},  # $5.00/1M > $1.00 cap!
    ]
    picked = essayist.select_live_replacement_model("google/gemini-2.5-flash-lite", sample_catalog)
    assert picked == "google/gemini-3.10-flash-lite"  # (3, 10) > (3, 5) > (3, 1), спец-ветки и $5/1M отсечены!

    # `gemini-2.5-flash` (CRITIC, не lite) НЕ считается `-mini` из-за подстроки `geMINI` и корректно резолвится в `gemini-3.5-flash` ($1.50/1M),
    # а обычный HTTP 400 про параметр (`parameter foo does not exist`) НЕ считается мёртвой моделью!
    critic_cat = [
        {"id": "google/gemini-3.5-flash-lite", "top_provider": {"pricing": {"prompt_per_million": "25.0", "currency": "RUB"}}},
        {"id": "google/gemini-3.5-flash", "top_provider": {"pricing": {"prompt_per_million": "150.0", "currency": "RUB"}}},
    ]
    assert essayist.select_live_replacement_model("google/gemini-2.5-flash", critic_cat) == "google/gemini-3.5-flash"
    assert essayist.is_dead_model_http_error(400, '{"error":{"message":"parameter cache_control does not exist"}}') is False
    assert essayist.is_dead_model_http_error(400, '{"error":{"message":"Модель \\"google/gemini-2.5-flash-lite\\" не найдена"}}') is True

    # 2. Прозрачный ремап мёртвой модели на русской ошибке 400 + сохранение суффикса `:online` + кэш `dead -> live`:
    posted_models: list[str] = []
    catalog_fetches = {"n": 0}

    class _FakeResp:
        def __init__(self, status: int, body: dict):
            self.status = status
            self._body = json.dumps(body, ensure_ascii=False)

        async def __aenter__(self):
            return self

        async def __aexit__(self, *exc):
            return False

        async def text(self):
            return self._body

    class _FakeSession:
        def __init__(self, headers=None, timeout=None):
            self.headers = headers or {}

        async def __aenter__(self):
            return self

        async def __aexit__(self, *exc):
            return False

        def get(self, url, headers=None, timeout=None):
            assert url == "https://polza.ai/api/v1/models"
            catalog_fetches["n"] += 1
            return _FakeResp(
                200,
                {
                    "data": [
                        {"id": "google/gemini-3.1-flash-lite", "top_provider": {"pricing": {"prompt_per_million": "20.0", "currency": "RUB"}}},
                        {"id": "google/gemini-3.5-flash-lite", "top_provider": {"pricing": {"prompt_per_million": "25.0", "currency": "RUB"}}},
                    ]
                },
            )

        def post(self, url, json=None, timeout=None):
            posted_models.append(json["model"])
            if json["model"].startswith("google/gemini-2.5-flash-lite"):
                return _FakeResp(
                    400,
                    {"error": {"code": "BAD_REQUEST", "message": 'Модель "google/gemini-2.5-flash-lite" не найдена'}},
                )
            return _FakeResp(
                200,
                {
                    "choices": [{"message": {"content": '{"questions": ["q1", "q2"]}'}}],
                    "usage": {"prompt_tokens": 40, "completion_tokens": 12, "cost_rub": 0.04, "cost": 0.04},
                },
            )

    monkeypatch.setattr(aiohttp, "ClientSession", _FakeSession)
    caplog.set_level("WARNING")
    client = essayist._OpenRouter("pza_auto_res_key", "google/gemini-2.5-flash-lite:online", max_attempts=1, base_delay=0.01)
    out1 = asyncio.run(client.call("SYS", "USER", 120))
    assert '"questions"' in out1
    assert catalog_fetches["n"] == 1
    assert posted_models == ["google/gemini-2.5-flash-lite:online", "google/gemini-3.5-flash-lite:online"]
    assert any("auto-resolved via /models to google/gemini-3.5-flash-lite:online" in rec.message for rec in caplog.records)

    # Повторный вызов сразу берёт живой ремап из памяти без лишнего 400 и без повторного GET /models!
    out2 = asyncio.run(client.call("SYS", "USER2", 120))
    assert '"questions"' in out2
    assert catalog_fetches["n"] == 1
    assert posted_models[-1] == "google/gemini-3.5-flash-lite:online"

    # 3. Защита от бесконечной рекурсии (строго максимум 1 прозрачный ретрай, даже если замена тоже упала с 404):
    essayist._DEAD_MODEL_REMAP.clear()
    fail_posts: list[str] = []

    class _AlwaysDeadSession(_FakeSession):
        def post(self, url, json=None, timeout=None):
            fail_posts.append(json["model"])
            return _FakeResp(404, {"error": {"message": f"No endpoints found for {json['model']}"}})

    monkeypatch.setattr(aiohttp, "ClientSession", _AlwaysDeadSession)
    c_dead = essayist._OpenRouter("pza_auto_res_key", "google/gemini-2.5-flash-lite", max_attempts=1, base_delay=0.01)
    out_dead = asyncio.run(c_dead.call("SYS", "USER", 120))
    assert out_dead is None
    assert fail_posts == ["google/gemini-2.5-flash-lite", "google/gemini-3.5-flash-lite"]

