"""Честный OSINT-добор: просьба текстом запускает настоящий поиск, пустой поиск не переписывает сценарий (видео #125)."""
from __future__ import annotations

import json
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

import store
import video_flow as vf
from test_video_flow import ADMIN_ID, FakeBot, _drain_bg, make_message

SOURCE = (
    "We assessed whether Anthropic models would try to undermine human control in some situations. "
    "With close to employee-level access, we scanned >100M transcripts for misalignment and used Slack to track training."
)
SCRIPT = {
    "lang": "ru", "theme": "cartoon", "visual_fit": "medium", "voiceover_ru": "Проверяющих пустили внутрь Anthropic.",
    "hud_title": "METR", "beats": [{"index": 1, "title": "HOOK", "visual": "Двое проверяющих идут по пустому офису"}],
}
SAME = "CLAIM_STATUS: confirmed\n* METR просканировала более 100 миллионов транскриптов.\nИсточники:\n- https://example.com/7"
FRESH = "CLAIM_STATUS: confirmed\n* Проверка обнаружила 14 случаев обхода контроля.\nИсточники:\n- https://example.com/8"


async def _setup(tmp_path: Path, answers: list, state: str = "script_edit"):
    st = store.Store(str(tmp_path / "essayist.db"))
    await st.init()
    launched: list[dict] = []

    class Runner:
        async def launch(self, *, request_payload: dict, result_path: Path, **_kw) -> None:
            launched.append(request_payload)
            result_path.write_text(json.dumps({"ok": True, "status": "ok", "step": "script", "script": SCRIPT}), encoding="utf-8")

        async def wait_result(self, unit_name: str, result_path: Path, **_kw) -> dict:
            return json.loads(result_path.read_text(encoding="utf-8"))

    queries: list[str] = []

    async def enrich(text: str):
        queries.append(text)
        ans = answers.pop(0)
        if isinstance(ans, Exception):
            raise ans
        return ans, 0.003, 10, 10

    ctx = vf.VideoFlowContext(
        st=st, admin_id=ADMIN_ID, list_channels_cb=AsyncMock(return_value=[]), run_essay_cb=AsyncMock(),
        runner=Runner(), jobs_dir=tmp_path / "jobs", essayist_db=str(tmp_path / "essayist.db"), enrich_short_cb=enrich,
    )
    jid = await st.create_video_job(user_id=ADMIN_ID, source_text=SOURCE, state=state)
    await st.update_video_job(jid, script_json=json.dumps(SCRIPT, ensure_ascii=False), card_msg_id=500)
    return st, ctx, FakeBot(), jid, launched, queries


@pytest.mark.asyncio
async def test_typed_osint_request_searches_and_keeps_script_when_nothing_new(tmp_path: Path) -> None:
    st, ctx, bot, jid, launched, queries = await _setup(tmp_path, [SAME])
    await ctx.handle_grouped_input([make_message(bot, text="можешь добрать OSINT по теме?", mid=9, reply_mid=500)])
    await _drain_bg()
    assert len(queries) == 1 and queries[0].startswith("Главный вопрос поиска: какой результат")
    assert launched == []  # модель не пересказывает тот же пост ещё раз
    job = await st.get_video_job(jid)
    script = job.script_dict()
    assert job.state == "script_edit" and script["voiceover_ru"] == SCRIPT["voiceover_ru"]
    assert script["visual_fit"] == "low" and script["osint_no_new_facts"] and script["teaser_without_outcome"]
    card = bot.sent_messages[-1]
    for part in ("поиск не дал новых данных", "Тизер без развязки: в источнике нет результата/вывода", "🔴 fit:low"):
        assert part in card["text"]
    assert any(b.callback_data == f"vid:osint:{jid}" for row in card["reply_markup"].inline_keyboard for b in row)


@pytest.mark.asyncio
async def test_osint_with_new_facts_rewrites_script_and_mixed_edit_is_not_lost(tmp_path: Path) -> None:
    _st, ctx, bot, jid, launched, queries = await _setup(tmp_path, [FRESH, SAME])
    assert await ctx.start_script_step(bot, ADMIN_ID, jid, allowed_from=("script_edit",), force_osint=True) is True
    await _drain_bg()
    assert "14 случаев" in launched[0]["osint_brief"] and launched[0]["osint_requested"] is True
    # Повторный поиск принёс только пересказ: прежняя справка остаётся, правка автора выполняется
    await ctx.start_script_step(
        bot, ADMIN_ID, jid, allowed_from=("script_edit",), force_osint=True, edit_instruction="погугли детали и сделай короче сцену 1"
    )
    await _drain_bg()
    assert len(queries) == 2 and "14 случаев" in launched[1]["osint_brief"]


@pytest.mark.asyncio
async def test_failed_search_is_reported_and_ready_preview_survives(tmp_path: Path) -> None:
    st, ctx, bot, jid, launched, _q = await _setup(tmp_path, [RuntimeError("503")], state="preview_ready")
    await st.update_video_job(jid, unit_name="essvid-prev", result_path="/tmp/prev.json")
    await ctx.start_script_step(bot, ADMIN_ID, jid, allowed_from=("preview_ready",), force_osint=True)
    await _drain_bg()
    job = await st.get_video_job(jid)
    assert (job.state, job.unit_name, job.result_path) == ("preview_ready", "essvid-prev", "/tmp/prev.json")
    assert launched == [] and any("веб-поиск не сработал" in m["text"] for m in bot.sent_messages)


@pytest.mark.asyncio
async def test_plain_edit_never_starts_paid_search(tmp_path: Path) -> None:
    _st, ctx, bot, _jid, launched, queries = await _setup(tmp_path, [])
    await ctx.handle_grouped_input([make_message(bot, text="сделай финал спокойнее", mid=9, reply_mid=500)])
    await _drain_bg()
    assert queries == [] and len(launched) == 1 and launched[0]["osint_requested"] is False


def test_card_flags_placeholder_props() -> None:
    script = {**SCRIPT, "beats": [{"index": 1, "title": "HOOK", "visual": "Рулон бумаги разматывается по полу"}]}
    assert "Кадры-заглушки" in vf._format_script_card(1, script)
    assert "Кадры-заглушки" not in vf._format_script_card(1, SCRIPT)


def test_osint_button_only_on_weak_source_cards() -> None:
    def shown(**over: object) -> bool:
        rows = vf._kb_script_edit(7, script={**SCRIPT, "visual_fit": "high", "teaser_without_outcome": False, **over}).inline_keyboard
        return any(b.callback_data == "vid:osint:7" for r in rows for b in r)

    assert shown(visual_fit="low") and shown(teaser_without_outcome=True)
    assert not shown() and not shown(visual_fit="medium", fact_grounding={"ungrounded_numbers": ["7"]})
    # Дословный авторский текст поиск переписал бы целиком
    assert not shown(visual_fit="low", source="literal")
