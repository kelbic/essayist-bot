"""Тесты оптимизации промптов и пакетного поиска EssayistBot (поверх OpenRouter):
1. Кэширование статичного system-промпта (cache_control: ephemeral) и общего блока ТВИТ+БРИФ
2. Пакетный веб-поиск (4 вопроса → 2 search-вызова вместо 4)
3. Трёхступенчатая маршрутизация (fast / critic / strong) и учёт cached_tokens + usage.cost.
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


def test_openrouter_payload_uses_ephemeral_cache_control_and_price_routing():
    client = essayist._OpenRouter("k", "deepseek/deepseek-v3.2-exp")
    p = client._payload(
        "STATIC_DRAFTER",
        "Напиши разбор.",
        2000,
        0.5,
        cached_context="SHARED_TWEET_AND_BRIEF",
    )
    assert p["provider"] == {"sort": "price", "allow_fallbacks": True}
    sys_msg = p["messages"][0]
    assert sys_msg["role"] == "system"
    assert sys_msg["content"] == [
        {
            "type": "text",
            "text": "STATIC_DRAFTER",
            "cache_control": {"type": "ephemeral"},
        }
    ]

    u_blocks = p["messages"][1]["content"]
    assert isinstance(u_blocks, list)
    assert u_blocks[0] == {
        "type": "text",
        "text": "SHARED_TWEET_AND_BRIEF",
        "cache_control": {"type": "ephemeral"},
    }
    assert "Сегодня" in u_blocks[1]["text"]
    assert "Напиши разбор." in u_blocks[1]["text"]


def test_generate_essay_routes_three_tiers_and_batches_web_search(monkeypatch):
    calls: list[tuple[str, str, bool]] = []  # (model, stage, has_web_plugin)

    async def _fake_post(self, payload):
        sys_txt = payload["messages"][0]["content"][0]["text"]
        plugins = payload.get("plugins") or []
        has_web = any(pl.get("id") == "web" for pl in plugins)
        annotations = []
        if "планируешь фактчек" in sys_txt:
            stage = "plan"
            text = json.dumps({"questions": ["q1", "q2", "q3", "q4"]})
        elif has_web:
            stage = "search"
            text = "- OpenAI выпустила GPT-5.6 Sol 21 июля 2026 — [openai.com]"
            idx = len([c for c in calls if c[1] == "search"]) + 1
            annotations = [
                {
                    "type": "url_citation",
                    "url_citation": {
                        "url": f"https://openai.com/index/gpt-5-6-sol-{idx}?utm_source=openai",
                        "title": f"GPT-5.6 Sol Release #{idx}",
                        "content": "OpenAI released GPT-5.6 Sol on July 21, 2026.",
                    },
                }
            ]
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
        calls.append((self.model, stage, has_web))
        msg: dict = {"role": "assistant", "content": text}
        if annotations:
            msg["annotations"] = annotations
        return {
            "choices": [{"message": msg}],
            "usage": {
                "prompt_tokens": 1700 if stage == "revise" else 500,
                "completion_tokens": 120,
                "prompt_tokens_details": {"cached_tokens": 1200 if stage == "revise" else 0},
                "cost": 0.0025,
            },
        }

    monkeypatch.setattr(essayist._OpenRouter, "_post", _fake_post)
    res = asyncio.run(
        essayist.generate_essay(
            tweet_text="OpenAI shipped GPT-5.6 Sol today",
            author="OpenAI",
            niche="tech_ai",
            channel="@ai_news",
            api_key="fake",
            fast_model="google/gemini-2.5-flash-lite",
            critic_model="google/gemini-2.5-flash",
            strong_model="deepseek/deepseek-v3.2-exp",
            max_questions=4,
        )
    )
    assert res.ok is True
    assert res.total_searches == 2  # 2 уникальных верифицированных url_citation
    assert res.cache_read_tokens == 1200
    assert abs(res.cost_usd - 0.0175) < 1e-6  # 7 вызовов × $0.0025

    search_calls = [c for c in calls if c[1] == "search"]
    assert len(search_calls) == 2
    by_stage = {stage: model for model, stage, _ in calls}
    assert by_stage["plan"] == "google/gemini-2.5-flash-lite"
    assert by_stage["search"] == "google/gemini-2.5-flash-lite"
    assert by_stage["synthesize"] == "google/gemini-2.5-flash"
    assert by_stage["critique"] == "google/gemini-2.5-flash"
    assert by_stage["draft"] == "deepseek/deepseek-v3.2-exp"
    assert by_stage["revise"] == "deepseek/deepseek-v3.2-exp"
