"""`Медиа N` / `ИИ N`, индикатор медиа источника и кнопка `🖼 Обложка`. Без сети и платных вызовов."""

from __future__ import annotations

import json
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from PIL import Image

import store
import video_flow as vf
from test_video_flow import ADMIN_ID, FakeBot, FakeRunner, _drain_bg, make_message


class DocBot(FakeBot):
    def __init__(self) -> None:
        super().__init__()
        self.sent_documents: list[dict] = []

    async def send_document(self, chat_id: int, document, **kwargs):
        mid = self._next_mid()
        self.sent_documents.append({"mid": mid, "chat_id": chat_id, "document": document, **kwargs})
        return SimpleNamespace(message_id=mid, chat=SimpleNamespace(id=chat_id, type="private"))


def _buttons(kb) -> dict[str, str]:
    return {b.text: b.callback_data for row in kb.inline_keyboard for b in row} if kb else {}


def _noise(path: Path, size=(540, 960)) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    Image.effect_noise(size, 70).convert("RGB").save(path)


SCRIPT = {
    "theme": "cartoon",
    "lang": "ru",
    "hud_title": "РОБОТ РАЗБУДИЛ ГОРОД",
    "voiceover_ru": "Робот нажал кнопку. Серверы вспыхнули светом. Город проснулся. Никто не понял почему.",
    "beats": [{"index": i, "title": f"S{i}", "visual": f"кадр {i}"} for i in range(1, 5)],
}


async def _setup(tmp_path: Path, *, state: str = "preview_ready", evidence: bool = True, voice: bool = True, worker=None):
    tmp_path.mkdir(exist_ok=True)
    st = store.Store(str(tmp_path / "eb.db"), str(tmp_path / "pub.jsonl"))
    await st.init()
    bot = DocBot()

    def _on_launch(kw: dict):
        extra = worker(kw) if worker else None
        if extra is not None:
            return extra
        wd = Path(kw["work_dir"])
        if kw["step"] == "render":
            out = Path(kw["request_payload"]["out_mp4"])
            out.write_bytes(b"\x00\x00\x00\x18ftypmp42" * 40)
            Image.new("RGB", (1080, 1920), (240, 235, 220)).save(wd / "cover.jpg")
            return {"ok": True, "no_veo": True, "mp4_path": str(out), "cover_path": str(wd / "cover.jpg"),
                    "render": {"duration_s": 20.0, "size_mb": 3.0, "fps": 30}}
        return {"ok": True, "step": kw["step"], "duration_s": 20.0, "cartoon_shots": 4, "scene_source": "cartoon_flux"}

    runner = FakeRunner(_on_launch)
    ctx = vf.VideoFlowContext(
        st=st, admin_id=ADMIN_ID, list_channels_cb=AsyncMock(return_value=[]), run_essay_cb=AsyncMock(),
        runner=runner, jobs_dir=tmp_path / "jobs", use_opus=False, debounce_s=0.01,
    )
    jid = await st.create_video_job(user_id=ADMIN_ID, source_text="Новость", state=state, lang="ru", theme="cartoon")
    wd = ctx.make_work_dir(jid)
    await st.update_video_job(jid, work_dir=str(wd), script_json=json.dumps(SCRIPT, ensure_ascii=False))
    (wd / "script.json").write_text(json.dumps(SCRIPT, ensure_ascii=False), encoding="utf-8")
    if voice:
        (wd / "voice_clean_48k.wav").write_bytes(b"RIFF")
    for i in range(1, 5):
        _noise(wd / "keyframes" / f"kf_{i:02d}.jpg")
    if evidence:
        shot = wd / "assets" / "auto_asset_1.png"
        _noise(shot, (1200, 675))
        (wd / "evidence_media.json").write_text(
            json.dumps({"type": "image", "path": str(shot), "url": "", "source_label": "@openai"}), encoding="utf-8"
        )
    return st, bot, runner, ctx, jid, wd


async def _say(ctx, bot, text: str) -> str:
    await ctx.handle_grouped_input([make_message(bot, text=text, mid=900)])
    await _drain_bg()
    return bot.sent_messages[-1]["text"]


def _modes(job) -> list[str]:
    return [b.get("media_mode", "ai") for b in job.script_dict()["beats"]]


@pytest.mark.asyncio
async def test_media_and_ai_commands_toggle_scene_for_free(tmp_path: Path, monkeypatch) -> None:
    monkeypatch.setattr(vf, "_is_live_cartoon_fal_enabled", lambda: True)
    st, bot, runner, ctx, jid, wd = await _setup(tmp_path)
    (wd / "final_en.mp4").write_bytes(b"old")

    await _say(ctx, bot, "Медиа 2")
    job = await st.get_video_job(jid)
    assert _modes(job) == ["ai", "source", "ai", "ai"] and job.state == "preview_ready"
    assert json.loads((wd / "script.json").read_text("utf-8"))["beats"][1]["media_mode"] == "source"
    rb = next(x for x in runner.launches if x["step"] == "rebuild-scene")
    # Доступ к fal.ai не выдаётся вовсе: все кадры уже на диске
    assert rb["request_payload"]["media_toggle"] is True and rb["request_payload"]["live_flux"] is False
    assert "target_indices" not in rb["request_payload"] and "live_flux" not in rb
    assert any("$0.00" in m["text"] and "📎" in m["text"] for m in bot.sent_messages)
    assert not (wd / "final_en.mp4").exists()
    assert job.cost_usd == 0.0

    runner.launches.clear()
    await _say(ctx, bot, "ИИ 2")
    assert _modes(await st.get_video_job(jid)) == ["ai"] * 4
    assert "target_indices" not in runner.launches[0]["request_payload"]

    runner.launches.clear()
    assert "уже в этом режиме" in await _say(ctx, bot, "ИИ 2")
    assert "вне диапазона" in await _say(ctx, bot, "Медиа 9")
    assert runner.launches == []


@pytest.mark.asyncio
async def test_ai_command_pays_only_for_its_own_missing_frame(tmp_path: Path, monkeypatch) -> None:
    monkeypatch.setattr(vf, "_is_live_cartoon_fal_enabled", lambda: True)
    st, bot, runner, ctx, jid, wd = await _setup(tmp_path)
    await _say(ctx, bot, "Медиа 2")
    (wd / "keyframes" / "kf_02.jpg").unlink()
    runner.launches.clear()
    await _say(ctx, bot, "ИИ 2")
    rb = runner.launches[0]
    assert rb["request_payload"]["target_indices"] == [2] and rb["live_flux"] is True
    assert any("~$0.04" in m["text"] for m in bot.sent_messages)

    # Пропал кадр другой сцены: ничего не запускаем и сценарий не меняем
    (wd / "keyframes" / "kf_04.jpg").unlink()
    runner.launches.clear()
    assert "#4" in await _say(ctx, bot, "Медиа 1")
    assert runner.launches == [] and _modes(await st.get_video_job(jid)) == ["ai"] * 4


@pytest.mark.asyncio
async def test_media_command_without_evidence_and_before_voice(tmp_path: Path) -> None:
    _st, bot, runner, ctx, _jid, _wd = await _setup(tmp_path / "a", evidence=False)
    assert "нет подходящего фото" in await _say(ctx, bot, "Медиа 2")
    assert runner.launches == []

    st, bot, runner, ctx, jid, _wd = await _setup(tmp_path / "b", state="script_edit", voice=False)
    card = await _say(ctx, bot, "Медиа 3")
    assert "📎 медиа источника" in card and runner.launches == []
    assert _modes(await st.get_video_job(jid)) == ["ai", "ai", "source", "ai"]


@pytest.mark.asyncio
async def test_failed_media_download_returns_scene_to_ai_frame(tmp_path: Path) -> None:
    def _worker(kw: dict):
        if kw["step"] == "rebuild-scene":
            return {"ok": True, "step": "rebuild-scene", "duration_s": 20.0, "media_fallback_scenes": [2],
                    "media_error": "видео источника не скачалось (timeout)"}
        return None

    st, bot, _runner, ctx, jid, _wd = await _setup(tmp_path, worker=_worker)
    await _say(ctx, bot, "Медиа 2")
    assert _modes(await st.get_video_job(jid)) == ["ai"] * 4
    captions = " ".join(str(m.get("text") or m.get("caption") or "") for m in [*bot.sent_messages, *bot.sent_photos])
    assert "оставлен ИИ-кадр" in captions and "timeout" in captions


@pytest.mark.asyncio
async def test_preview_card_shows_media_indicator_only_when_available(tmp_path: Path) -> None:
    for name, has_media in (("with", True), ("without", False)):
        _st, bot, _runner, ctx, jid, wd = await _setup(tmp_path / name, evidence=has_media)
        _noise(wd / "contact_sheet_12.jpg")
        await ctx._deliver_preview_bundle(bot, ADMIN_ID, jid, meta={"duration_s": 20.0, "cartoon_shots": 4}, pf={})
        cap = bot.sent_photos[-1]["caption"]
        assert ("📎 Есть медиа источника" in cap) is has_media
        assert ("Медиа 2" in cap) is has_media and ("ИИ 2" in cap) is has_media
        assert vf._fits_telegram_html_caption(cap)


@pytest.mark.asyncio
async def test_cover_button_appears_after_render_and_sends_file(tmp_path: Path) -> None:
    st, bot, _runner, ctx, jid, wd = await _setup(tmp_path)
    assert await ctx.start_render_step(bot, ADMIN_ID, jid, no_veo=True, animate_scenes=[])
    await _drain_bg()
    assert (await st.get_video_job(jid)).state == "done"
    buttons = _buttons(bot.sent_videos[-1]["reply_markup"])
    assert buttons["🖼 Обложка"] == f"vid:cover:{jid}"

    handler = vf.create_video_router(ctx).callback_query.handlers[0].callback
    answers: list[tuple[str, bool]] = []

    async def _click(uid: int = ADMIN_ID) -> None:
        async def _answer(text: str = "", show_alert: bool = False, **_kw):
            answers.append((text, show_alert))

        await handler(SimpleNamespace(
            from_user=SimpleNamespace(id=uid, username=None), data=f"vid:cover:{jid}", bot=bot, answer=_answer,
            message=SimpleNamespace(chat=SimpleNamespace(id=uid, type="private"), message_id=5),
        ))

    await _click()
    doc = bot.sent_documents[-1]
    assert Path(doc["document"].path) == wd / "cover.jpg" and doc["document"].filename == f"cover_{jid}.jpg"

    await _click(uid=ADMIN_ID + 1)  # посторонний не получает файл
    (wd / "cover.jpg").unlink()
    await _click()
    assert len(bot.sent_documents) == 1 and answers[-1][1] is True
    assert "🖼 Обложка" not in _buttons(vf._kb_done(jid))


def test_paid_presets_skip_media_scenes(tmp_path: Path) -> None:
    shots = [{"index": i, "veo_seconds": 4, "beat_dur_s": 4.0} for i in range(1, 5)]
    shots[1]["media_mode"] = "source"
    (tmp_path / "story_data.json").write_text(json.dumps({"cartoon_plan": {"shots": shots}}), encoding="utf-8")
    job = SimpleNamespace(work_dir=str(tmp_path), script_dict=lambda: SCRIPT)
    summary = vf._load_job_motion_plan_summary(job)
    assert summary["n_cards"] == 1 and summary["full_indices"] == [1, 3, 4] and 2 not in summary["rhythm_indices"]
    kb = vf._kb_preview_ready(1, veo_est_cost_usd=0.9, n_shots=4, rhythm_count=2, n_cards=1)
    assert any("(3/4" in t for t in _buttons(kb)) and any("$0.12" in t for t in _buttons(kb))


@pytest.mark.asyncio
@pytest.mark.parametrize("words,kept", [(11, True), (12, False)])
async def test_cached_i2v_clip_tolerates_scene_breath(tmp_path: Path, words: int, kept: bool) -> None:
    """4-секундный клип покрывает 4.6с речи; 11 слов (5.0с) влезают только с учётом микро-паузы 0.2с и запаса."""
    st, bot, _runner, ctx, _jid, wd = await _setup(tmp_path)
    veo_s = 4.18
    (wd / "story_data.json").write_text(
        json.dumps({"cartoon_plan": {"shots": [{"index": i, "veo_seconds": veo_s} for i in range(1, 5)]}}), encoding="utf-8"
    )
    clip = wd / "veo_clips" / "clip_02.mp4"
    clip.parent.mkdir()
    clip.write_bytes(b"clip")
    assert veo_s * 1.15 < 11 / 2.2 <= veo_s * 1.15 + vf.SCENE_BREATH_S < 12 / 2.2
    await _say(ctx, bot, "Сцена 2: " + " ".join(["слово"] * (words - 1) + ["конец."]))
    assert clip.exists() is kept
