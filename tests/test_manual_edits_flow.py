"""Ручные правки в боте (#133): точные правки без модели, честный ответ на пустую правку, карточка возвращается в бота как есть."""
from __future__ import annotations

import html
import json
import re
from pathlib import Path
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock

import pytest

import store
import video_flow as vf
from test_video_flow import ADMIN_ID, FakeBot, _drain_bg, make_message

LINES = [
    "Сотрудники почти перестали писать код.", "Работу раздают сотням тысяч агентов.", "Агенты переписываются на странном диалекте.",
    "Меньше трёх процентов указаний дают люди.", "Отчёты агентов почти никто не читает.", "Мир без работы внутри компании уже наступил.",
]
FRAMES = ["Инженер закрывает ноутбук", "Холм в разрезе, под ним пещеры", "Поток облачков сообщений", "Инженер держит телефон", "Рука задвигает том на полку", "Сотрудники отдыхают на крыше"]


def _script(**kw: Any) -> dict[str, Any]:
    beats, at = [], 0
    for i, (line, visual) in enumerate(zip(LINES, FRAMES), 1):
        beats.append({"index": i, "title": f"КАДР {'АБВГДЕ'[i - 1]}", "visual": visual, "keyframe_prompt": f"EN {i}", "motion_prompt": "push-in", "shot_size": "medium",
                      "anchor_phrase": " ".join(line.split()[:3]), "word_index": at, "user_edited": i % 2 == 1})
        at += len(line.split())
    return {"lang": "ru", "theme": "cartoon", "prompt_version": "v5_prose_first", "target_scenes": 6, "visual_fit": "medium", "hud_title": "КОД",
            "voiceover_ru": " ".join(LINES), "beats": beats, "beat_word_counts": [len(x.split()) for x in LINES], **kw}


async def _setup(tmp_path: Path, *, state: str = "script_edit", answer: Any = None):
    st = store.Store(str(tmp_path / "essayist.db"))
    await st.init()
    launched: list[dict[str, Any]] = []

    class Runner:
        async def launch(self, *, step: str, request_payload: dict, result_path: Path, **_kw: Any) -> None:
            launched.append({"step": step, **request_payload})
            result_path.write_text(json.dumps(answer(request_payload) if answer else {"ok": False}), encoding="utf-8")

        async def wait_result(self, unit_name: str, result_path: Path, **_kw: Any) -> dict:
            return json.loads(result_path.read_text(encoding="utf-8"))

    ctx = vf.VideoFlowContext(
        st=st, admin_id=ADMIN_ID, list_channels_cb=AsyncMock(return_value=[]), run_essay_cb=AsyncMock(),
        runner=Runner(), jobs_dir=tmp_path / "jobs", essayist_db=str(tmp_path / "essayist.db"),
    )
    jid = await st.create_video_job(user_id=ADMIN_ID, source_text="Источник про агентов", state=state)
    wd = tmp_path / "jobs" / f"job_{jid}"
    (wd / "keyframes").mkdir(parents=True)
    await st.update_video_job(jid, script_json=json.dumps(_script(), ensure_ascii=False), card_msg_id=500, work_dir=str(wd), lang="ru", theme="cartoon")
    return st, ctx, FakeBot(), jid, launched, wd


async def _say(ctx: Any, bot: Any, text: str) -> list[str]:
    msg = make_message(bot, text=text, mid=600)
    msg.reply_to_message = SimpleNamespace(message_id=500)
    await ctx.handle_grouped_input([msg])
    await _drain_bg()
    return [m["text"] for m in bot.sent_messages]


def _as_copied(card_html: str) -> str:
    return html.unescape(re.sub(r"<[^>]+>", "", card_html))


@pytest.mark.parametrize("extra", [{}, {"retention_warnings": ["Длинноват"], "cliche_warnings": ["не просто"], "visual_fit": "low"}])
def test_card_copied_back_without_edits_changes_nothing(extra: dict[str, Any]) -> None:
    me = vf._manual_edits()
    script = _script(**extra)
    script["beats"][3]["media_mode"] = "source"
    card = _as_copied(vf._format_script_card(133, script, assets_count=1, unfurl_summary="X @someone"))
    for text in (card, card.replace("\n", " "), card[card.index("осценовая") :], card[card.index("лан кадров") :]):
        edits = me.parse_manual_edits(text)
        assert edits.request == "" and len(edits.frames) == 6
        assert me.apply_manual_edits(script, edits)[1] == {"text": [], "frames": [], "titles": []}


@pytest.mark.asyncio
async def test_pasted_card_applies_text_and_frames_without_model(tmp_path: Path) -> None:
    st, ctx, bot, jid, launched, _wd = await _setup(tmp_path)
    card = _as_copied(vf._format_script_card(jid, _script()))
    said = await _say(ctx, bot, card.replace(LINES[1], "Работу раздают роботы.").replace(FRAMES[1], "Ряды серверных стоек").replace(FRAMES[4], "Лист выезжает из принтера"))
    script = (await st.get_video_job(jid)).script_dict()
    assert launched == [] and script["voiceover_ru"] == " ".join([LINES[0], "Работу раздают роботы.", *LINES[2:]])
    assert [b["visual"] for b in script["beats"]] == [FRAMES[0], "Ряды серверных стоек", *FRAMES[2:4], "Лист выезжает из принтера", FRAMES[5]]
    assert "сцен #2 и описание кадров #2, #5" in said[0] and "Кадры-заглушки" not in said[0]


@pytest.mark.asyncio
@pytest.mark.parametrize("text", [f"Кадр 1: {FRAMES[0]}", f"Сцена 1: {LINES[0]}"])
async def test_same_text_again_is_called_empty_edit(tmp_path: Path, text: str) -> None:
    _st, ctx, bot, _jid, launched, _wd = await _setup(tmp_path, state="preview_ready")
    said = await _say(ctx, bot, text)
    assert launched == [] and len(said) == 1 and "Изменения не применились (текст и кадры остались прежними)" in said[0]


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "changes, expected",
    [
        ({"text": [], "frames": [], "other": []}, "⚠️ <b>Изменения не применились (текст и кадры остались прежними)</b>"),
        ({"text": [], "frames": [], "other": ["заголовки"]}, "Поменялось только: заголовки."),
        ({"text": [6], "frames": [2, 4], "other": ["заголовки"]}, "✅ Изменил: <b>текст сцен #6 · описание кадров #2, #4</b>"),
    ],
)
async def test_card_after_model_edit_says_what_changed(tmp_path: Path, changes: dict[str, Any], expected: str) -> None:
    _st, ctx, bot, jid, launched, _wd = await _setup(tmp_path, answer=lambda _r: {"ok": True, "script": _script(), "edit_changes": changes})
    said = await _say(ctx, bot, "сделай всё интереснее")
    assert len(launched) == 1 and expected in said[-1] and f"Видео #{jid}" in said[-1]


@pytest.mark.asyncio
async def test_first_script_card_has_no_edit_note(tmp_path: Path) -> None:
    _st, ctx, bot, jid, _launched, _wd = await _setup(tmp_path, answer=lambda _r: {"ok": True, "script": _script(), "edit_changes": None})
    await ctx.start_script_step(bot, ADMIN_ID, jid, angle_hint="другой угол")
    await _drain_bg()
    assert bot.sent_messages[-1]["text"].startswith("🎬")


@pytest.mark.asyncio
async def test_exact_text_is_saved_and_request_goes_to_model(tmp_path: Path) -> None:
    _st, ctx, bot, _jid, launched, _wd = await _setup(
        tmp_path, answer=lambda r: {"ok": True, "script": r["current_script"], "edit_changes": {"text": [], "frames": [1], "other": []}}
    )
    said = await _say(ctx, bot, "сцена шесть исправь текст на: Мир без работы уже здесь.\nпересобери все сцены под новый промпт")
    assert [r["edit_instruction"] for r in launched] == ["пересобери все сцены под новый промпт"]
    assert launched[0]["current_script"]["voiceover_ru"].endswith("Мир без работы уже здесь.")
    assert "Обновил текст озвучки сцен #6" in said[0] and "описание кадров #1" in said[-1]


@pytest.mark.asyncio
async def test_request_next_to_pasted_frames_is_not_silently_dropped(tmp_path: Path) -> None:
    st, ctx, bot, jid, launched, _wd = await _setup(tmp_path)
    said = await _say(ctx, bot, "Кадр 2: Рыжий кот\nпересобери все сцены")
    assert launched == [] and "Отдельно не выполнял: «пересобери все сцены»" in said[0]
    assert (await st.get_video_job(jid)).script_dict()["beats"][1]["visual"] == "Рыжий кот"


@pytest.mark.asyncio
async def test_text_and_frame_edit_after_preview_keeps_other_pictures(tmp_path: Path) -> None:
    st, ctx, bot, jid, launched, wd = await _setup(tmp_path, state="preview_ready")
    (wd / "voice_clean_48k.wav").write_bytes(b"RIFF")
    (wd / "veo_clips").mkdir()
    for n in range(1, 7):
        (wd / "keyframes" / f"kf_{n:02d}.jpg").write_bytes(b"jpg")
        (wd / "veo_clips" / f"clip_{n:02d}.mp4").write_bytes(b"clip")
    said = await _say(ctx, bot, "Сцена 1: Код пишут агенты.\nКадр 3: Рыжий кот")
    job = await st.get_video_job(jid)
    assert launched == [] and job.state == "script_edit" and job.script_dict()["preserve_cached_keyframes"] is True
    assert "перерисую только кадры #3" in said[0] and not (wd / "voice_clean_48k.wav").exists()
    assert not (wd / "veo_clips" / "clip_03.mp4").exists() and (wd / "veo_clips" / "clip_02.mp4").exists()
