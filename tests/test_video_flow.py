"""Zero-cost ($0.00 TTS) unit & integration tests for essayist-bot video_flow & Store.video_jobs."""

from __future__ import annotations

import asyncio
import json
import sys
from dataclasses import dataclass
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

import store
import video_flow as vf


ADMIN_ID = 777001


class FakeBot:
    def __init__(self) -> None:
        self.sent_messages: list[dict] = []
        self.sent_audios: list[dict] = []
        self.sent_photos: list[dict] = []
        self.sent_videos: list[dict] = []
        self._mid = 100

    def _next_mid(self) -> int:
        self._mid += 1
        return self._mid

    async def send_message(self, chat_id: int, text: str, **kwargs):
        mid = self._next_mid()
        self.sent_messages.append({"mid": mid, "chat_id": chat_id, "text": text, **kwargs})
        return SimpleNamespace(message_id=mid, chat=SimpleNamespace(id=chat_id, type="private"))

    async def send_audio(self, chat_id: int, audio, **kwargs):
        mid = self._next_mid()
        self.sent_audios.append({"mid": mid, "chat_id": chat_id, "audio": audio, **kwargs})
        return SimpleNamespace(message_id=mid, chat=SimpleNamespace(id=chat_id, type="private"))

    async def send_photo(self, chat_id: int, photo, **kwargs):
        mid = self._next_mid()
        self.sent_photos.append({"mid": mid, "chat_id": chat_id, "photo": photo, **kwargs})
        return SimpleNamespace(message_id=mid, chat=SimpleNamespace(id=chat_id, type="private"))

    async def send_video(self, chat_id: int, video, **kwargs):
        mid = self._next_mid()
        self.sent_videos.append({"mid": mid, "chat_id": chat_id, "video": video, **kwargs})
        return SimpleNamespace(message_id=mid, chat=SimpleNamespace(id=chat_id, type="private"))

    async def download(self, file_obj, destination: Path):
        Path(destination).write_bytes(b"\xff\xd8\xff\xe0FAKEJPEG")


def make_message(
    bot: FakeBot,
    *,
    text: str | None = None,
    caption: str | None = None,
    uid: int = ADMIN_ID,
    chat_type: str = "private",
    mid: int = 1,
    forward: bool = False,
    reply_mid: int | None = None,
    has_photo: bool = False,
    media_group_id: str | None = None,
):
    answers: list[dict] = []

    async def _answer(txt: str, **kwargs):
        m_id = bot._next_mid()
        rec = {"mid": m_id, "text": txt, **kwargs}
        answers.append(rec)
        bot.sent_messages.append({"mid": m_id, "chat_id": uid, "text": txt, **kwargs})
        return SimpleNamespace(message_id=m_id, chat=SimpleNamespace(id=uid, type=chat_type))

    msg = SimpleNamespace(
        bot=bot,
        message_id=mid,
        from_user=SimpleNamespace(id=uid),
        chat=SimpleNamespace(id=uid, type=chat_type),
        text=text,
        caption=caption,
        photo=[SimpleNamespace(file_id=f"ph_{mid}")] if has_photo else None,
        audio=None,
        video=None,
        media_group_id=media_group_id,
        forward_origin=SimpleNamespace(type="channel") if forward else None,
        reply_to_message=SimpleNamespace(message_id=reply_mid) if reply_mid is not None else None,
        answer=_answer,
        _answers=answers,
    )
    return msg


class FakeRunner(vf.SystemdWorkerRunner):
    def __init__(self, handler_fn=None) -> None:
        super().__init__(poll_interval_s=0.01)
        self.launches: list[dict] = []
        self.stopped: list[str] = []
        self.active_units: set[str] = set()
        self.handler_fn = handler_fn

    async def launch(self, **kwargs) -> None:
        self.launches.append(kwargs)
        if self.handler_fn is not None:
            res = self.handler_fn(kwargs)
            if res is not None:
                rp: Path = kwargs["result_path"]
                rp.parent.mkdir(parents=True, exist_ok=True)
                rp.write_text(json.dumps(res, ensure_ascii=False), encoding="utf-8")

    async def is_active(self, unit_name: str) -> bool:
        return unit_name in self.active_units

    async def stop(self, unit_name: str) -> None:
        self.stopped.append(unit_name)
        self.active_units.discard(unit_name)


@dataclass
class FakeChannel:
    channel_id: int
    title: str
    niche: str


async def _drain_bg() -> None:
    for _ in range(10):
        pending = [t for t in list(vf._BG_TASKS) if not t.done()]
        if not pending:
            return
        await asyncio.gather(*pending, return_exceptions=True)


def test_build_systemd_run_cmd_isolation_and_no_live_tts_under_pytest(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    fake_env = tmp_path / "video.env"
    fake_env.write_text("ELEVENLABS_API_KEY=x\n", encoding="utf-8")
    monkeypatch.setattr(vf, "VIDEO_ENV_FILE", fake_env)

    # Chromium step -> PrivateNetwork=yes and NO EnvironmentFile!
    cmd_render = vf.build_systemd_run_cmd(
        unit_name="essvid-1-render-1",
        step="render",
        work_dir=tmp_path,
        request_path=tmp_path / "req.json",
        result_path=tmp_path / "res.json",
        private_network=True,
        memory_max="1024M",
    )
    assert "--wait" not in cmd_render
    assert "--collect" in cmd_render
    assert "PrivateNetwork=yes" in cmd_render
    assert "ProtectSystem=strict" in cmd_render
    assert "NoNewPrivileges=yes" in cmd_render
    assert "OOMScoreAdjust=200" in cmd_render
    assert "MemoryMax=1024M" in cmd_render
    assert not any("EnvironmentFile=" in x for x in cmd_render)

    # Network step -> PrivateNetwork=no, EnvironmentFile present, --live-tts blocked under pytest!
    cmd_pgen = vf.build_systemd_run_cmd(
        unit_name="essvid-1-pgen-1",
        step="preview-gen",
        work_dir=tmp_path,
        request_path=tmp_path / "req.json",
        result_path=tmp_path / "res.json",
        private_network=False,
        live_tts=True,
        memory_max="768M",
    )
    assert "PrivateNetwork=no" in cmd_pgen
    assert f"EnvironmentFile={fake_env}" in cmd_pgen
    assert "--live-tts" not in cmd_pgen


@pytest.mark.asyncio
async def test_choose_format_v_e_branches_and_non_admin_ignored(tmp_path: Path) -> None:
    st = store.Store(str(tmp_path / "eb.db"))
    await st.init()
    bot = FakeBot()
    essay_calls: list[tuple] = []

    async def _run_essay(msg, uid, cid, txt):
        essay_calls.append((uid, cid, txt))

    def _on_launch(kw):
        if kw["step"] == "script":
            return {
                "ok": True,
                "step": "script",
                "script": {
                    "voiceover_ru": "В НАСА винят старую память. В сети шутят про симуляцию.",
                    "hud_title": "TEST // SIGNAL",
                    "beats": [{"index": 1, "title": "HOOK", "visual": "pulse", "sfx_hint": "whoosh"}],
                },
            }
        return {"ok": True}

    runner = FakeRunner(_on_launch)
    chans = [FakeChannel(10, "Crypto Noir", "crypto"), FakeChannel(20, "AI Pulse", "ai")]
    ctx = vf.VideoFlowContext(
        st=st,
        admin_id=ADMIN_ID,
        list_channels_cb=AsyncMock(return_value=chans),
        run_essay_cb=_run_essay,
        runner=runner,
        jobs_dir=tmp_path / "vjobs",
        debounce_s=0.03,
        use_opus=False,
    )

    # 1. Не-админ игнорируется ($0)
    m_other = make_message(bot, text="чужой текст", uid=999999)
    await ctx.handle_grouped_input([m_other])
    assert len(bot.sent_messages) == 0

    # 2. Обычный вход админа -> choose_format ($0) с 3 кнопками
    m_in = make_message(bot, text="Кит вывел $300M в эфире.", mid=10)
    await ctx.handle_grouped_input([m_in])
    j1 = await st.get_video_job(1)
    assert j1 is not None and j1.state == "choose_format"
    kb = m_in._answers[-1]["reply_markup"]
    btn_texts = [b.text for row in kb.inline_keyboard for b in row]
    assert any("Видеоролик" in t for t in btn_texts)
    assert any("Разбор-эссе" in t for t in btn_texts)
    assert any("Отмена" in t for t in btn_texts)

    # 3. Префикс `/v` -> сразу в ветку видео (Шаг 1)
    m_v = make_message(bot, text="/v Взлом моста на 50 млн", mid=11)
    await ctx.handle_grouped_input([m_v])
    await _drain_bg()
    j2 = await st.get_video_job(2)
    assert j2 is not None and j2.state == "script_edit"
    assert runner.launches[-1]["step"] == "script"

    # 4. Префикс `/e` при 2 каналах -> выбор канала (без запуска видео!)
    m_e = make_message(bot, text="/e Новая модель OpenAI", mid=12)
    await ctx.handle_grouped_input([m_e])
    assert len(essay_calls) == 0
    ekb = m_e._answers[-1]["reply_markup"]
    assert any(b.callback_data == "vid:ech:3:10" for row in ekb.inline_keyboard for b in row)

    # 5. `/e` при 1 канале -> сразу run_essay_cb
    ctx.list_channels_cb = AsyncMock(return_value=[chans[0]])
    m_e1 = make_message(bot, text="/e Короткая тема", mid=13)
    await ctx.handle_grouped_input([m_e1])
    assert essay_calls == [(ADMIN_ID, 10, "Короткая тема")]

    # 6. Другие слэш-команды (`/start`, `/essay`, `/costs`) НЕ перехватываются
    before_cnt = len(bot.sent_messages)
    await ctx.handle_grouped_input([make_message(bot, text="/costs 7", mid=14)])
    assert len(bot.sent_messages) == before_cnt


@pytest.mark.asyncio
async def test_media_group_debounce_forward_reply_and_noise_protection(tmp_path: Path) -> None:
    st = store.Store(str(tmp_path / "eb.db"))
    await st.init()
    bot = FakeBot()

    def _on_launch(kw):
        return {
            "ok": True,
            "step": "script",
            "script": {"voiceover_ru": "В НАСА винят память.", "hud_title": "T", "beats": []},
        }

    runner = FakeRunner(_on_launch)
    ctx = vf.VideoFlowContext(
        st=st,
        admin_id=ADMIN_ID,
        list_channels_cb=AsyncMock(return_value=[]),
        run_essay_cb=AsyncMock(),
        runner=runner,
        jobs_dir=tmp_path / "vjobs",
        debounce_s=0.05,
        use_opus=False,
    )
    # Имитируем пересланный альбом из 3 фото с `/v` на первом фото
    router = vf.create_video_router(ctx)
    # Берём хэндлер on_admin_incoming (последний message handler)
    on_inc = router.message.handlers[-1].callback
    m1 = make_message(bot, caption="/v Утечка скринов", mid=21, forward=True, has_photo=True, media_group_id="grp9")
    m2 = make_message(bot, mid=22, forward=True, has_photo=True, media_group_id="grp9")
    m3 = make_message(bot, mid=23, forward=True, has_photo=True, media_group_id="grp9")
    await on_inc(m1)
    await on_inc(m2)
    await on_inc(m3)
    await asyncio.sleep(0.12)
    await _drain_bg()

    j1 = await st.get_video_job(1)
    assert j1 is not None and j1.state == "script_edit"
    assert len(j1.media_paths()) == 3
    assert await st.get_video_job(2) is None  # строго ОДНА задача, не 3!

    # Короткое «ок» без reply не портит активную задачу
    launches_before = len(runner.launches)
    await ctx.handle_grouped_input([make_message(bot, text="ок", mid=24)])
    assert len(runner.launches) == launches_before

    # Пересланный пост при активной задаче ВСЕГДА создаёт новую задачу (`choose_format`)
    await ctx.handle_grouped_input([make_message(bot, text="Другой пост", mid=25, forward=True)])
    j2 = await st.get_video_job(2)
    assert j2 is not None and j2.state == "choose_format"

    # Reply на карточку j1 с `Текст: ...` правит именно j1 дословно
    await ctx.handle_grouped_input([
        make_message(bot, text="Текст: Новый дословный скрипт.", mid=26, reply_mid=j1.card_msg_id)
    ])
    await _drain_bg()
    assert runner.launches[-1]["request_payload"]["literal_text"] == "Новый дословный скрипт."


@pytest.mark.asyncio
async def test_preview_self_repair_revoice_yaml_and_costs(tmp_path: Path) -> None:
    st = store.Store(str(tmp_path / "eb.db"))
    await st.init()
    bot = FakeBot()

    ov = tmp_path / "ov.yaml"
    ov.write_text("schema: ru_stress_overrides_v2\nwords:\n  - винЯт\nhomographs:\n  - сети\n", encoding="utf-8")

    sheet_calls = {"n": 0}

    def _on_launch(kw):
        wd: Path = kw["work_dir"]
        step = kw["step"]
        if step == "preview-gen":
            mp3 = wd / "preview_audio.mp3"
            mp3.write_bytes(b"ID3MOCK")
            return {
                "ok": True, "step": "preview-gen", "cost_usd": 0.04, "tts_chars": 360,
                "duration_s": 22.0, "trim_start_s": 0.0, "acutes_count": 4,
                "scene_source": "opus", "preview_mp3": str(mp3),
                "tts_path": str(mp3), "align_path": str(wd / "a.json"),
                "loudness": {"measured_lufs": -14.1, "measured_lra": 1.8, "measured_true_peak_dbfs": -1.5},
            }
        if step == "preflight-sheet":
            sheet_calls["n"] += 1
            jpg = wd / "contact_sheet_12.jpg"
            jpg.write_bytes(b"\xff\xd8\xff\xe0SHEET")
            if sheet_calls["n"] == 1:
                return {"ok": False, "step": "preflight-sheet", "sheet_path": str(jpg), "preflight": {"errors": ["pageerror:x is not defined"]}}
            return {"ok": True, "step": "preflight-sheet", "sheet_path": str(jpg), "preflight": {"errors": [], "warnings": [], "max_subs": 1, "beat_mad": [{"mad": 4.2}]}}
        if step == "repair-scene":
            return {"ok": True, "step": "repair-scene", "scene_source": "opus_repaired"}
        if step == "revoice":
            import sys
            tw = str(vf.TWIDGEST_ROOT)
            if tw not in sys.path:
                sys.path.insert(0, tw)
            from core.canvas_story_engine import append_stress_override_safe
            spec = kw["request_payload"]["stress_spec"]
            ov_res = append_stress_override_safe(spec, overrides_path=ov)
            j_ov = dict(kw["request_payload"].get("job_overrides") or {})
            if ov_res["scope"] == "job_only":
                j_ov[ov_res["key"]] = ov_res["stressed"]
            mp3 = wd / "preview_audio.mp3"
            mp3.write_bytes(b"ID3MOCK2")
            return {
                "ok": True, "step": "revoice", "cost_usd": 0.02, "tts_chars": 180,
                "duration_s": 21.8, "warp_match_ratio": 0.98, "needs_full_preview": False,
                "override_result": ov_res, "job_overrides": j_ov,
                "preview_mp3": str(mp3), "tts_path": str(mp3), "align_path": str(wd / "a.json"),
            }
        return {"ok": True}

    runner = FakeRunner(_on_launch)
    ctx = vf.VideoFlowContext(
        st=st, admin_id=ADMIN_ID,
        list_channels_cb=AsyncMock(return_value=[]),
        run_essay_cb=AsyncMock(),
        runner=runner,
        jobs_dir=tmp_path / "vjobs",
        overrides_path=ov,
        use_opus=False,
    )
    jid = await st.create_video_job(user_id=ADMIN_ID, source_text="src", state="script_edit")
    await st.update_video_job(
        jid,
        script_json=json.dumps({"voiceover_ru": "В НАСА винят память, а в сети шутят.", "hud_title": "X", "beats": []}),
    )

    assert await ctx.start_preview_step(bot, ADMIN_ID, jid) is True
    await _drain_bg()
    job = await st.get_video_job(jid)
    assert job is not None and job.state == "preview_ready"
    assert job.scene_source == "opus_repaired"
    assert [x["step"] for x in runner.launches] == ["preview-gen", "preflight-sheet", "repair-scene", "preflight-sheet"]
    assert len(bot.sent_audios) == 1 and len(bot.sent_photos) == 1

    # Фикс не-омографа `пАмять` -> пишется в YAML и вызывает revoice (БЕЗ preview-gen!)
    await ctx.handle_grouped_input([make_message(bot, text="пАмять", mid=40, reply_mid=job.card_msg_id)])
    await _drain_bg()
    assert runner.launches[-1]["step"] == "revoice"
    assert "- пАмять" in ov.read_text("utf-8")

    # Фикс омографа `сетИ` -> только job_overrides, глобальный YAML чист!
    job_now = await st.get_video_job(jid)
    assert job_now is not None
    await ctx.handle_grouped_input([make_message(bot, text="сетИ", mid=41, reply_mid=job_now.card_msg_id)])
    await _drain_bg()
    assert "сетИ" not in ov.read_text("utf-8")
    job_after = await st.get_video_job(jid)
    assert job_after is not None and job_after.job_overrides().get("сети") == "сети\u0301"

    # Расходы TTS честно учтены в essay_costs(kind='video_tts'), не искажая essay costs_since()
    assert await st.costs_since("2020-01-01") == []
    vc = await st.video_costs_since("2020-01-01")
    assert vc["runs"] == 3 and vc["chars"] == 720
    assert abs(vc["cost_usd"] - 0.08) < 1e-6


@pytest.mark.asyncio
async def test_atomic_double_click_guard_and_restart_recovery(tmp_path: Path) -> None:
    st = store.Store(str(tmp_path / "eb.db"))
    await st.init()
    bot = FakeBot()

    j1 = await st.create_video_job(user_id=ADMIN_ID, source_text="a", state="preview_ready")
    j2 = await st.create_video_job(user_id=ADMIN_ID, source_text="b", state="preview_ready")

    # Двойной клик по одной задаче -> проходит ровно 1 переход!
    r1, r2 = await asyncio.gather(
        st.claim_video_job_transition(j1, ("preview_ready",), "rendering"),
        st.claim_video_job_transition(j1, ("preview_ready",), "rendering"),
    )
    assert sum(1 for r in (r1, r2) if r[0]) == 1

    # Вторая задача блокируется глобальным busy:<j1>
    ok2, _, reason2 = await st.claim_video_job_transition(j2, ("preview_ready",), "rendering")
    assert ok2 is False and reason2 == f"busy:{j1}"

    # Блокер Opus #1: `vid:edit` НЕ МОЖЕТ сбросить `rendering` обратно в `script_edit`!
    router = vf.create_video_router(
        vf.VideoFlowContext(
            st=st, admin_id=ADMIN_ID,
            list_channels_cb=AsyncMock(return_value=[]),
            run_essay_cb=AsyncMock(),
            runner=FakeRunner(),
            jobs_dir=tmp_path / "vjobs",
        )
    )
    cb_handler = router.callback_query.handlers[0].callback
    cq_ans = AsyncMock()
    fake_cq = SimpleNamespace(
        data=f"vid:edit:{j1}",
        from_user=SimpleNamespace(id=ADMIN_ID),
        bot=bot,
        message=SimpleNamespace(chat=SimpleNamespace(id=ADMIN_ID)),
        answer=cq_ans,
    )
    await cb_handler(fake_cq)
    assert (await st.get_video_job(j1)).state == "rendering"
    assert cq_ans.await_args.kwargs.get("show_alert") is True

    # Восстановление после рестарта:
    # j1: unit мёртв, result.json НЕТ -> мягкий откат в preview_ready
    wd1 = tmp_path / "w1"; wd1.mkdir()
    await st.update_video_job(j1, work_dir=str(wd1), sheet_path=str(wd1 / "s.jpg"), unit_name="essvid-1-render-1", result_path=str(wd1 / "missing.json"))

    # j2: unit завершился, result.json ok=True + MP4 готов -> финализация в done + send_video!
    wd2 = tmp_path / "w2"; wd2.mkdir()
    mp4 = wd2 / "out.mp4"; mp4.write_bytes(b"\x00\x00\x00\x18ftypmp42")
    res2 = wd2 / "res.json"
    res2.write_text(json.dumps({"ok": True, "step": "render", "mp4_path": str(mp4), "render": {"duration_s": 20.0, "size_mb": 10.2, "fps": 30, "elapsed_s": 85.0, "render_fps": 7.1}}), encoding="utf-8")
    await st.update_video_job(j2, state="rendering", work_dir=str(wd2), unit_name="essvid-2-render-1", result_path=str(res2))

    # j3: unit ещё active -> reattach, затем появляется result.json -> done!
    j3 = await st.create_video_job(user_id=ADMIN_ID, source_text="c", state="rendering")
    wd3 = tmp_path / "w3"; wd3.mkdir()
    mp4_3 = wd3 / "out3.mp4"; mp4_3.write_bytes(b"\x00\x00\x00\x18ftypmp42")
    res3 = wd3 / "res3.json"
    await st.update_video_job(j3, work_dir=str(wd3), unit_name="essvid-3-render-1", result_path=str(res3))

    runner = FakeRunner()
    runner.active_units.add("essvid-3-render-1")
    ctx = vf.VideoFlowContext(
        st=st, admin_id=ADMIN_ID,
        list_channels_cb=AsyncMock(return_value=[]),
        run_essay_cb=AsyncMock(),
        runner=runner,
        jobs_dir=tmp_path / "vjobs",
    )

    rep = await ctx.recover_inflight_jobs(bot)
    actions = {x["job_id"]: x["action"] for x in rep}
    assert actions[j1] == "rolled_back:preview_ready"
    assert actions[j2] == "finalized_ready_result"
    assert actions[j3] == "reattached_active"

    # Эмулируем завершение j3
    await asyncio.sleep(0.03)
    res3.write_text(json.dumps({"ok": True, "step": "render", "mp4_path": str(mp4_3), "render": {"duration_s": 18.0, "size_mb": 9.1, "fps": 30, "elapsed_s": 70.0, "render_fps": 7.5}}), encoding="utf-8")
    runner.active_units.discard("essvid-3-render-1")
    await _drain_bg()

    assert (await st.get_video_job(j1)).state == "preview_ready"
    assert (await st.get_video_job(j2)).state == "done"
    assert (await st.get_video_job(j3)).state == "done"
    assert len(bot.sent_videos) == 2
