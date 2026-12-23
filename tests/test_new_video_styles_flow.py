"""Шаблоны «Мульт 35мм» и «Апокалипсис» в боте: кнопки, цены, смена стиля на карточке сценария и на готовом ролике."""
from __future__ import annotations

import json
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

import store
import video_flow as vf
from scripts import video_gc
from test_manual_edits_flow import _script, _setup
from test_video_flow import ADMIN_ID, _drain_bg

NEW = {"cartoon_35mm": "🎞 Мульт 35мм", "apocalypse": "🌋 Апокалипсис"}


def _buttons(kb: Any) -> dict[str, str]:
    return {b.callback_data: b.text for row in kb.inline_keyboard for b in row}


def _press(ctx: Any, bot: Any) -> tuple[Any, list[str], list[tuple[str, Any]]]:
    answers: list[str] = []
    edited: list[tuple[str, Any]] = []

    class Msg:
        chat = SimpleNamespace(id=ADMIN_ID)
        photo = audio = video = None

        async def edit_text(self, text: str, reply_markup: Any = None, **_kw: Any) -> None:
            edited.append((text, reply_markup))

        async def edit_reply_markup(self, reply_markup: Any = None, **_kw: Any) -> None:
            edited.append(("", reply_markup))

        async def edit_caption(self, caption: str = "", reply_markup: Any = None, **_kw: Any) -> None:
            edited.append((caption, reply_markup))

    async def answer(text: str = "", **_kw: Any) -> None:
        answers.append(text)

    handler = vf.create_video_router(ctx).callback_query.handlers[0].callback

    async def press(data: str) -> None:
        await handler(SimpleNamespace(from_user=SimpleNamespace(id=ADMIN_ID, username="a"), data=data, message=Msg(), bot=bot, answer=answer))
        await _drain_bg()

    return press, answers, edited


def test_every_theme_is_known_everywhere() -> None:
    ib = vf._get_image_backend()
    assert set(vf._ACTIVE_NB_THEMES) == set(ib.ACTIVE_VIDEO_THEMES) == set(vf._NB_THEME_TEXT)
    in_grid = [t for row in vf._TEMPLATE_BASE_ROWS for t, _label in row]
    assert sorted(in_grid) == sorted(vf._ACTIVE_NB_THEMES)
    for theme in vf._ACTIVE_NB_THEMES:
        assert theme in store._ALLOWED_VIDEO_THEMES and vf._norm_theme(theme) == theme
        assert vf._theme_badge(theme) == ib.STYLE_PRESETS[theme]["label"]
        assert theme not in NEW or vf._THEME_PALETTES[theme]["bg0"].startswith("#0")  # тёмные стили
        assert {ib.STYLE_PRESETS[theme]["keyframes_subdir"], ib.STYLE_PRESETS[theme]["cache_subdir"]} <= set(video_gc.HEAVY_MEDIA_DIRS)


def test_buttons_with_prices_on_script_card_and_in_picker() -> None:
    script = _script()
    step1 = _buttons(vf._kb_script_edit(133, script=script))
    picker = _buttons(vf._kb_theme_picker(133, cur_theme="cartoon_35mm", origin="done", script=script))
    for theme, label in NEW.items():
        assert step1[f"vid:theme:133:{theme}"].startswith(f"{label} (~$")
        same_price = step1["vid:theme:133:cinema"].split("(")[1]
        assert step1[f"vid:theme:133:{theme}"].endswith(same_price)
    assert picker["vid:theme:133:cartoon_35mm"] == "✅ 🎞 Мульт 35мм" and picker["vid:theme:133:apocalypse"] == "🌋 Апокалипсис (~$0.24)"
    rows = [[b.callback_data.rsplit(":", 1)[1] for b in row] for row in vf._kb_theme_picker(133, script=script).inline_keyboard[:3]]
    assert rows == [["cinema", "cartoon"], ["cartoon_35mm", "true_crime"], ["apocalypse"]]
    assert any(t.startswith("🎞 Озвучка + 6 кадров") for t in _buttons(vf._kb_script_edit(133, script={**script, "theme": "cartoon_35mm"})).values())
    assert any(t.startswith("🌋 Озвучка + 6 мрачных кадров") for t in _buttons(vf._kb_script_edit(133, script={**script, "theme": "apocalypse"})).values())


@pytest.mark.asyncio
@pytest.mark.parametrize("theme", list(NEW))
async def test_switch_on_script_card_is_free_and_keeps_text(tmp_path: Path, theme: str) -> None:
    st, ctx, bot, jid, launched, wd = await _setup(tmp_path)
    press, answers, edited = _press(ctx, bot)
    before = (await st.get_video_job(jid)).script_dict()
    await press(f"vid:theme:{jid}:{theme}")
    job = await st.get_video_job(jid)
    after = job.script_dict()
    assert launched == [] and job.theme == after["theme"] == json.loads((wd / "script.json").read_text("utf-8"))["theme"] == theme
    assert after["voiceover_ru"] == before["voiceover_ru"] and [b["keyframe_prompt"] for b in after["beats"]] == [b["keyframe_prompt"] for b in before["beats"]]
    assert answers == [f"Шаблон: {NEW[theme]} ($0.00)"] and NEW[theme] in edited[-1][0]
    await press(f"vid:theme:{jid}:cartoon")
    assert (await st.get_video_job(jid)).theme == "cartoon"


@pytest.mark.asyncio
@pytest.mark.parametrize("theme", list(NEW))
@pytest.mark.parametrize("state", ["done", "preview_ready"])
async def test_switch_on_ready_video_rebuilds_frames_without_tts(tmp_path: Path, theme: str, state: str) -> None:
    st, ctx, bot, jid, launched, wd = await _setup(tmp_path, state=state)
    (wd / "voice_clean_48k.wav").write_bytes(b"RIFF0000WAVE")
    press, answers, _edited = _press(ctx, bot)
    await press(f"vid:theme:{jid}:{theme}")
    assert launched[0]["step"] == "rebuild-scene" and launched[0]["theme"] == theme and launched[0]["theme_switch"] is True
    assert "generate" not in [x["step"] for x in launched] and (await st.get_video_job(jid)).theme == theme
    assert answers[0] == f"Собираю превью в шаблоне {NEW[theme]} ($0.00 TTS)…"
    assert any(NEW[theme] in m["text"] for m in bot.sent_messages)


@pytest.mark.asyncio
async def test_unknown_theme_is_refused(tmp_path: Path) -> None:
    st, ctx, bot, jid, launched, _wd = await _setup(tmp_path)
    press, answers, _edited = _press(ctx, bot)
    await press(f"vid:theme:{jid}:paper")
    assert launched == [] and (await st.get_video_job(jid)).theme == "cartoon"
    assert all(label in answers[0] for label in NEW.values()) and len(answers[0]) <= 200


@pytest.mark.asyncio
@pytest.mark.parametrize("theme", list(NEW))
async def test_progress_message_names_the_style(tmp_path: Path, theme: str) -> None:
    st, ctx, bot, jid, launched, _wd = await _setup(tmp_path)
    await st.update_video_job(jid, theme=theme, script_json=json.dumps(_script(theme=theme), ensure_ascii=False))
    await ctx.start_preview_step(bot, ADMIN_ID, jid)
    await _drain_bg()
    first = bot.sent_messages[0]["text"]
    assert vf._NB_THEME_TEXT[theme][1] in first and "9:16 через" in first and launched[0]["theme"] == theme
