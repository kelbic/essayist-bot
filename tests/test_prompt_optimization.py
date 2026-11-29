"""Тесты 3 рычагов оптимизации EssayistBot (без сети):
1. Native Anthropic Prompt Caching (cache_control на system + shared TWEET+BRIEF)
2. Пакетный веб-поиск (4 вопроса → 2 search-вызова вместо 4)
3. Двухступенчатая маршрутизация: fast (Haiku) для _plan/_search/_synthesize/_critique,
   strong (Sonnet) только для _draft и _revise; учёт cache_read/write токенов.
"""
from __future__ import annotations

import asyncio
import json
import os
import sys

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)

import essayist  # noqa: E402


def test_group_questions_batches_into_two_groups():
    qs = ["q1", "q2", "q3", "q4", "q5"]
    groups = essayist._group_questions(qs, groups=2)
    assert len(groups) == 2
    assert sum(len(g) for g in groups) == 5


def test_anthropic_payload_uses_ephemeral_cache_control_on_system_and_context():
    client = essayist._Anthropic("k", "claude-sonnet-4-6")
    p = client._payload(
        "STATIC_DRAFTER",
        "Напиши разбор.",
        2000,
        0.5,
        cached_context="SHARED_TWEET_AND_BRIEF",
    )
    assert isinstance(p["system"], list)
    assert p["system"][0] == {
        "type": "text",
        "text": "STATIC_DRAFTER",
        "cache_control": {"type": "ephemeral"},
    }
    assert "Сегодня" in p["system"][1]["text"]
    assert "cache_control" not in p["system"][1]

    u_blocks = p["messages"][0]["content"]
    assert isinstance(u_blocks, list)
    assert u_blocks[0] == {
        "type": "text",
        "text": "SHARED_TWEET_AND_BRIEF",
        "cache_control": {"type": "ephemeral"},
    }
    assert u_blocks[1] == {"type": "text", "text": "Напиши разбор."}


def test_generate_essay_routes_fast_vs_strong_and_batches_search(monkeypatch):
    calls: list[tuple[str, str, bool]] = []  # (model, stage_hint, has_tools)

    async def _fake_post(self, payload):
        sys_txt = payload["system"][0]["text"]
        has_tools = bool(payload.get("tools"))
        if "планируешь фактчек" in sys_txt:
            stage = "plan"
            text = json.dumps({"questions": ["q1", "q2", "q3", "q4"]})
        elif has_tools:
            stage = "search"
            text = "- OpenAI выпустила GPT-5.6 Sol 21 июля 2026 — [openai.com]"
        elif "Сведи результаты поиска" in sys_txt:
            stage = "synthesize"
            text = "- OpenAI выпустила GPT-5.6 Sol 21 июля 2026 — [openai.com]\nНЕ ПОДТВЕРЖДЕНО: нет"
        elif "строгий редактор-фактчекер" in sys_txt:
            stage = "critique"
            text = json.dumps({
                "verdict": "revise",
                "violations": [{"type": "computed_number", "quote": "в 2 раза", "why": "вычислено"}],
            })
        else:
            stage = "revise" if any(s == "draft" for _, s, _ in calls) else "draft"
            text = "21 июля 2026 года OpenAI выпустила GPT-5.6 Sol с новыми возможностями."
        calls.append((self.model, stage, has_tools))
        usage = {
            "input_tokens": 500,
            "output_tokens": 100,
            "cache_read_input_tokens": 1200 if stage == "revise" else 0,
            "cache_creation_input_tokens": 1200 if stage == "draft" else 0,
        }
        if has_tools:
            usage["server_tool_use"] = {"web_search_requests": 2}
        return {"content": [{"type": "text", "text": text}], "usage": usage}

    monkeypatch.setattr(essayist._Anthropic, "_post", _fake_post)
    res = asyncio.run(
        essayist.generate_essay(
            tweet_text="OpenAI shipped GPT-5.6 Sol today",
            author="OpenAI",
            niche="tech_ai",
            channel="@ai_news",
            api_key="fake",
            model="claude-sonnet-4-6",
            fast_model="claude-haiku-4-5",
            max_questions=4,
        )
    )
    assert res.ok is True
    assert res.total_searches == 4  # 2 пакетных вызова × 2 поиска
    assert res.cache_read_tokens == 1200
    assert res.cache_write_tokens == 1200

    # Проверяем двухступенчатую маршрутизацию и пакетный поиск:
    search_calls = [c for c in calls if c[1] == "search"]
    assert len(search_calls) == 2
    by_stage = {stage: model for model, stage, _ in calls}
    assert by_stage["plan"] == "claude-haiku-4-5"
    assert by_stage["search"] == "claude-haiku-4-5"
    assert by_stage["synthesize"] == "claude-haiku-4-5"
    assert by_stage["critique"] == "claude-haiku-4-5"
    assert by_stage["draft"] == "claude-sonnet-4-6"
    assert by_stage["revise"] == "claude-sonnet-4-6"
