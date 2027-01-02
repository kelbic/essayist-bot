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


@pytest.mark.asyncio
async def test_needs_source_text_ux_auto_assets_and_retry_buttons(tmp_path: Path) -> None:
    st = store.Store(str(tmp_path / "eb.db"))
    await st.init()
    bot = FakeBot()

    auto_img = tmp_path / "auto_0.jpg"
    auto_img.write_bytes(b"\xff\xd8\xff\xe0AUTO")
    script_attempt = {"n": 0}

    def _on_launch(kw):
        step = kw["step"]
        if step == "script":
            script_attempt["n"] += 1
            if script_attempt["n"] == 1:
                return {
                    "ok": False,
                    "status": "needs_source_text",
                    "step": "script",
                    "error": "Не удалось вытащить текст по ссылке",
                    "unfurl": {"failed_urls": [{"url": "https://x.com/a/status/1", "reason": "fxtwitter:HTTP 404"}]},
                }
            if script_attempt["n"] == 2:
                return {"ok": False, "step": "script", "error": "temporary timeout"}
            return {
                "ok": True,
                "status": "ok",
                "step": "script",
                "script": {"voiceover_ru": "Текст собран после ответа.", "hud_title": "X // OK", "beats": []},
                "unfurl": {"unfurled_count": 1, "summary": "@alice (fxtwitter) · 420 симв. · 🖼 1 фото"},
                "downloaded_assets": [str(auto_img)],
            }
        if step == "preview-gen":
            return {"ok": False, "step": "preview-gen", "error": "tts blip"}
        return {"ok": True}

    runner = FakeRunner(_on_launch)
    ctx = vf.VideoFlowContext(
        st=st, admin_id=ADMIN_ID,
        list_channels_cb=AsyncMock(return_value=[]),
        run_essay_cb=AsyncMock(),
        runner=runner,
        jobs_dir=tmp_path / "vjobs",
        use_opus=False,
    )
    router = vf.create_video_router(ctx)
    cb_handler = router.callback_query.handlers[0].callback

    # 1. `/v <закрытая ссылка>` -> state='needs_source_text', 🔒 сообщение + кнопка vid:retry:1:script
    await ctx.handle_grouped_input([make_message(bot, text="/v https://x.com/a/status/1", mid=1)])
    await _drain_bg()
    j1 = await st.get_video_job(1)
    assert j1 is not None and j1.state == "needs_source_text"
    last_msg = bot.sent_messages[-1]
    assert "🔒" in last_msg["text"]
    cb_datas = [b.callback_data for row in last_msg["reply_markup"].inline_keyboard for b in row]
    assert "vid:retry:1:script" in cb_datas

    # 2. Голый скриншот без текста -> сохраняет фото в ASSETS[], остаётся в needs_source_text и просит 1-2 фразы
    await ctx.handle_grouped_input([make_message(bot, has_photo=True, mid=2, reply_mid=j1.card_msg_id)])
    j1_img = await st.get_video_job(1)
    assert j1_img is not None and j1_img.state == "needs_source_text" and len(j1_img.media_paths()) == 1

    # 3. Обычная ошибка script (attempt 2) -> кнопка 🔄 Повторить шаг (vid:retry:1:script)
    await ctx.handle_grouped_input([make_message(bot, text="Полный текст поста вручную.", mid=3, reply_mid=j1_img.card_msg_id)])
    await _drain_bg()
    err_msg = bot.sent_messages[-1]
    assert "temporary timeout" in err_msg["text"]
    assert any(b.callback_data == "vid:retry:1:script" for row in err_msg["reply_markup"].inline_keyboard for b in row)

    # 4. Нажатие `vid:retry:1:script` -> успех (attempt 3) и подпись unfurl
    # (для проверки auto_assets очистим media_json перед retry)
    await st.update_video_job(1, media_json="[]")
    fake_cq = SimpleNamespace(
        data="vid:retry:1:script",
        from_user=SimpleNamespace(id=ADMIN_ID),
        bot=bot,
        message=SimpleNamespace(chat=SimpleNamespace(id=ADMIN_ID)),
        answer=AsyncMock(),
    )
    await cb_handler(fake_cq)
    await _drain_bg()
    j1_ok = await st.get_video_job(1)
    assert j1_ok is not None and j1_ok.state == "script_edit"
    assert j1_ok.media_paths() == [str(auto_img)]
    assert "@alice" in bot.sent_messages[-1]["text"]

    # 5. Сбой preview -> оставляет кнопку vid:retry:1:preview
    assert await ctx.start_preview_step(bot, ADMIN_ID, 1) is True
    await _drain_bg()
    perr = bot.sent_messages[-1]
    assert any(b.callback_data == "vid:retry:1:preview" for row in perr["reply_markup"].inline_keyboard for b in row)


@pytest.mark.asyncio
async def test_essay_branch_unfurls_url_and_preserves_quota_on_dead_link(monkeypatch: pytest.MonkeyPatch) -> None:
    import bot as eb_bot

    fake_ch = SimpleNamespace(channel_id=10, title="AI", niche="ai", target_chat_id=-1001, user_id=ADMIN_ID)
    monkeypatch.setattr(eb_bot, "_resolve_channel", AsyncMock(return_value=(fake_ch, True)))
    quota_mock = AsyncMock(return_value=(True, ""))
    monkeypatch.setattr(eb_bot, "_quota_take", quota_mock)
    gen_mock = AsyncMock()
    monkeypatch.setattr(eb_bot, "_generate_with_crosslink", gen_mock)

    bot_fake = FakeBot()
    msg_dead = make_message(bot_fake, text="/e https://x.com/dead/status/1")
    dead_unf = SimpleNamespace(needs_source_text=True, items=[], enriched_text="", primary_author="", primary_url="", summary="")
    monkeypatch.setattr(eb_bot, "_unfurl_source_sync", lambda raw, db: dead_unf)

    await eb_bot._run_custom_essay_for_channel(msg_dead, ADMIN_ID, 10, "https://x.com/dead/status/1")
    assert quota_mock.await_count == 0
    assert gen_mock.await_count == 0
    assert "🔒" in msg_dead._answers[-1]["text"]

    # Успешная распаковка -> в _generate_with_crosslink уходит enriched_text и author
    ok_unf = SimpleNamespace(
        needs_source_text=False,
        items=[SimpleNamespace(provider="fxtwitter")],
        enriched_text="[ПОСТ В X] Полный текст твита про ИИ.",
        primary_author="gavinlweinberg",
        primary_url="https://x.com/gavinlweinberg/status/2130010968424157291",
        summary="@gavinlweinberg (fxtwitter) · 2885 симв.",
    )
    monkeypatch.setattr(eb_bot, "_unfurl_source_sync", lambda raw, db: ok_unf)
    monkeypatch.setattr(
        eb_bot,
        "_generate_with_crosslink",
        AsyncMock(return_value=SimpleNamespace(ok=False, error="stop_after_check", infra_error=False, total_searches=0, tokens_in=0, tokens_out=0, cost_usd=0.0)),
    )
    monkeypatch.setattr(eb_bot.st, "record_cost", AsyncMock())
    monkeypatch.setattr(eb_bot.st, "refund_essay", AsyncMock())
    msg_ok = make_message(bot_fake, text="/e https://x.com/gavinlweinberg/status/2130010968424157291")
    await eb_bot._run_custom_essay_for_channel(msg_ok, ADMIN_ID, 10, "https://x.com/gavinlweinberg/status/2130010968424157291")
    kw = eb_bot._generate_with_crosslink.await_args.kwargs
    assert kw["tweet_text"] == "[ПОСТ В X] Полный текст твита про ИИ."
    assert kw["author"] == "gavinlweinberg"
    assert quota_mock.await_count == 1


@pytest.mark.asyncio
async def test_scene_failed_rebuild_reroll_and_short_osint(tmp_path: Path) -> None:
    db_path = str(tmp_path / "essayist.db")
    st = store.Store(db_path)
    await st.init()
    bot = FakeBot()

    launched: list[dict] = []

    class FakeRunner:
        def __init__(self) -> None:
            self._results: dict[str, dict] = {}

        async def launch(
            self,
            *,
            unit_name: str,
            step: str,
            work_dir: Path,
            request_payload: dict,
            result_path: Path,
            private_network: bool,
            live_tts: bool = False,
            memory_max: str = "1024M",
            runtime_max_sec: int = 480,
        ) -> None:
            launched.append(
                {
                    "unit_name": unit_name,
                    "step": step,
                    "payload": request_payload,
                    "live_tts": live_tts,
                    "private_network": private_network,
                    "runtime_max_sec": runtime_max_sec,
                }
            )
            work_dir.mkdir(parents=True, exist_ok=True)
            if step == "script":
                res = {
                    "ok": True,
                    "status": "ok",
                    "step": "script",
                    "osint_enriched": bool(request_payload.get("osint_brief")),
                    "script": {
                        "voiceover_ru": "Короткий сценарий с проверенной фактурой.",
                        "hud_title": "ANTHROPIC",
                        "beats": [{"index": 1, "title": "HOOK", "visual": "график", "sfx_hint": "ping"}],
                    },
                    "cost_usd": 0.0,
                }
            elif step == "preview-gen":
                # Кэшируем voice_clean_48k.wav и возвращаем честный scene_failed (без fallback!)
                (work_dir / "voice_clean_48k.wav").write_bytes(b"RIFFmock")
                res = {
                    "ok": False,
                    "status": "scene_failed",
                    "audio_cached": True,
                    "step": "preview-gen",
                    "error": "Opus TimeoutExpired after retry",
                    "cost_usd": 0.035,
                    "tts_chars": 320,
                    "tts_path": str(work_dir / "tts_raw.mp3"),
                    "align_path": str(work_dir / "tts_align.json"),
                }
            elif step == "rebuild-scene":
                mp3 = work_dir / "preview_audio.mp3"
                mp3.write_bytes(b"ID3mock")
                res = {
                    "ok": True,
                    "status": "ok",
                    "audio_cached": True,
                    "step": "rebuild-scene",
                    "cost_usd": 0.0,
                    "tts_chars": 0,
                    "duration_s": 21.5,
                    "trim_start_s": 0.0,
                    "acutes_count": 3,
                    "preview_mp3": str(mp3),
                    "scene_source": "opus",
                }
            elif step == "preflight-sheet":
                sheet = work_dir / "contact_sheet_12.jpg"
                sheet.write_bytes(b"\xff\xd8\xffmock")
                res = {
                    "ok": True,
                    "step": "preflight-sheet",
                    "sheet_path": str(sheet),
                    "preflight": {"ok": True, "errors": [], "beat_mad": [{"mad": 4.2}], "max_subs": 1},
                }
            elif step == "revoice":
                mp3 = work_dir / "preview_audio.mp3"
                mp3.write_bytes(b"ID3reroll")
                res = {
                    "ok": True,
                    "step": "revoice",
                    "mode": "reroll",
                    "seed": request_payload.get("seed"),
                    "cost_usd": 0.031,
                    "tts_chars": 310,
                    "duration_s": 22.1,
                    "warp_match_ratio": 0.98,
                    "needs_full_preview": False,
                    "override_result": None,
                    "preview_mp3": str(mp3),
                }
            else:
                res = {"ok": True}
            self._results[unit_name] = res
            result_path.write_text(json.dumps(res), encoding="utf-8")

        async def wait_result(self, unit_name: str, result_path: Path, *, max_wait_s: float = 640.0) -> dict:
            return self._results[unit_name]

        async def is_active(self, unit_name: str) -> bool:
            return False

        async def stop(self, unit_name: str) -> None:
            pass

    enrich_calls: list[str] = []

    async def fake_enrich(text: str) -> tuple[str, float, int, int]:
        enrich_calls.append(text)
        return ("- Факт 1: доля $50M\nИсточники:\n- https://example.com/a", 0.0028, 400, 120)

    runner = FakeRunner()
    ctx = vf.VideoFlowContext(
        st=st,
        admin_id=ADMIN_ID,
        list_channels_cb=AsyncMock(return_value=[]),
        run_essay_cb=AsyncMock(),
        runner=runner,  # type: ignore[arg-type]
        jobs_dir=tmp_path / "jobs",
        essayist_db=db_path,
        enrich_short_cb=fake_enrich,
    )
    router = vf.create_video_router(ctx)
    cb_handler = router.callback_query.handlers[0].callback

    # 1. Короткий пост (< 50 слов) -> авто-обогащение OSINT + учёт kind='video_search'
    jid = await st.create_video_job(
        user_id=ADMIN_ID,
        source_text="Former Anthropic researcher pledges to donate 100% of his equity to charity.",
        state="choose_format",
    )
    assert await ctx.start_script_step(bot, ADMIN_ID, jid) is True
    await _drain_bg()
    assert len(enrich_calls) == 1
    assert "доля $50M" in launched[0]["payload"]["osint_brief"]
    assert launched[0]["payload"]["essayist_db"] == db_path
    assert "OSINT" in bot.sent_messages[-1]["text"]

    vc = await st.video_costs_since("2020-01-01T00:00:00+00:00")
    assert vc["search_runs"] == 1
    assert abs(vc["search_usd"] - 0.0028) < 1e-6
    assert await st.costs_since("2020-01-01T00:00:00+00:00") == []

    # 2. preview-gen -> scene_failed (без fallback) + кнопка vid:rebuild_scene:{jid}
    assert await ctx.start_preview_step(bot, ADMIN_ID, jid) is True
    await _drain_bg()
    j_sf = await st.get_video_job(jid)
    assert j_sf is not None and j_sf.state == "scene_failed"
    assert abs(j_sf.cost_usd - (0.0028 + 0.035)) < 1e-6
    sf_kb = bot.sent_messages[-1]["reply_markup"].inline_keyboard
    assert any(b.callback_data == f"vid:rebuild_scene:{jid}" for row in sf_kb for b in row)

    # 3. Нажатие `vid:rebuild_scene:{jid}` -> step='rebuild-scene', live_tts=False, $0.00 TTS -> preview_ready
    cq_rb = SimpleNamespace(
        data=f"vid:rebuild_scene:{jid}",
        from_user=SimpleNamespace(id=ADMIN_ID),
        bot=bot,
        message=SimpleNamespace(chat=SimpleNamespace(id=ADMIN_ID)),
        answer=AsyncMock(),
    )
    await cb_handler(cq_rb)
    await _drain_bg()
    rb_launch = next(x for x in launched if x["step"] == "rebuild-scene")
    assert rb_launch["live_tts"] is False
    j_pr = await st.get_video_job(jid)
    assert j_pr is not None and j_pr.state == "preview_ready"
    assert j_pr.scene_source == "opus"
    assert abs(j_pr.cost_usd - (0.0028 + 0.035)) < 1e-6  # $0.00 TTS!
    pr_kb = bot.sent_photos[-1]["reply_markup"].inline_keyboard
    assert any(b.callback_data == f"vid:reroll:{jid}" for row in pr_kb for b in row)

    # 4. Нажатие `vid:reroll:{jid}` -> revoice с random seed, пустой stress_spec, без упоминания YAML
    cq_rr = SimpleNamespace(
        data=f"vid:reroll:{jid}",
        from_user=SimpleNamespace(id=ADMIN_ID),
        bot=bot,
        message=SimpleNamespace(chat=SimpleNamespace(id=ADMIN_ID)),
        answer=AsyncMock(),
    )
    await cb_handler(cq_rr)
    await _drain_bg()
    rv_launch = next(x for x in launched if x["step"] == "revoice")
    assert rv_launch["payload"]["stress_spec"] == ""
    assert isinstance(rv_launch["payload"]["seed"], int) and rv_launch["payload"]["seed"] > 0
    last_audio = bot.sent_audios[-1]
    assert "Новый дубль голоса" in last_audio["caption"]
    assert "ru_stress_overrides.yaml" not in last_audio["caption"]


@pytest.mark.asyncio
async def test_vlm_systemd_isolation_flux_costs_and_vlm_repair_flow(tmp_path: Path) -> None:
    # 1. Изоляция systemd-run для vlm-critique (БЕЗ EnvironmentFile, WITH InaccessiblePaths + PrivateTmp)
    cmd_vlm = vf.build_systemd_run_cmd(
        unit_name="essvid-9-vlm-1",
        step="vlm-critique",
        work_dir=tmp_path,
        request_path=tmp_path / "req.json",
        result_path=tmp_path / "res.json",
        private_network=False,
    )
    joined_vlm = " ".join(cmd_vlm)
    assert "EnvironmentFile=" not in joined_vlm
    assert "PrivateTmp=yes" in joined_vlm
    assert "NoNewPrivileges=yes" in joined_vlm
    assert "ProtectSystem=full" in joined_vlm
    assert "/etc/essayist-video.env" in joined_vlm and "InaccessiblePaths=" in joined_vlm

    # --live-flux заблокирован под PYTEST_CURRENT_TEST
    cmd_pg = vf.build_systemd_run_cmd(
        unit_name="essvid-9-pgen-1",
        step="preview-gen",
        work_dir=tmp_path,
        request_path=tmp_path / "req.json",
        result_path=tmp_path / "res.json",
        private_network=False,
        live_tts=True,
        live_flux=True,
    )
    assert "--live-tts" not in cmd_pg
    assert "--live-flux" not in cmd_pg

    # 2. Полный прогон: video_flux cost + VLM FAIL -> 1 repair-scene (backup_pre_vlm=True) -> REPAIRED
    db_path = str(tmp_path / "essayist.db")
    st = store.Store(db_path)
    await st.init()
    bot = FakeBot()
    steps_called: list[dict] = []

    class VlmRunner:
        def __init__(self, *, fail_vlm_repair: bool = False) -> None:
            self.fail_vlm_repair = fail_vlm_repair
            self._res: dict[str, dict] = {}

        async def launch(self, **kw) -> None:
            step = kw["step"]
            unit = kw["unit_name"]
            wd: Path = kw["work_dir"]
            payload = kw["request_payload"]
            steps_called.append({"step": step, "unit": unit, "payload": payload})
            wd.mkdir(parents=True, exist_ok=True)
            if step == "preview-gen":
                (wd / "voice_clean_48k.wav").write_bytes(b"RIFF")
                mp3 = wd / "preview_audio.mp3"
                mp3.write_bytes(b"ID3")
                res = {
                    "ok": True,
                    "step": "preview-gen",
                    "cost_usd": 0.04,
                    "tts_chars": 360,
                    "flux_cost_usd": 0.03,
                    "flux_calls": 1,
                    "flux_ok": 1,
                    "flux_generated": 1,
                    "evidence_count": 1,
                    "duration_s": 22.0,
                    "preview_mp3": str(mp3),
                    "scene_source": "opus",
                }
            elif step == "preflight-sheet":
                out_p = Path(payload.get("out_image") or (wd / "contact_sheet_12.jpg"))
                is_vlm_try = "vlm_try" in out_p.name
                out_p.write_bytes(b"\xff\xd8\xffVLM" if is_vlm_try else b"\xff\xd8\xffORIG")
                pf_ok = not (is_vlm_try and self.fail_vlm_repair == "sheet")
                res = {
                    "ok": pf_ok,
                    "step": "preflight-sheet",
                    "sheet_path": str(out_p),
                    "preflight": {
                        "ok": pf_ok, "errors": ([] if pf_ok else ["clipped_world_text"]), "max_subs": 1,
                        "beat_mad": [{"mad": 3.5}],
                        "camera_telemetry": {"min_zoom": 0.68, "max_zoom": 1.42},
                    },
                }
            elif step == "vlm-critique":
                is_recheck = "-vlm2-" in unit
                res = {
                    "ok": True,
                    "step": "vlm-critique",
                    "vlm": (
                        {"ok": True, "verdict": "PASS", "passed_count": 5, "total_checks": 5, "elapsed_s": 5.1, "issues": []}
                        if is_recheck
                        else {"ok": True, "verdict": "FAIL", "passed_count": 3, "total_checks": 4, "elapsed_s": 8.4, "issues": ["t=1.20s: counter overlap"]}
                    ),
                }
            elif step == "repair-scene":
                if payload.get("revert_pre_vlm"):
                    res = {"ok": True, "reverted": True}
                elif self.fail_vlm_repair is True:
                    (wd / "world.pre_vlm_repair.js").write_text("// backup", encoding="utf-8")
                    res = {"ok": False, "status": "scene_failed", "error": "bad repair"}
                else:
                    if payload.get("backup_pre_vlm"):
                        (wd / "world.pre_vlm_repair.js").write_text("// backup", encoding="utf-8")
                    res = {"ok": True, "scene_source": "sonnet_vlm_repaired"}
            else:
                res = {"ok": True}
            self._res[unit] = res
            kw["result_path"].write_text(json.dumps(res), encoding="utf-8")

        async def wait_result(self, unit_name: str, result_path: Path, *, max_wait_s: float = 640.0) -> dict:
            return self._res[unit_name]

        async def is_active(self, unit_name: str) -> bool:
            return False

        async def stop(self, unit_name: str) -> None:
            pass

    ctx = vf.VideoFlowContext(
        st=st,
        admin_id=ADMIN_ID,
        list_channels_cb=AsyncMock(return_value=[]),
        run_essay_cb=AsyncMock(),
        runner=VlmRunner(fail_vlm_repair=False),  # type: ignore[arg-type]
        jobs_dir=tmp_path / "jobs",
        use_opus=True,
        enable_vlm_qc=True,
    )
    jid = await st.create_video_job(
        user_id=ADMIN_ID,
        source_text="Perseus wave",
        state="script_edit",
    )
    await st.update_video_job(jid, script_json=json.dumps({"voiceover_ru": "Тест", "hud_title": "PERSEUS", "beats": []}))
    assert await ctx.start_preview_step(bot, ADMIN_ID, jid) is True
    await _drain_bg()

    j_done = await st.get_video_job(jid)
    assert j_done is not None and j_done.state == "preview_ready"
    assert j_done.scene_source == "sonnet_vlm_repaired"
    assert Path(j_done.sheet_path).read_bytes() == b"\xff\xd8\xffVLM"
    assert abs(j_done.cost_usd - 0.07) < 1e-6
    vc = await st.video_costs_since("2020-01-01T00:00:00+00:00")
    assert vc["runs"] == 1 and abs(vc["cost_usd"] - 0.04) < 1e-6
    assert vc["flux_runs"] == 1 and vc["flux_ok_runs"] == 1 and abs(vc["flux_usd"] - 0.03) < 1e-6
    assert abs(vc["total_cost_usd"] - 0.07) < 1e-6
    assert await st.costs_since("2020-01-01T00:00:00+00:00") == []

    # Ровно 1 repair-scene с backup_pre_vlm=True (никаких бесконечных циклов!)
    rep_calls = [s for s in steps_called if s["step"] == "repair-scene"]
    assert len(rep_calls) == 1 and rep_calls[0]["payload"].get("backup_pre_vlm") is True
    cap = bot.sent_photos[-1]["caption"]
    assert "VLM QC" in cap and "REPAIRED" in cap and "Flux 1" in cap and "0.68–1.42×" in cap

    # 3. При сбое VLM-репейра — безопасный откат к рабочей сцене до репейра (не scene_failed!)
    steps_called.clear()
    ctx2 = vf.VideoFlowContext(
        st=st,
        admin_id=ADMIN_ID,
        list_channels_cb=AsyncMock(return_value=[]),
        run_essay_cb=AsyncMock(),
        runner=VlmRunner(fail_vlm_repair=True),  # type: ignore[arg-type]
        jobs_dir=tmp_path / "jobs2",
        use_opus=True,
        enable_vlm_qc=True,
    )
    jid2 = await st.create_video_job(user_id=ADMIN_ID, source_text="Perseus 2", state="script_edit")
    await st.update_video_job(jid2, script_json=json.dumps({"voiceover_ru": "Тест", "hud_title": "P2", "beats": []}))
    assert await ctx2.start_preview_step(bot, ADMIN_ID, jid2) is True
    await _drain_bg()
    j2 = await st.get_video_job(jid2)
    assert j2 is not None and j2.state == "preview_ready"
    assert any(s["step"] == "repair-scene" and s["payload"].get("revert_pre_vlm") for s in steps_called)
    assert "откат" in bot.sent_photos[-1]["caption"]

    # 4. При провале префлайта после VLM-repair исходный чистый contact_sheet_12.jpg НЕ затирается!
    steps_called.clear()
    ctx3 = vf.VideoFlowContext(
        st=st,
        admin_id=ADMIN_ID,
        list_channels_cb=AsyncMock(return_value=[]),
        run_essay_cb=AsyncMock(),
        runner=VlmRunner(fail_vlm_repair="sheet"),  # type: ignore[arg-type]
        jobs_dir=tmp_path / "jobs3",
        use_opus=True,
        enable_vlm_qc=True,
    )
    jid3 = await st.create_video_job(user_id=ADMIN_ID, source_text="Perseus 3", state="script_edit")
    await st.update_video_job(jid3, script_json=json.dumps({"voiceover_ru": "Тест", "hud_title": "P3", "beats": []}))
    assert await ctx3.start_preview_step(bot, ADMIN_ID, jid3) is True
    await _drain_bg()
    j3 = await st.get_video_job(jid3)
    assert j3 is not None and j3.state == "preview_ready"
    assert Path(j3.sheet_path).read_bytes() == b"\xff\xd8\xffORIG"
    assert not list(Path(j3.work_dir).glob("contact_sheet_vlm_try_*.jpg"))
    assert any(s["step"] == "repair-scene" and s["payload"].get("revert_pre_vlm") for s in steps_called)


@pytest.mark.asyncio
async def test_visual_fit_low_warning_and_convert_to_essay_from_script_edit(tmp_path: Path) -> None:
    st = store.Store(tmp_path / "essayist_vf.db")
    await st.init()
    orig_news = "Джек Кларк опубликовал прогноз о возможном темпе развития ИИ к 2028 году."
    jid = await st.create_video_job(user_id=ADMIN_ID, source_text=orig_news, state="script_edit")
    sc_low = {
        "voiceover_ru": "Короткий видеосценарий про прогноз.",
        "hud_title": "FORECAST // 2028",
        "visual_fit": "low",
        "visual_fit_note": "Голое мнение без физического объекта",
        "beats": [{"index": 1, "title": "ТЕЗИС", "visual": "сигнал", "sfx_hint": "whoosh"}],
    }
    card_low = vf._format_script_card(jid, sc_low, assets_count=0)
    assert "Тема-мнение без визуального действия" in card_low
    assert "Голое мнение без физического объекта" in card_low
    assert "fit:low" in card_low

    card_hi = vf._format_script_card(jid, {**sc_low, "visual_fit": "high"}, assets_count=1)
    assert "Тема-мнение" not in card_hi and "fit:high" in card_hi

    kb = vf._kb_script_edit(jid)
    btns = [b for row in kb.inline_keyboard for b in row]
    essay_btns = [b for b in btns if b.callback_data == f"vid:essay:{jid}"]
    assert len(essay_btns) == 1
    assert "Конвертировать в эссе" in essay_btns[0].text
    assert len(essay_btns[0].callback_data.encode("utf-8")) <= 64

    # CAS-переход script_edit -> choose_essay_channel -> routed_essay передаёт ИСХОДНУЮ новость (не voiceover_ru!)
    essays_started: list[tuple[int, int, str]] = []

    async def _run_essay(_msg, uid: int, ch_id: int, src_text: str) -> None:
        essays_started.append((uid, ch_id, src_text))

    class _Chan:
        channel_id = 77
        title = "AI/Космос"
        niche = "ai"

    async def _list_ch(_uid: int):
        return [_Chan()]

    ctx = vf.VideoFlowContext(
        st=st,
        admin_id=ADMIN_ID,
        list_channels_cb=_list_ch,
        run_essay_cb=_run_essay,
        jobs_dir=tmp_path / "jobs",
        use_opus=False,
    )
    ok, _, _ = await st.claim_video_job_transition(
        jid, ("choose_format", "script_edit"), "choose_essay_channel",
        check_global_busy=False, bump_attempt=False,
    )
    assert ok is True
    # Повторный клик (double-click) отклоняется CAS!
    ok_dup, _, _ = await st.claim_video_job_transition(
        jid, ("choose_format", "script_edit"), "choose_essay_channel",
        check_global_busy=False, bump_attempt=False,
    )
    assert ok_dup is False

    class _DummyMsg:
        async def answer(self, *_a, **_kw):
            return None

    await ctx.start_essay_branch(_DummyMsg(), ADMIN_ID, jid)  # type: ignore[arg-type]
    j_after = await st.get_video_job(jid)
    assert j_after is not None and j_after.state == "routed_essay"
    assert essays_started == [(ADMIN_ID, 77, orig_news)]







@pytest.mark.asyncio
async def test_dub_en_button_cas_cache_and_recovery(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    st = store.Store(str(tmp_path / "e.db"))
    await st.init()
    wd = tmp_path / "jobs" / "job_1"
    wd.mkdir(parents=True, exist_ok=True)
    ru_mp4 = wd / "final_story_ru.mp4"
    ru_mp4.write_bytes(b"RU_MP4" * 2500)

    jid = await st.create_video_job(
        user_id=ADMIN_ID,
        source_text="Binance moved $15B BTC into 8 SegWit addresses.",
        media_paths=[],
    )
    await st.update_video_job(jid, state="done", work_dir=str(wd), mp4_path=str(ru_mp4))

    # 1. Кнопка 🇬🇧 EN-дубль на карточке state='done'
    kb = vf._kb_done(jid, has_en=False)
    btn = kb.inline_keyboard[0][0]
    assert btn.callback_data == f"vid:duben:{jid}"
    assert "EN-дубль" in btn.text

    # 2. Предохранитель --live-tts под PYTEST_CURRENT_TEST (и разрешение dub-en вне pytest)
    cmd_test = vf.build_systemd_run_cmd(
        unit_name="u1", step="dub-en", work_dir=wd,
        request_path=wd / "r.json", result_path=wd / "o.json",
        private_network=False, live_tts=True,
    )
    assert "--live-tts" not in cmd_test
    monkeypatch.delenv("PYTEST_CURRENT_TEST", raising=False)
    cmd_live = vf.build_systemd_run_cmd(
        unit_name="u2", step="dub-en", work_dir=wd,
        request_path=wd / "r.json", result_path=wd / "o.json",
        private_network=False, live_tts=True,
    )
    assert "--live-tts" in cmd_live

    # 3. Полный прогон start_dub_en_step с мок-раннером: dub-en (net) -> preflight-sheet (offline en/) -> render (offline en/)
    launched: list[dict] = []

    class _MockRunner:
        async def launch(self, **kw):
            launched.append(kw)
            res_p = Path(kw["result_path"])
            res_p.parent.mkdir(parents=True, exist_ok=True)
            step = kw["step"]
            if step == "dub-en":
                (wd / "en").mkdir(parents=True, exist_ok=True)
                res_p.write_text(json.dumps({
                    "ok": True, "step": "dub-en", "cost_usd": 0.0412, "tts_chars": 340,
                    "tts_cached": False, "flux_cost_usd": 0.0, "duration_s": 22.4,
                    "x_caption_en": "$15B BTC moved to 8 SegWit addresses.",
                }), encoding="utf-8")
            elif step == "preflight-sheet":
                res_p.write_text(json.dumps({"ok": True, "preflight": {"errors": []}}), encoding="utf-8")
            elif step == "render":
                out_p = Path(kw["request_payload"]["out_mp4"])
                out_p.write_bytes(b"EN_MP4_DATA" * 2000)
                res_p.write_text(json.dumps({
                    "ok": True, "mp4_path": str(out_p),
                    "render": {"duration_s": 22.4, "fps": 30, "loudness": {"integrated_lufs": -14.1, "true_peak_dbfs": -1.5}},
                }), encoding="utf-8")

        async def wait_result(self, _unit: str, res_path: Path, max_wait_s: float = 10.0):
            return json.loads(Path(res_path).read_text("utf-8"))

        async def is_active(self, _unit: str) -> bool:
            return False

    sent_videos: list[dict] = []
    sent_msgs: list[str] = []

    class _DummyBot:
        async def send_message(self, _cid: int, text: str, **_kw):
            sent_msgs.append(text)

        async def send_video(self, _cid: int, **kw):
            sent_videos.append(kw)

    async def _noop_list(_u: int):
        return []

    async def _noop_essay(*_a, **_kw):
        return None

    ctx = vf.VideoFlowContext(
        st=st, admin_id=ADMIN_ID, list_channels_cb=_noop_list, run_essay_cb=_noop_essay,
        jobs_dir=tmp_path / "jobs", runner=_MockRunner(), use_opus=False,  # type: ignore[arg-type]
    )
    bot = _DummyBot()
    ok = await ctx.start_dub_en_step(bot, ADMIN_ID, jid)  # type: ignore[arg-type]
    assert ok is True
    # Ждём фоновую asyncio-задачу _await_dub_en
    pending = list(vf._BG_TASKS)
    if pending:
        await asyncio.gather(*pending)

    assert [x["step"] for x in launched] == ["dub-en", "preflight-sheet", "render"]
    assert launched[0]["private_network"] is False
    assert launched[1]["private_network"] is True and Path(launched[1]["work_dir"]) == wd / "en"
    assert launched[2]["private_network"] is True and Path(launched[2]["work_dir"]) == wd / "en"
    assert (wd / "final_en.mp4").is_file()
    assert len(sent_videos) == 1
    j_done = await st.get_video_job(jid)
    assert j_done is not None and j_done.state == "done" and abs(j_done.cost_usd - 0.0412) < 1e-6

    # 4. Повторный клик отдаёт кэшированный final_en.mp4 ($0.00, 0 запусков воркера!)
    launched.clear()
    ok2 = await ctx.start_dub_en_step(bot, ADMIN_ID, jid)  # type: ignore[arg-type]
    assert ok2 is True and launched == [] and len(sent_videos) == 2

    # 5. Recovery после рестарта откатывает зависший dubbing_en -> done с кнопкой _kb_done
    await st.update_video_job(jid, state="dubbing_en", unit_name="essvid-1-duben-9", result_path=str(wd / "missing.json"))
    rep = await ctx.recover_inflight_jobs(bot)  # type: ignore[arg-type]
    assert any(r["job_id"] == jid and r["action"] == "rolled_back:done" for r in rep)
    j_rec = await st.get_video_job(jid)
    assert j_rec is not None and j_rec.state == "done"


@pytest.mark.asyncio
async def test_smart_osint_gate_skips_jokes_and_keeps_news_anchors(tmp_path: Path) -> None:
    # 1. Бытовые наблюдения / ирония / мемы (< 50 слов, без URL) -> пропуск авто-OSINT ($0.00!)
    skip_cases = [
        (
            "Сто лет назад люди ворчали, что газеты испортят молодёжь, потом ругали телевизор, "
            "потом интернет. Теперь на папирусе истории пишут, что ИИ отучит людей думать, "
            "хотя большинство и раньше этим не увлекалось."
        ),
        "Мой кот каждое утро орёт в шесть часов, будто забыл, что я кормил его пять минут назад. Вот настоящий маркетинг подписки без кнопки отмены.",
        "Каждый второй программист мечтает бросить всё и уехать разводить гусей, пока не узнает, что у гусей нет документации и отката версии.",
        "Два слова",  # < 3 слов
    ]
    for txt in skip_cases:
        need, reason = vf.should_auto_enrich_short_source(txt, has_url=False)
        assert need is False, f"OSINT should skip self-contained text ({reason}): {txt!r}"

    # 2. Реальные новостные якоря (< 50 слов, без URL) -> OSINT включён
    keep_cases = [
        ("Former Anthropic researcher pledges to donate 100% of his equity to charity.", False),
        ("Биржа перевела $15 млрд в $BTC на восемь новых адресов.", False),
        ("Вышла новая модель Claude Opus 4.6 с расширенным контекстом.", False),
        ("Законопроект SB 53 прошёл голосование в марте 2026 года.", False),
        ("Гэвин Вайнберг ушёл в отставку после спора о безопасности.", False),
        ("Пост от @WuBlockchain про резервы крупной площадки.", False),
        ("Правда ли, что телескоп зафиксировал выброс плазмы?", False),
        ("Короткий твит со ссылкой без цифр.", True),  # has_url=True
    ]
    for txt, has_u in keep_cases:
        need, reason = vf.should_auto_enrich_short_source(txt, has_url=has_u)
        assert need is True, f"OSINT should trigger ({reason}): {txt!r}"

    # 3. Интеграционно через start_script_step: ироничный пост из 33 слов НЕ вызывает enrich_short_cb!
    st = store.Store(str(tmp_path / "gate.db"))
    await st.init()
    enrich_calls: list[str] = []

    async def _fake_enrich(src: str):
        enrich_calls.append(src)
        return "Екатерина Рябова сказала...", 0.003, 100, 50

    launched: list[dict] = []

    class _MockRunner:
        async def launch(self, **kw):
            launched.append(kw)
            Path(kw["result_path"]).write_text(json.dumps({
                "ok": True, "status": "ok", "step": "script", "osint_enriched": False,
                "script": {"voiceover_ru": "Тест.", "hud_title": "TEST", "beats": []},
            }), encoding="utf-8")

        async def wait_result(self, _u: str, res_p: Path, max_wait_s: float = 10.0):
            return json.loads(Path(res_p).read_text("utf-8"))

    class _DummyBot:
        async def send_message(self, _cid: int, _text: str, **_kw):
            return type("M", (), {"message_id": 1})()

    ctx = vf.VideoFlowContext(
        st=st, admin_id=ADMIN_ID,
        list_channels_cb=AsyncMock(return_value=[]),
        run_essay_cb=AsyncMock(),
        runner=_MockRunner(),  # type: ignore[arg-type]
        jobs_dir=tmp_path / "jobs",
        enrich_short_cb=_fake_enrich,
        use_opus=False,
    )
    jid = await st.create_video_job(
        user_id=ADMIN_ID,
        source_text=skip_cases[0],
        state="choose_format",
    )
    assert await ctx.start_script_step(_DummyBot(), ADMIN_ID, jid) is True  # type: ignore[arg-type]
    if vf._BG_TASKS:
        await asyncio.gather(*list(vf._BG_TASKS))
    assert enrich_calls == []
    assert launched and launched[0]["request_payload"]["osint_brief"] == ""
    vc = await st.video_costs_since("2020-01-01T00:00:00+00:00")
    assert vc["search_runs"] == 0 and vc["search_usd"] == 0.0

    # 4. Проверяем гигиену OSINT-промпта в bot.py (запрет случайных журналистов/блогеров)
    bot_src = (Path(__file__).resolve().parent.parent / "bot.py").read_text("utf-8")
    assert "второстепенных журналистов" in bot_src and "авторов обзорных статей" in bot_src


@pytest.mark.asyncio
async def test_default_flux_disabled_and_script_3_hook_variants_instant_swap(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Flux отключён по умолчанию (`$0.00`), а кнопки `1️⃣/2️⃣/3️⃣` мгновенно переключают вариант хука без Opus."""
    # 1. _is_live_flux_enabled() -> False по умолчанию даже вне pytest, True только при VIDEO_LIVE_FLUX=1
    monkeypatch.delenv("PYTEST_CURRENT_TEST", raising=False)
    monkeypatch.delenv("VIDEO_LIVE_FLUX", raising=False)
    assert vf._is_live_flux_enabled() is False
    monkeypatch.setenv("VIDEO_LIVE_FLUX", "1")
    assert vf._is_live_flux_enabled() is True
    monkeypatch.setenv("PYTEST_CURRENT_TEST", "restored")
    assert vf._is_live_flux_enabled() is False

    st = store.Store(str(tmp_path / "var.db"))
    await st.init()
    runner_calls: list[dict] = []

    class _NoopRunner:
        async def launch(self, **kw):
            runner_calls.append(kw)
            raise AssertionError("vid:var must NOT launch any worker subprocess!")

    ctx = vf.VideoFlowContext(
        st=st,
        admin_id=ADMIN_ID,
        list_channels_cb=AsyncMock(return_value=[]),
        run_essay_cb=AsyncMock(),
        runner=_NoopRunner(),  # type: ignore[arg-type]
        jobs_dir=tmp_path / "jobs",
        use_opus=False,
    )
    assert ctx.enable_flux is False

    script3 = {
        "schema": "canvas_story_script_v2",
        "voiceover_ru": "Первый острый хук про конфликт и сбой памяти.",
        "word_count": 8,
        "hud_title": "VOYAGER // КОНФЛИКТ",
        "hud_tag": "NASA",
        "visual_fit": "high",
        "media_queries": ["voyager spacecraft"],
        "beats": [
            {"index": 1, "title": "СБОЙ", "scene_module": "terminal_stream", "visual": "терминал", "sfx_hint": "glitch"}
        ],
        "subtitle_cues_plan": [{"text": "СБОЙ ПАМЯТИ", "accent": "СБОЙ", "anchor_phrase": "Первый острый"}],
        "active_variant": 0,
        "variants": [
            {
                "id": 1, "angle_label": "КОНФЛИКТ", "hook_preview": "Первый острый хук про конфликт.",
                "voiceover_ru": "Первый острый хук про конфликт и сбой памяти.",
                "hud_title": "VOYAGER // КОНФЛИКТ", "hud_tag": "NASA",
                "media_queries": ["voyager spacecraft"],
                "beats": [{"index": 1, "title": "СБОЙ", "scene_module": "terminal_stream", "visual": "терминал", "sfx_hint": "glitch"}],
                "subtitle_cues_plan": [{"text": "СБОЙ ПАМЯТИ", "accent": "СБОЙ", "anchor_phrase": "Первый острый"}],
            },
            {
                "id": 2, "angle_label": "МАСШТАБ", "hook_preview": "Двадцать шесть миллиардов километров до зонда.",
                "voiceover_ru": "Двадцать шесть миллиардов километров до зонда и сорок пять часов задержки.",
                "hud_title": "26 МЛРД КМ // СИГНАЛ", "hud_tag": "JPL",
                "media_queries": [],
                "beats": [{"index": 1, "title": "ОРБИТА", "scene_module": "orbital_system", "visual": "траектория", "sfx_hint": "whoosh"}],
                "subtitle_cues_plan": [{"text": "26 МЛРД КМ", "accent": "26 МЛРД", "anchor_phrase": "Двадцать шесть"}],
            },
            {
                "id": 3, "angle_label": "АБСУРД", "hook_preview": "Бумажные схемы из семьдесят седьмого года.",
                "voiceover_ru": "Бумажные схемы из семьдесят седьмого года спасли зонд в космосе.",
                "hud_title": "АРХИВ 1977", "hud_tag": "FDS",
                "media_queries": ["voyager golden record"],
                "beats": [{"index": 1, "title": "СХЕМА", "scene_module": "doc_highlighter", "visual": "документ", "sfx_hint": "chime"}],
                "subtitle_cues_plan": [{"text": "СХЕМЫ 1977", "accent": "1977", "anchor_phrase": "Бумажные схемы"}],
            },
        ],
    }

    wd = tmp_path / "jobs" / "job_1"
    wd.mkdir(parents=True, exist_ok=True)
    jid = await st.create_video_job(
        user_id=ADMIN_ID,
        source_text="Voyager memory fix",
        state="script_edit",
    )
    await st.update_video_job(
        jid,
        work_dir=str(wd),
        script_json=json.dumps(script3, ensure_ascii=False),
    )

    # 2. Чистая карточка Шага 1: убраны `Вариант 1/3`, `📋 Формула:`, `3 варианта подачи` и кнопки `1️⃣/2️⃣/3️⃣`,
    #    но старые `video_jobs` с `len(variants) > 1` (и даже с пустым top-level `voiceover_ru`) читаются без потерь!
    kb = vf._kb_script_edit(jid, script=script3)
    all_cbs = [b.callback_data or "" for r in kb.inline_keyboard for b in r]
    assert not any(cb.startswith("vid:var:") for cb in all_cbs)

    card_txt = vf._format_script_card(jid, script3)
    assert "Вариант 1/3" not in card_txt
    assert "3 варианта подачи" not in card_txt
    assert "Формула:" not in card_txt
    assert "1. <b>СБОЙ</b> — терминал" in card_txt
    assert "voyager spacecraft" in card_txt

    legacy_only_variants = {
        "schema": "canvas_story_script_v2",
        "active_variant": 1,
        "variants": script3["variants"],
    }
    card_legacy = vf._format_script_card(jid, legacy_only_variants)
    assert "Двадцать шесть миллиардов километров" in card_legacy
    assert "26 МЛРД КМ // СИГНАЛ" in card_legacy
    assert "1. <b>ОРБИТА</b> — траектория" in card_legacy

    # 3. Обратная совместимость: старый callback `vid:var:<jid>:1` из истории чата не падает и обновляет карточку за $0.00
    router = vf.create_video_router(ctx)
    cb_handler = router.callback_query.handlers[0].callback
    edited: list[tuple[str, object]] = []
    answers: list[str] = []

    class _FakeMsg:
        chat = type("C", (), {"id": ADMIN_ID})()
        photo = None
        audio = None
        video = None

        async def edit_text(self, text: str, reply_markup=None, **_kw):
            edited.append((text, reply_markup))

    class _FakeCQ:
        def __init__(self, uid: int, data: str):
            self.from_user = type("U", (), {"id": uid})()
            self.data = data
            self.message = _FakeMsg()
            self.bot = AsyncMock()

        async def answer(self, text: str = "", **_kw):
            answers.append(text)

    await cb_handler(_FakeCQ(ADMIN_ID, f"vid:var:{jid}:1"))
    assert runner_calls == []
    job_after = await st.get_video_job(jid)
    assert job_after is not None
    sc_after = job_after.script_dict()
    assert sc_after is not None and sc_after["active_variant"] == 1
    assert "Двадцать шесть миллиардов" in sc_after["voiceover_ru"]
    assert sc_after["hud_title"] == "26 МЛРД КМ // СИГНАЛ"
    assert json.loads((wd / "script.json").read_text("utf-8"))["active_variant"] == 1
    assert edited and "26 МЛРД КМ // СИГНАЛ" in edited[-1][0]
    assert "Вариант 2/3" not in edited[-1][0]
    assert not any((b.callback_data or "").startswith("vid:var:") for r in edited[-1][1].inline_keyboard for b in r)
    assert any("$0.00" in a for a in answers)

    # Не-админ игнорируется
    await cb_handler(_FakeCQ(999999, f"vid:var:{jid}:2"))
    job_still = await st.get_video_job(jid)
    assert job_still is not None and job_still.script_dict()["active_variant"] == 1


@pytest.mark.asyncio
async def test_choose_lang_ru_en_flow_and_scene_beat_direct_editing(tmp_path: Path) -> None:
    """Выбор `RU/EN` после `🎬 Видеоролик` + прямая правка сцен `Сцена N: ...` ($0.00 на script_edit и preview_ready)."""
    st = store.Store(str(tmp_path / "lang_edit.db"))
    await st.init()
    bot = FakeBot()

    def _on_launch(kw):
        step = kw["step"]
        if step == "script":
            lang = kw["request_payload"].get("lang", "ru")
            return {
                "ok": True,
                "step": "script",
                "script": {
                    "lang": lang,
                    "voiceover_ru": "Send Voyager a command on Monday. Reply arrives Wednesday." if lang == "en" else "Отправь сигнал в понедельник.",
                    "voiceover_en": "Send Voyager a command on Monday. Reply arrives Wednesday." if lang == "en" else "",
                    "hud_title": "VOYAGER // 48H",
                    "hud_tag": "NASA",
                    "beats": [
                        {"index": 1, "title": "HOOK", "visual": "old scene 1", "sfx_hint": "whoosh"},
                        {"index": 2, "title": "FINALE", "visual": "old scene 2", "sfx_hint": "chime"},
                    ],
                },
            }
        if step == "rebuild-scene":
            return {"ok": True, "step": "rebuild-scene", "cost_usd": 0.0, "scene_source": "deterministic"}
        if step == "render":
            out_p = Path(kw["request_payload"]["out_mp4"])
            out_p.parent.mkdir(parents=True, exist_ok=True)
            out_p.write_bytes(b"\x00\x00\x00\x18ftypmp42DARK")
            return {"ok": True, "step": "render", "mp4_path": str(out_p), "render": {"duration_s": 12.0, "size_mb": 2.4, "fps": 30}}
        return {"ok": True, "step": step}

    runner = FakeRunner(_on_launch)
    ctx = vf.VideoFlowContext(
        st=st,
        admin_id=ADMIN_ID,
        list_channels_cb=AsyncMock(return_value=[]),
        run_essay_cb=AsyncMock(),
        runner=runner,
        jobs_dir=tmp_path / "jobs",
        use_opus=False,
    )
    router = vf.create_video_router(ctx)
    cb_handler = router.callback_query.handlers[0].callback

    # 1. Создаём задачу в choose_format -> жмём `🎬 Видеоролик` (vid:go) -> открывается выбор RU / EN!
    m0 = make_message(bot, text="Вояджер-1 прошёл световой день", mid=100)
    await ctx.handle_grouped_input([m0])
    j0 = await st.get_video_job(1)
    assert j0 is not None and j0.state == "choose_format"

    edited: list[tuple[str | None, object]] = []
    answers: list[str] = []

    class _FakeMsg:
        chat = type("C", (), {"id": ADMIN_ID})()
        photo = None
        audio = None
        video = None

        async def edit_text(self, text: str, reply_markup=None, **_kw):
            edited.append((text, reply_markup))

        async def edit_reply_markup(self, reply_markup=None, **_kw):
            edited.append((None, reply_markup))

    class _FakeCQ:
        def __init__(self, data: str):
            self.from_user = type("U", (), {"id": ADMIN_ID})()
            self.data = data
            self.message = _FakeMsg()
            self.bot = bot

        async def answer(self, text: str = "", **_kw):
            answers.append(text)

    await cb_handler(_FakeCQ("vid:go:1"))
    j_lang = await st.get_video_job(1)
    assert j_lang is not None and j_lang.state == "choose_lang"
    assert runner.launches == []  # $0.00 до выбора языка!
    lang_kb = edited[-1][1]
    lang_cbs = [b.callback_data for row in lang_kb.inline_keyboard for b in row]
    # Шаг 0 теперь спрашивает ТОЛЬКО язык (без стены из 12 шаблонов до написания сценария!)
    assert lang_cbs == ["vid:lang:1:ru", "vid:lang:1:en", "vid:back_fmt:1", "vid:cancel:1"]

    # Кнопка «⬅️ Назад» возвращает choose_format
    await cb_handler(_FakeCQ("vid:back_fmt:1"))
    assert (await st.get_video_job(1)).state == "choose_format"

    # Снова `vid:go:1` -> выбираем `🇬🇧 English` (`vid:lang:1:en`) -> открывается `choose_length` ($0.00 до генерации промпта!)
    await cb_handler(_FakeCQ("vid:go:1"))
    await cb_handler(_FakeCQ("vid:lang:1:en"))
    j_len = await st.get_video_job(1)
    assert j_len is not None and j_len.lang == "en" and j_len.state == "choose_length"
    assert runner.launches == []  # $0.00 и 0 вызовов LLM до выбора длины ролика!
    len_kb = edited[-1][1]
    len_cbs = [b.callback_data for row in len_kb.inline_keyboard for b in row]
    assert len_cbs == ["vid:len:1:4", "vid:len:1:5", "vid:len:1:6", "vid:back_lang:1", "vid:cancel:1"]

    # Кнопка «⬅️ Назад» на выборе длины возвращает `choose_lang`, затем снова выбираем EN и `⚡ ~22с (4 сцены)` (`vid:len:1:4`)
    await cb_handler(_FakeCQ("vid:back_lang:1"))
    assert (await st.get_video_job(1)).state == "choose_lang"
    await cb_handler(_FakeCQ("vid:lang:1:en"))
    await cb_handler(_FakeCQ("vid:len:1:4"))
    await _drain_bg()
    j_en = await st.get_video_job(1)
    assert j_en is not None and j_en.lang == "en" and j_en.theme == "cartoon" and j_en.state == "script_edit"
    assert runner.launches[-1]["step"] == "script"
    assert runner.launches[-1]["request_payload"]["lang"] == "en"
    kb_done_en = vf._kb_done(1, lang="en")
    kb_done_ru = vf._kb_done(1, lang="ru")
    assert [b.callback_data for row in kb_done_en.inline_keyboard for b in row] == ["vid:tmenu:1:done"]
    assert [b.callback_data for row in kb_done_ru.inline_keyboard for b in row] == ["vid:duben:1", "vid:tmenu:1:done"]

    # 2. Прямая правка визуала кадра на script_edit (`Кадр 2:`) -> МГНОВЕННО, $0.00, БЕЗ запуска воркера!
    launches_before = len(runner.launches)
    m_edit = make_message(bot, text="Кадр 2: Вояджер летит и успирается в галактический куб", mid=101)
    await ctx.handle_grouped_input([m_edit])
    assert len(runner.launches) == launches_before
    j_ed = await st.get_video_job(1)
    assert j_ed is not None
    sc_ed = j_ed.script_dict()
    assert sc_ed["beats"][1]["visual"] == "Вояджер летит и успирается в галактический куб"
    assert sc_ed["beats"][1]["user_edited"] is True
    assert "✏️" in m_edit._answers[-1]["text"]

    # 3. Прямая правка визуала кадра на preview_ready при наличии кэша voice_clean_48k.wav -> запускает rebuild-scene ($0.00 TTS!)
    wd = Path(j_ed.work_dir)
    wd.mkdir(parents=True, exist_ok=True)
    (wd / "voice_clean_48k.wav").write_bytes(b"RIFF0000WAVE")
    await st.update_video_job(1, state="preview_ready")
    m_edit2 = make_message(bot, text="Кадр 2: Вояджер входит в светящийся куб", mid=102)
    await ctx.handle_grouped_input([m_edit2])
    await _drain_bg()
    steps_after = [x["step"] for x in runner.launches[launches_before:]]
    assert steps_after and steps_after[0] == "rebuild-scene"
    assert "preview-gen" not in steps_after and "script" not in steps_after
    assert json.loads((wd / "script.json").read_text("utf-8"))["beats"][1]["visual"] == "Вояджер входит в светящийся куб"

    # 4. Карточка Шага 1 показывает оценку хронометража (~XXс) и предупреждения удержания (`retention_warnings`)
    card_warn = vf._format_script_card(
        1,
        {
            "lang": "ru",
            "hud_title": "ЦРУ // БОМБА",
            "visual_fit": "low",
            "visual_fit_note": "Мало фактов",
            "low_video_substance": True,
            "voiceover_ru": " ".join(["слово"] * 40),
            "word_count": 40,
            "retention_warnings": ["Бит 2 повторяет хук без нового факта (риск обрыва на 9-й сек)"],
            "beats": [{"index": 1, "title": "ХУК", "visual": "сцена"}],
        },
        assets_count=0,
    )
    assert "(~19с)" in card_warn  # 40 слов / 2.20 сл/с + 0.50с холд = 18.68с -> (~19с)
    assert "Мало конкретной фактуры для видео" in card_warn
    assert "Риск удержания:" in card_warn
    assert "Бит 2 повторяет хук" in card_warn

    # 5. Регресс EN `None` озвучки: карточка не печатает 'None', а start_preview_step не запускает TTS ($0.00)!
    card_en_empty = vf._format_script_card(
        1,
        {"lang": "en", "hud_title": "SAHARA // AMAZON", "voiceover_en": None, "voiceover_ru": None, "beats": []},
        assets_count=0,
    )
    assert "<blockquote>None</blockquote>" not in card_en_empty
    jid_bad = await st.create_video_job(user_id=ADMIN_ID, source_text="test", state="script_edit", lang="en")
    await st.update_video_job(jid_bad, script_json=json.dumps({"lang": "en", "voiceover_en": "None", "beats": []}))
    before_l = len(runner.launches)
    ok_prev = await ctx.start_preview_step(bot, ADMIN_ID, jid_bad)
    assert ok_prev is False
    assert len(runner.launches) == before_l
    assert (await st.get_video_job(jid_bad)).state == "script_edit"

    # 6. Выбор любого из 2 рабочих шаблонов (`cinema` = Кино, `cartoon` = Мульт) ПОСЛЕ написания сценария
    jid_p = await st.create_video_job(user_id=ADMIN_ID, source_text="Зимой Земля ближе к Солнцу", state="choose_format")
    await cb_handler(_FakeCQ(f"vid:go:{jid_p}"))
    await cb_handler(_FakeCQ(f"vid:lang:{jid_p}:ru"))
    await cb_handler(_FakeCQ(f"vid:len:{jid_p}:4"))
    await _drain_bg()
    jp = await st.get_video_job(jid_p)
    assert jp is not None and jp.lang == "ru" and jp.theme == "cartoon" and jp.state == "script_edit"
    assert runner.launches[-1]["request_payload"]["theme"] == "cartoon"
    card_p = vf._format_script_card(jid_p, {**(jp.script_dict() or {}), "theme": "cinema"}, assets_count=0)
    assert "🎬 Кино" in card_p

    # На карточке Шага 1 доступны ровно 3 активных шаблона (`cinema`, `cartoon`, `true_crime`), устаревшие скрыты
    kb_step1 = vf._kb_script_edit(jid_p, script=jp.script_dict())
    step1_btns = {b.callback_data: b.text for row in kb_step1.inline_keyboard for b in row}
    for t_expected in ("cinema", "cartoon", "true_crime"):
        cb_k = f"vid:theme:{jid_p}:{t_expected}"
        assert cb_k in step1_btns and "$" in step1_btns[cb_k]
    for t_retired in ("paper", "dark", "three3d", "story"):
        assert f"vid:theme:{jid_p}:{t_retired}" not in step1_btns

    # Динамический расчёт цены `🎬 Кино` и `🎨 Мульт` показывает дефолтный $0.00 Ken Burns
    short_costs = vf._estimate_template_cost_tails({"voiceover_ru": " ".join(["слово"] * 35), "beats": [{}, {}, {}, {}]})
    long_costs = vf._estimate_template_cost_tails({"voiceover_ru": " ".join(["модель"] * 55), "beats": [{}, {}, {}, {}]})
    assert short_costs["cartoon"][0] == " (~$0.19)" and short_costs["cinema"][0] == " (~$0.19)"
    assert long_costs["cartoon"][0] == " (~$0.20)" and long_costs["cinema"][0] == " (~$0.20)"

    # На Шаге 2 для `Кино` и `Мульт` доступны ТРИ прозрачных пресета: `full` (ВСЕ сцены), `rhythm` (Живой ритм K/N) и `static` (Черновик $0.00)!
    kb_car_prev = vf._kb_preview_ready(jid_p, theme="cartoon", veo_est_cost_usd=1.28, rhythm_est_cost_usd=0.96, n_shots=4)
    car_prev_cbs = {b.callback_data: b.text for row in kb_car_prev.inline_keyboard for b in row}
    assert f"vid:render_full:{jid_p}" in car_prev_cbs and "Живое видео: ВСЕ сцены (4/4 · +$1.28)" in car_prev_cbs[f"vid:render_full:{jid_p}"]
    assert f"vid:render_rhythm:{jid_p}" in car_prev_cbs and "Живой ритм: 3/4 сцен (+$0.96)" in car_prev_cbs[f"vid:render_rhythm:{jid_p}"]
    assert f"vid:render_noveo:{jid_p}" in car_prev_cbs and "Черновик: статика ($0.00)" in car_prev_cbs[f"vid:render_noveo:{jid_p}"]

    # На готовом MP4 со статикой доступны кнопки инкрементального апгрейда до `full` и `rhythm`!
    kb_car_done_nv = vf._kb_done(
        jid_p,
        has_en=False,
        lang="ru",
        can_upgrade_full=True,
        full_upgrade_cost_usd=1.28,
        can_upgrade_rhythm=True,
        rhythm_upgrade_cost_usd=0.96,
        n_shots=4,
    )
    car_done_cbs = [b.callback_data for row in kb_car_done_nv.inline_keyboard for b in row]
    assert f"vid:render_full:{jid_p}" in car_done_cbs
    assert f"vid:render_rhythm:{jid_p}" in car_done_cbs
    assert f"vid:tmenu:{jid_p}:done" in car_done_cbs

    l_cnt = len(runner.launches)
    for t_pick, expected_btn_sub in (
        ("cinema", "кино-кадр"),
        ("cartoon", "кадр"),
    ):
        await cb_handler(_FakeCQ(f"vid:theme:{jid_p}:{t_pick}"))
        assert len(runner.launches) == l_cnt  # $0.00, 0 запусков воркера на Шаге 1!
        j_now = await st.get_video_job(jid_p)
        assert j_now is not None and j_now.theme == t_pick
        kb_cur = vf._kb_script_edit(jid_p, script=j_now.script_dict())
        assert any(expected_btn_sub in b.text for row in kb_cur.inline_keyboard for b in row)

    # 7. Смена шаблона на Шаге 2 (`preview_ready` -> `🎨 Другой шаблон ($0 TTS)` -> `cinema`) запускает rebuild-scene без дубля MP3!
    wd_p = Path(jp.work_dir)
    wd_p.mkdir(parents=True, exist_ok=True)
    (wd_p / "voice_clean_48k.wav").write_bytes(b"RIFF0000WAVE")
    (wd_p / "preview_audio.mp3").write_bytes(b"ID3PREVIEW")
    await st.update_video_job(jid_p, state="preview_ready", preview_mp3_path=str(wd_p / "preview_audio.mp3"))
    await cb_handler(_FakeCQ(f"vid:tmenu:{jid_p}:prev"))
    picker_kb = edited[-1][1]
    picker_btns = {b.callback_data: b.text for row in picker_kb.inline_keyboard for b in row}
    assert "$" in picker_btns[f"vid:theme:{jid_p}:cinema"]
    assert "✅" in picker_btns[f"vid:theme:{jid_p}:cartoon"]
    assert f"vid:theme:{jid_p}:three3d" not in picker_btns
    assert f"vid:tback:{jid_p}:prev" in picker_btns
    # Кнопка «⬅️ Назад» возвращает клавиатуру Шага 2
    await cb_handler(_FakeCQ(f"vid:tback:{jid_p}:prev"))
    back_cbs = [b.callback_data for row in edited[-1][1].inline_keyboard for b in row]
    assert any(c.startswith(f"vid:render_noveo:{jid_p}") for c in back_cbs) and f"vid:tmenu:{jid_p}:prev" in back_cbs

    audios_before_rb = len(bot.sent_audios)
    await cb_handler(_FakeCQ(f"vid:theme:{jid_p}:cinema"))
    await _drain_bg()
    assert (await st.get_video_job(jid_p)).theme == "cinema"
    assert (await st.get_video_job(jid_p)).state == "preview_ready"
    steps_p = [x["step"] for x in runner.launches[l_cnt:]]
    assert steps_p and steps_p[0] == "rebuild-scene"
    assert runner.launches[l_cnt]["request_payload"]["theme"] == "cinema"
    assert runner.launches[l_cnt]["request_payload"]["theme_switch"] is True
    assert len(bot.sent_audios) == audios_before_rb  # повторный MP3 не спамит в чат при $0 TTS ребилде сцены!

    # 8. Смена шаблона ПОСЛЕ рендера ролика (`state == "done"` -> `🎨 Другой шаблон ($0 TTS)` -> новый превью и отдельный MP4!)
    (wd_p / "essayist_video_cinema.mp4").write_bytes(b"\x00\x00\x00\x18ftypmp42CINEMA")
    (wd_p / "final_en.mp4").write_bytes(b"\x00\x00\x00\x18ftypmp42ENCIN")
    await st.update_video_job(jid_p, state="done", theme="cinema", mp4_path=str(wd_p / "essayist_video_cinema.mp4"))
    await cb_handler(_FakeCQ(f"vid:tmenu:{jid_p}:done"))
    done_picker_cbs = [b.callback_data for row in edited[-1][1].inline_keyboard for b in row]
    assert f"vid:theme:{jid_p}:cartoon" in done_picker_cbs and f"vid:tback:{jid_p}:done" in done_picker_cbs

    l_done = len(runner.launches)
    await cb_handler(_FakeCQ(f"vid:theme:{jid_p}:cartoon"))
    await _drain_bg()
    j_after_done = await st.get_video_job(jid_p)
    assert j_after_done is not None and j_after_done.theme == "cartoon" and j_after_done.state == "preview_ready"
    assert runner.launches[l_done]["step"] == "rebuild-scene"
    assert runner.launches[l_done]["request_payload"]["theme"] == "cartoon"
    # Старый EN-кэш от `cinema` бережно заархивирован в `final_en_cinema.mp4`, чтобы не перепутать шаблоны!
    assert not (wd_p / "final_en.mp4").exists()
    assert (wd_p / "final_en_cinema.mp4").is_file()

    # Финальный рендер во втором шаблоне пишет в отдельный файл, не затирая старый MP4
    l_ren = len(runner.launches)
    await cb_handler(_FakeCQ(f"vid:render_noveo:{jid_p}"))
    await _drain_bg()
    assert runner.launches[l_ren]["step"] == "render"
    assert runner.launches[l_ren]["request_payload"]["out_mp4"].endswith(f"essayist_video_{jid_p}_cartoon_noveo.mp4")
    assert (wd_p / "essayist_video_cinema.mp4").is_file()
    assert (wd_p / f"essayist_video_{jid_p}_cartoon_noveo.mp4").is_file()
    assert (await st.get_video_job(jid_p)).state == "done"

    # 9. Обратная совместимость прямых callback `vid:lang:<id>:<lang>:<theme>` и проверки `render_anim14` systemd-run
    jid_c = await st.create_video_job(user_id=ADMIN_ID, source_text="Как робот переплыл океан", state="choose_format")
    await cb_handler(_FakeCQ(f"vid:lang:{jid_c}:ru:cartoon"))
    await cb_handler(_FakeCQ(f"vid:len:{jid_c}:4"))
    await _drain_bg()
    jc = await st.get_video_job(jid_c)
    assert jc is not None and jc.lang == "ru" and jc.theme == "cartoon" and jc.state == "script_edit"
    kb_prev_c = vf._kb_preview_ready(jid_c, theme="cartoon", veo_est_cost_usd=1.28, rhythm_est_cost_usd=0.96)
    btn_txts = [b.text for row in kb_prev_c.inline_keyboard for b in row]
    assert any("Черновик: статика ($0.00)" in t for t in btn_txts)
    assert any("Живое видео: ВСЕ сцены" in t and "$1.28" in t for t in btn_txts)
    assert any("Живой ритм" in t and "$0.96" in t for t in btn_txts)
    assert any("Стиль ($0)" in t for t in btn_txts)
    assert any("Кадры ($" in t for t in btn_txts)

    # Клик `🚀 Собрать MP4 на статике ($0.00 · Ken Burns)` запускает офлайн-рендер (`private_network=True`, `no_veo=True`, отдельный `_cartoon_noveo.mp4`)!
    await st.update_video_job(jid_c, state="preview_ready")
    l_nv = len(runner.launches)
    await cb_handler(_FakeCQ(f"vid:render_noveo:{jid_c}"))
    await _drain_bg()
    assert runner.launches[l_nv]["step"] == "render"
    assert runner.launches[l_nv]["private_network"] is True
    assert runner.launches[l_nv]["request_payload"]["no_veo"] is True
    assert runner.launches[l_nv]["request_payload"]["out_mp4"].endswith(f"essayist_video_{jid_c}_cartoon_noveo.mp4")
    assert (await st.get_video_job(jid_c)).state == "done"

    # А явный клик `vid:render_anim14:<id>` запускает выборочное оживление сцен 1 и 4 (`animate_scenes=[1, 2]`, `private_network=False`)!
    l_up = len(runner.launches)
    await cb_handler(_FakeCQ(f"vid:render_anim14:{jid_c}"))
    await _drain_bg()
    assert runner.launches[l_up]["step"] == "render"
    assert runner.launches[l_up]["private_network"] is False
    assert runner.launches[l_up]["request_payload"]["animate_scenes"] == [1, 2]
    assert runner.launches[l_up]["request_payload"]["out_mp4"].endswith(f"essayist_video_{jid_c}_cartoon_anim14.mp4")
    cmd_c = vf.build_systemd_run_cmd(
        unit_name="essvid-99-render-1",
        step="render",
        work_dir=tmp_path / "wd_c",
        request_path=tmp_path / "req.json",
        result_path=tmp_path / "res.json",
        private_network=False,
        live_veo=True,
    )
    assert "PrivateNetwork=no" in cmd_c
    assert "--live-veo" not in cmd_c  # в pytest защищено от платных вызовов!

    cmd_3d = vf.build_systemd_run_cmd(
        unit_name="essvid-3d-test",
        step="render",
        work_dir=tmp_path,
        request_path=tmp_path / "r.json",
        result_path=tmp_path / "o.json",
        private_network=True,
        memory_max="1650M",
        memory_high="1350M",
        cpu_weight=60,
    )
    assert "MemoryMax=1650M" in cmd_3d and "MemoryHigh=1350M" in cmd_3d and "CPUWeight=60" in cmd_3d

    # 10. Регрессия Видео #37: дословный ввод текста распознаёт `текст - ...` и `нет, возьми мой текст дословноЖ ...`
    m_dash = vf._LITERAL_TEXT_RE.match("текст - Компания Sudo AI подключила девять LLM к Foundation Skills.")
    assert m_dash is not None and m_dash.group(1).startswith("Компания Sudo AI")
    m_ru_typo = vf._LITERAL_TEXT_RE.match("нет, возьми мой текст дословноЖ В тестах Sudo AI участвовали GPT-4o и Claude 3.5 Sonnet.")
    assert m_ru_typo is not None and "GPT-4o и Claude 3.5 Sonnet" in m_ru_typo.group(1)


@pytest.mark.asyncio
async def test_pavelmosk_video_tester_access_and_isolation(tmp_path: Path, monkeypatch):
    """Тестировщик `@pavelmosk` получает полный доступ к видео по `@username` (с автопривязкой `user_id` в SQLite),
    посторонние пользователи игнорируются, а каналы и задачи суперадмина надёжно изолированы."""
    st = store.Store(str(tmp_path / "essayist.db"), str(tmp_path / "publish.jsonl"))
    await st.init()
    await st.seed_default_video_testers(list(vf.DEFAULT_VIDEO_TESTER_USERNAMES), note="тестирование видео")
    bot = FakeBot()

    def _on_launch(kw: dict):
        step = kw["step"]
        if step == "script":
            return {
                "ok": True,
                "step": "script",
                "script": {
                    "lang": "ru",
                    "voiceover_ru": "Пыль Сахары кормит Амазонию фосфором через океан.",
                    "hud_title": "САХАРА // ФОСФОР",
                    "hud_tag": "НАУКА",
                    "beats": [
                        {"index": 1, "title": "ХУК", "visual": "пустыня и облако пыли", "sfx_hint": "whoosh"},
                        {"index": 2, "title": "ФИНАЛ", "visual": "зелёная Амазония", "sfx_hint": "chime"},
                    ],
                },
            }
        if step == "render":
            out_p = Path(kw["request_payload"]["out_mp4"])
            out_p.parent.mkdir(parents=True, exist_ok=True)
            out_p.write_bytes(b"\x00\x00\x00\x18ftypmp42TESTER")
            return {"ok": True, "step": "render", "mp4_path": str(out_p), "render": {"duration_s": 11.5, "size_mb": 1.8, "fps": 30}}
        return {"ok": True, "step": step}

    admin_channel = SimpleNamespace(channel_id=42, title="Admin Private Channel", niche="AI")

    async def _list_channels(uid: int):
        return [admin_channel] if uid == ADMIN_ID else []

    run_essay_mock = AsyncMock()
    runner = FakeRunner(_on_launch)
    ctx = vf.VideoFlowContext(
        st=st,
        admin_id=ADMIN_ID,
        list_channels_cb=_list_channels,
        run_essay_cb=run_essay_mock,
        runner=runner,
        jobs_dir=tmp_path / "jobs",
        use_opus=False,
    )
    ctx.sync_testers_from_rows(await st.list_video_testers())
    router = vf.create_video_router(ctx)
    cb_handler = router.callback_query.handlers[0].callback

    async def _drain_bg():
        for _ in range(40):
            await asyncio.sleep(0.01)
            if not vf._BG_TASKS:
                break
        if vf._BG_TASKS:
            await asyncio.gather(*list(vf._BG_TASKS), return_exceptions=True)

    # 1. Посторонний пользователь без допуска полностью игнорируется ($0.00, 0 задач)
    STRANGER_ID = 666111222
    m_stranger = make_message(bot, text="Сделай мне бесплатное видео", uid=STRANGER_ID, mid=10)
    m_stranger.from_user.username = "random_stranger"
    assert not ctx.is_video_user(m_stranger.from_user)
    await ctx.handle_grouped_input([m_stranger])
    assert await st.get_video_job(1) is None
    assert m_stranger._answers == []

    # 2. `@PavelMosk` (регистронезависимо, ранее неизвестный user_id) пишет тему -> задача создаётся, uid привязан в БД!
    PAVEL_ID = 777888999
    m_pavel = make_message(bot, text="Как пыль Сахары кормит Амазонию", uid=PAVEL_ID, mid=20)
    m_pavel.from_user.username = "PavelMosk"
    assert ctx.is_video_user(m_pavel.from_user)
    await ctx.handle_grouped_input([m_pavel])

    j_pavel = await st.get_video_job(1)
    assert j_pavel is not None and j_pavel.user_id == PAVEL_ID and j_pavel.state == "choose_format"
    testers = await st.list_video_testers()
    pavel_row = next(r for r in testers if r["username"] == "pavelmosk")
    assert pavel_row["user_id"] == PAVEL_ID and pavel_row["enabled"] == 1

    # Даже если позже в Telegram скрыт username, доступ по привязанному числовому user_id сохраняется
    ctx.sync_testers_from_rows(testers)
    assert ctx.is_video_user(SimpleNamespace(id=PAVEL_ID, username=None))

    cq_answers: list[str] = []

    def _make_cq(data: str, uid: int, uname: str | None = None):
        class _Msg:
            chat = SimpleNamespace(id=uid, type="private")
            photo = None
            audio = None
            video = None

            async def edit_text(self, text: str, reply_markup=None, **_kw):
                pass

            async def edit_reply_markup(self, reply_markup=None, **_kw):
                pass

            async def answer(self, txt: str, **kw):
                bot.sent_messages.append({"mid": bot._next_mid(), "chat_id": uid, "text": txt, **kw})

        class _CQ:
            def __init__(self):
                self.from_user = SimpleNamespace(id=uid, username=uname)
                self.data = data
                self.message = _Msg()
                self.bot = bot

            async def answer(self, text: str = "", **_kw):
                cq_answers.append(text)

        return _CQ()

    # 3. Если `@pavelmosk` нажмёт «📝 Разбор-эссе», каналы суперадмина НЕ светятся и задача возвращается в `choose_format`
    await cb_handler(_make_cq("vid:essay:1", PAVEL_ID, "pavelmosk"))
    assert run_essay_mock.await_count == 0
    assert (await st.get_video_job(1)).state == "choose_format"
    assert "нет подключённых каналов" in bot.sent_messages[-1]["text"]

    # 4. `@pavelmosk` проходит сценарий -> правит сцену -> рендерит MP4 без Veo -> получает кэшированный EN-дубль
    await cb_handler(_make_cq("vid:go:1", PAVEL_ID, "pavelmosk"))
    await cb_handler(_make_cq("vid:lang:1:ru:cartoon", PAVEL_ID, "pavelmosk"))
    await cb_handler(_make_cq("vid:len:1:4", PAVEL_ID, "pavelmosk"))
    await _drain_bg()
    j_pavel = await st.get_video_job(1)
    assert j_pavel is not None and j_pavel.state == "script_edit" and j_pavel.theme == "cartoon"

    m_pavel_edit = make_message(bot, text="Кадр 1: Ветер поднимает облако фосфора над дюнами", uid=PAVEL_ID, mid=21)
    m_pavel_edit.from_user.username = "pavelmosk"
    await ctx.handle_grouped_input([m_pavel_edit])
    assert (await st.get_video_job(1)).script_dict()["beats"][0]["visual"] == "Ветер поднимает облако фосфора над дюнами"

    wd_pavel = Path(j_pavel.work_dir)
    wd_pavel.mkdir(parents=True, exist_ok=True)
    await st.update_video_job(1, state="preview_ready")
    await cb_handler(_make_cq("vid:render_noveo:1", PAVEL_ID, "pavelmosk"))
    await _drain_bg()
    assert (await st.get_video_job(1)).state == "done"
    assert bot.sent_videos[-1]["chat_id"] == PAVEL_ID

    (wd_pavel / "final_en.mp4").write_bytes(b"\x00\x00\x00\x18ftypmp42ENPAVEL" * 900)
    vids_before = len(bot.sent_videos)
    await cb_handler(_make_cq("vid:duben:1", PAVEL_ID, "pavelmosk"))
    assert len(bot.sent_videos) == vids_before + 1
    assert bot.sent_videos[-1]["chat_id"] == PAVEL_ID

    # 5. Изоляция чужих задач: `@pavelmosk` НЕ может управлять задачей суперадмина (а суперадмин — может всеми)
    admin_jid = await st.create_video_job(user_id=ADMIN_ID, source_text="Секретный драфт админа", state="choose_format")
    cq_answers.clear()
    await cb_handler(_make_cq(f"vid:go:{admin_jid}", PAVEL_ID, "pavelmosk"))
    assert cq_answers[-1] == "Задача не найдена"
    assert (await st.get_video_job(admin_jid)).state == "choose_format"

    # 6. Отзыв доступа (`/vrevoke @pavelmosk` или по `user_id`) мгновенно закрывает вход без дублей в таблице
    await st.set_video_tester(PAVEL_ID, False)
    rows_after_revoke = await st.list_video_testers()
    pavel_rows = [r for r in rows_after_revoke if r["username"] == "pavelmosk" or r["user_id"] == PAVEL_ID]
    assert len(pavel_rows) == 1 and pavel_rows[0]["enabled"] == 0
    gi14n_rows = [r for r in rows_after_revoke if r["username"] == "gi14n"]
    assert len(gi14n_rows) == 1 and gi14n_rows[0]["enabled"] == 1
    ctx.sync_testers_from_rows(rows_after_revoke)
    assert not ctx.is_video_user(SimpleNamespace(id=PAVEL_ID, username="pavelmosk"))

    # 7. Админ-команды `bot.py`: `/vgrant`, `/vusers`, `/vrevoke` и `/start` тестера работают live без рестарта
    import bot as bot_mod
    from aiogram.filters import CommandObject

    monkeypatch.setattr(bot_mod, "st", st)
    monkeypatch.setattr(bot_mod, "ADMIN", ADMIN_ID)
    monkeypatch.setattr(bot_mod, "_video_ctx", ctx)

    m_vg = make_message(bot, text="/vgrant @pavelmosk тест видео", uid=ADMIN_ID, mid=50)
    await bot_mod.cmd_vgrant(m_vg, CommandObject(prefix="/", command="vgrant", args="@pavelmosk тест видео"))
    assert "@pavelmosk" in m_vg._answers[-1]["text"]
    assert ctx.is_video_user(SimpleNamespace(id=PAVEL_ID, username="pavelmosk"))

    m_vu = make_message(bot, text="/vusers", uid=ADMIN_ID, mid=51)
    await bot_mod.cmd_vusers(m_vu, CommandObject(prefix="/", command="vusers", args=""))
    assert "✅ @pavelmosk" in m_vu._answers[-1]["text"] and str(PAVEL_ID) in m_vu._answers[-1]["text"]

    m_start_pavel = make_message(bot, text="/start", uid=PAVEL_ID, mid=52)
    m_start_pavel.from_user.username = "pavelmosk"
    await bot_mod.cmd_start(m_start_pavel, CommandObject(prefix="/", command="start", args=None))
    assert "🎬 Доступ к генерации видео открыт" in m_start_pavel._answers[-1]["text"]

    m_vr = make_message(bot, text="/vrevoke @pavelmosk", uid=ADMIN_ID, mid=53)
    await bot_mod.cmd_vrevoke(m_vr, CommandObject(prefix="/", command="vrevoke", args="@pavelmosk"))
    assert "🚫" in m_vr._answers[-1]["text"]
    assert not ctx.is_video_user(SimpleNamespace(id=PAVEL_ID, username="pavelmosk"))


@pytest.mark.asyncio
async def test_wp0_timeouts_wp1_vlm_blocking_gate_all_paths_wp3_osint_and_wp9_vpub(
    tmp_path: Path, monkeypatch
):
    """WP0 (согласованный RuntimeMaxSec), WP1 (VLM FAIL блокирует ВСЕ входы в рендер и dub-en + cartoon VLM),
    WP3 (строчные бренды в OSINT), WP9 (`video_publications` и `/vpub`)."""
    # --- WP0: RuntimeMaxSec >= timeout + retry + 120 для preview-gen и rebuild-scene ---
    monkeypatch.setenv("VIDEO_SCENE_TIMEOUT_S", "300")
    monkeypatch.setenv("VIDEO_SCENE_RETRY_TIMEOUT_S", "210")
    rt_pgen = vf._compute_scene_unit_runtime_max("preview-gen", is_story=False)
    rt_rscene = vf._compute_scene_unit_runtime_max("rebuild-scene", is_story=False)
    assert rt_pgen >= 300 + 210 + 120
    assert rt_rscene >= 300 + 210 + 120

    # --- WP3: строчные бренды и латинские модели проходят OSINT-гейт, а мемы/шутки нет ---
    ok_j47, r_j47 = vf.should_auto_enrich_short_source("Повальное увлечение suzuki jimni sierra жителями японии")
    assert ok_j47 is True
    ok_brand, r_brand = vf.should_auto_enrich_short_source("почему в сша все ждут rivian r3")
    assert ok_brand is True and r_brand == "latin_brand_or_model"
    ok_meme, _ = vf.should_auto_enrich_short_source("сто лет назад люди боялись электричества а теперь боятся ии")
    assert ok_meme is False
    ok_buzz, _ = vf.should_auto_enrich_short_source("разработчики опять спорят про open source и deep learning")
    assert ok_buzz is False

    # --- WP1: VLM FAIL блокирует ВСЕ входы в рендер (`render`, `render_noveo`, `retry:render`, Veo upgrade из `done`, `dub-en`, recovery card) ---
    st = store.Store(str(tmp_path / "essayist_wp1.db"), str(tmp_path / "publish.jsonl"))
    await st.init()
    bot = FakeBot()

    def _on_launch(kw: dict):
        step = kw["step"]
        if step == "render":
            out_p = Path(kw["request_payload"]["out_mp4"])
            out_p.parent.mkdir(parents=True, exist_ok=True)
            out_p.write_bytes(b"\x00\x00\x00\x18ftypmp42FORCE")
            return {"ok": True, "step": "render", "mp4_path": str(out_p), "render": {"duration_s": 12.0, "size_mb": 1.2, "fps": 30}}
        return {"ok": True, "step": step}

    runner = FakeRunner(_on_launch)
    ctx = vf.VideoFlowContext(
        st=st,
        admin_id=ADMIN_ID,
        list_channels_cb=AsyncMock(return_value=[]),
        run_essay_cb=AsyncMock(),
        runner=runner,
        jobs_dir=tmp_path / "jobs",
        use_opus=True,
        enable_vlm_qc=True,
    )
    router = vf.create_video_router(ctx)
    cb_handler = router.callback_query.handlers[0].callback

    async def _drain_bg():
        for _ in range(40):
            await asyncio.sleep(0.01)
            if not vf._BG_TASKS:
                break
        if vf._BG_TASKS:
            await asyncio.gather(*list(vf._BG_TASKS), return_exceptions=True)

    jid = await st.create_video_job(user_id=ADMIN_ID, source_text="Jimny Sierra", state="preview_ready", theme="cartoon")
    wd = ctx.make_work_dir(jid)
    (wd / "voice_clean_48k.wav").write_bytes(b"RIFF0000WAVE")
    (wd / "contact_sheet_12.jpg").write_bytes(b"\xff\xd8\xffSHEET")
    await st.update_video_job(
        jid,
        work_dir=str(wd),
        sheet_path=str(wd / "contact_sheet_12.jpg"),
        job_overrides_json=json.dumps({
            "__vlm_fail": "1",
            "__vlm_override": "0",
            "__vlm_issues": json.dumps(["Shot 01: wide cream border"], ensure_ascii=False),
            "script_profile": "hook_first",
            "captions_mode": "karaoke",
        }, ensure_ascii=False),
    )

    def _cq(data: str):
        class _M:
            chat = SimpleNamespace(id=ADMIN_ID, type="private")
            photo = None
            audio = None
            video = None
            async def edit_text(self, *a, **kw): pass
            async def edit_reply_markup(self, *a, **kw): pass
        return SimpleNamespace(
            from_user=SimpleNamespace(id=ADMIN_ID, username="admin"),
            data=data,
            message=_M(),
            bot=bot,
            answer=AsyncMock(),
        )

    # Все обычные пути в рендер, апгрейд Veo и dub-en ЗАБЛОКИРОВАНЫ без запуска воркера!
    for cb_data in (f"vid:render:{jid}", f"vid:render_noveo:{jid}", f"vid:upgrade_veo:{jid}", f"vid:retry:{jid}:render", f"vid:duben:{jid}"):
        await cb_handler(_cq(cb_data))
        assert runner.launches == [], f"Render/dub should be blocked on VLM FAIL for {cb_data}"
    assert "VLM FAIL" in bot.sent_messages[-1]["text"]

    # Даже Veo-апгрейд из `done` при vlm_fail=1 без override заблокирован!
    await st.update_video_job(jid, state="done")
    assert await ctx.start_render_step(bot, ADMIN_ID, jid, no_veo=False) is False
    assert runner.launches == []

    # Карточка восстановления после рестарта (`recover_inflight_jobs`) тоже несёт предупреждающую клавиатуру VLM FAIL!
    await st.update_video_job(jid, state="rendering", unit_name="dead-unit", result_path=str(wd / "missing.json"))
    await ctx.recover_inflight_jobs(bot)
    rec_kb = bot.sent_messages[-1]["reply_markup"]
    rec_cbs = [b.callback_data for row in rec_kb.inline_keyboard for b in row]
    assert f"vid:force_render_noveo:{jid}" in rec_cbs and f"vid:render_noveo:{jid}" not in rec_cbs

    # Явное подтверждение (`vid:force_render_noveo`) ставит `__vlm_override='1'` и запускает рендер!
    await cb_handler(_cq(f"vid:force_render_noveo:{jid}"))
    await _drain_bg()
    assert len(runner.launches) == 1 and runner.launches[0]["step"] == "render"
    j_after = await st.get_video_job(jid)
    assert j_after is not None and j_after.job_overrides().get("__vlm_override") == "1" and j_after.state == "done"

    # Регрессия WP1 (Opus critic): возобновление `stage == "vlm"` после рестарта при verdict=FAIL тоже записывает `__vlm_fail='1'` и блокирует рендер!
    jid_rec_vlm = await st.create_video_job(user_id=ADMIN_ID, source_text="VLM resume test", state="previewing", theme="paper")
    wd_rv = ctx.make_work_dir(jid_rec_vlm)
    (wd_rv / "contact_sheet_12.jpg").write_bytes(b"\xff\xd8\xffSHEET")
    vlm_res_p = wd_rv / "res_vlm_1.json"
    vlm_res_p.write_text(json.dumps({"ok": True, "vlm": {"verdict": "FAIL", "issues": ["Shot 02: overlapping label"]}}), encoding="utf-8")
    await st.update_video_job(jid_rec_vlm, work_dir=str(wd_rv), unit_name=f"essvid-{jid_rec_vlm}-vlm-1", result_path=str(vlm_res_p))
    await ctx._await_preview_pipeline(bot, ADMIN_ID, jid_rec_vlm, 1, f"essvid-{jid_rec_vlm}-vlm-1", vlm_res_p, stage="vlm")
    j_rv = await st.get_video_job(jid_rec_vlm)
    assert j_rv is not None and j_rv.state == "preview_ready"
    assert j_rv.job_overrides().get("__vlm_fail") == "1"
    l_before_rv = len(runner.launches)
    assert await ctx.start_render_step(bot, ADMIN_ID, jid_rec_vlm) is False
    assert len(runner.launches) == l_before_rv

    # --- WP9: `video_publications` + `/vpub` сводка по `(script_profile, captions_mode)` ---
    import bot as bot_mod
    from aiogram.filters import CommandObject

    monkeypatch.setattr(bot_mod, "st", st)
    monkeypatch.setattr(bot_mod, "ADMIN", ADMIN_ID)
    m_pub1 = make_message(bot, text=f"/vpub {jid} shorts https://youtube.com/shorts/abc views=1200 hold3s=72.5 avg=88.0 comp=46.0 comments=9", uid=ADMIN_ID, mid=80)
    await bot_mod.cmd_vpub(m_pub1, CommandObject(prefix="/", command="vpub", args=f"{jid} shorts https://youtube.com/shorts/abc views=1200 hold3s=72.5 avg=88.0 comp=46.0 comments=9"))
    assert "hook_first/karaoke" in m_pub1._answers[-1]["text"]

    # Защита от OverflowError при views=inf / 1e40
    m_pub_inf = make_message(bot, text=f"/vpub {jid} reels views=inf comments=1e40", uid=ADMIN_ID, mid=82)
    await bot_mod.cmd_vpub(m_pub_inf, CommandObject(prefix="/", command="vpub", args=f"{jid} reels views=inf comments=1e40"))
    assert "✅" in m_pub_inf._answers[-1]["text"]

    m_sum = make_message(bot, text="/vpub", uid=ADMIN_ID, mid=81)
    await bot_mod.cmd_vpub(m_sum, CommandObject(prefix="/", command="vpub", args=""))
    sum_txt = m_sum._answers[-1]["text"]
    assert "karaoke" in sum_txt and "1200" in sum_txt and "72.5%" in sum_txt

    # --- @densancar: 1-строчный паспорт хука + детектор 10× выбросов к медиане канала и повторяющихся форматов + /outliers ---
    j_o1 = await st.create_video_job(user_id=ADMIN_ID, source_text="a", state="done", theme="paper")
    await st.update_video_job(j_o1, script_json=json.dumps({
        "voiceover_ru": "Google выпустила Gemini 4 с падением галлюцинаций на 93%. Второе предложение.",
        "active_variant": 0,
        "variants": [{"format": "numbers_scale", "angle_label": "ЦИФРЫ И МАСШТАБ", "voiceover_ru": "Google выпустила Gemini 4 с падением галлюцинаций на 93%. Второе предложение."}],
    }, ensure_ascii=False))
    j_o2 = await st.create_video_job(user_id=ADMIN_ID, source_text="b", state="done", theme="cinema")
    await st.update_video_job(j_o2, script_json=json.dumps({
        "voiceover_ru": "OpenAI выложила 260 файлов доказательства Римана на Lean 4. Второе.",
        "active_variant": 0,
        "variants": [{"format": "numbers_scale", "angle_label": "ЦИФРЫ И МАСШТАБ", "voiceover_ru": "OpenAI выложила 260 файлов доказательства Римана на Lean 4. Второе."}],
    }, ensure_ascii=False))
    j_b1 = await st.create_video_job(user_id=ADMIN_ID, source_text="c", state="done", theme="paper")
    j_b2 = await st.create_video_job(user_id=ADMIN_ID, source_text="d", state="done", theme="paper")
    j_b3 = await st.create_video_job(user_id=ADMIN_ID, source_text="e", state="done", theme="paper")
    # Базовая медиана shorts = 3000 (3 базовых ролика по 3000 + 2 выброса по 35000 и 42000 -> медиана 6 роликов с jid=1200 будет 3000!)
    await st.upsert_video_publication(j_b1, "shorts", views=3000)
    await st.upsert_video_publication(j_b2, "shorts", views=3000)
    await st.upsert_video_publication(j_b3, "shorts", views=3000)
    rec_o1 = await st.upsert_video_publication(j_o1, "shorts", views=36000)
    rec_o2 = await st.upsert_video_publication(j_o2, "shorts", views=42000)
    assert rec_o1["format_tag"] == "numbers_scale"
    assert "numbers_scale · ЦИФРЫ И МАСШТАБ · «Google выпустила Gemini 4" in rec_o1["concept_line"]
    out_rep = await st.analyze_video_publication_outliers(outlier_mult=10.0)
    assert out_rep["medians"]["shorts"] == 3000.0
    pf_map = {x["format_tag"]: x for x in out_rep["proven_formats"]}
    assert pf_map["numbers_scale"]["hits_10x"] == 2 and pf_map["numbers_scale"]["is_proven_10x"] is True

    m_sum2 = make_message(bot, text="/vpub", uid=ADMIN_ID, mid=85)
    await bot_mod.cmd_vpub(m_sum2, CommandObject(prefix="/", command="vpub", args=""))
    sum2_txt = m_sum2._answers[-1]["text"]
    assert "РАБОЧИЙ ШАБЛОН" in sum2_txt and "numbers_scale" in sum2_txt and "порог 10× = 30000" in sum2_txt

    # Проверка /outliers по локальной тестовой twidgest.db (отсев мега-аккаунта с медианой 5000, пропуск нишевого 15× выброса!)
    tw_test_db = tmp_path / "tw_outliers.db"
    import sqlite3 as _sq3
    with _sq3.connect(str(tw_test_db)) as c_tw:
        c_tw.execute(
            "CREATE TABLE digest_queue ("
            "id INTEGER PRIMARY KEY AUTOINCREMENT, twitter_username TEXT, tweet_id TEXT, text TEXT, "
            "url TEXT, likes INTEGER, retweets INTEGER, queued_at TEXT, cluster_id INTEGER)"
        )
        # Мега-аккаунт (медиана = 5000 > 1500 -> отсеивается даже при 60000 лайков!)
        for k, lk in enumerate([5000, 5000, 5000, 60000], 1):
            c_tw.execute("INSERT INTO digest_queue(twitter_username,tweet_id,text,url,likes,retweets,queued_at) VALUES(?,?,?,?,?,?,datetime('now'))",
                         ("mega_corp", f"m{k}", f"Mega post {k}", f"https://x.com/mega_corp/status/1000000000{k}", lk, 0))
        # Нишевый аккаунт (медиана = 100 <= 1500 -> пост на 1500 лайков = 15.0× -> попадает в /outliers!)
        for k, lk in enumerate([90, 100, 100, 110, 1500], 1):
            c_tw.execute("INSERT INTO digest_queue(twitter_username,tweet_id,text,url,likes,retweets,queued_at) VALUES(?,?,?,?,?,?,datetime('now'))",
                         ("niche_lab", f"n{k}", f"Niche breakthrough post {k} with concrete data", f"https://x.com/niche_lab/status/2000000000{k}", lk, 0))
    monkeypatch.setattr(bot_mod, "TWIDGEST_DB", str(tw_test_db))
    m_out = make_message(bot, text="/outliers", uid=ADMIN_ID, mid=86)
    await bot_mod.cmd_outliers(m_out, CommandObject(prefix="/", command="outliers", args=""))
    out_ans = m_out._answers[-1]["text"]
    assert "niche_lab" in out_ans and "15.0×" in out_ans and "mega_corp" not in out_ans


@pytest.mark.asyncio
async def test_job54_fal_422_honest_telegram_alert_and_duplicate_suppression(tmp_path: Path) -> None:
    """$0.00 регресс #54: при `fal.ai HTTP 422` в `cartoon` бот пишет честную ошибку
    `Nano Banana / fal.ai отклонил промпт иллюстрации (HTTP 422)` (БЕЗ `Sonnet` / `Canvas`)
    и подавляет дублирующиеся одинаковые алерты в одну секунду.
    """
    st = store.Store(str(tmp_path / "ess_54.db"))
    await st.init()
    bot = FakeBot()
    ctx = vf.VideoFlowContext(
        st=st,
        admin_id=ADMIN_ID,
        list_channels_cb=AsyncMock(return_value=[]),
        run_essay_cb=AsyncMock(),
        jobs_dir=tmp_path / "jobs_54",
    )

    err_422_a = (
        'RuntimeError: fal.ai terminal result HTTP 422 (request_id=01a2711b-c497-7831-a1be-071fcaa283dc): '
        '{"detail":[{"loc":["body"],"msg":"The model did not generate the expected output for this prompt. '
        'This may occur for several reasons, including unsafe content"}]}'
    )
    err_422_b = (
        'RuntimeError: fal.ai terminal result HTTP 422 (request_id=01a2711c-0ad1-78c0-81f9-19cadd2dbf55): '
        '{"detail":[{"loc":["body"],"msg":"The model did not generate the expected output for this prompt. '
        'This may occur for several reasons, including unsafe content"}]}'
    )

    # 1) Честный текст ошибки по реальному этапу/движку
    msg_422, sig_a = ctx._format_scene_failure_alert(54, "cartoon", err_422_a)
    _, sig_b = ctx._format_scene_failure_alert(54, "cartoon", err_422_b)
    assert "Nano Banana / fal.ai отклонил промпт иллюстрации (HTTP 422)" in msg_422
    assert "Sonnet" not in msg_422 and "Canvas" not in msg_422
    assert sig_a == sig_b  # разные request_id дают один и тот же ключ дедупликации!

    msg_canvas, _ = ctx._format_scene_failure_alert(55, "paper", "Preflight failed: blank frame")
    assert "не смог собрать сцену Canvas" in msg_canvas

    msg_3d, _ = ctx._format_scene_failure_alert(56, "three3d", "WebGL shader compile error")
    assert "Three.js" in msg_3d and "Canvas" not in msg_3d

    # 2) Подавление второго одинакового алерта при двойном сбое в одну секунду
    jid = await st.create_video_job(user_id=ADMIN_ID, source_text="Brad Smith tweet", state="previewing", theme="cartoon")
    await ctx._fail_to_scene_failed(bot, ADMIN_ID, jid, err_422_a)
    assert len(bot.sent_messages) == 1
    assert "Nano Banana / fal.ai отклонил промпт иллюстрации (HTTP 422)" in bot.sent_messages[0]["text"]
    assert "Sonnet" not in bot.sent_messages[0]["text"]

    # Сразу второй повтор с другим request_id=01a2711c в пределах окна дедупликации -> 0 лишних сообщений в Telegram!
    await st.update_video_job(jid, state="previewing")
    await ctx._fail_to_scene_failed(bot, ADMIN_ID, jid, err_422_b)
    assert len(bot.sent_messages) == 1


@pytest.mark.asyncio
async def test_stage1_dual_voice_selector_stale_card_rev_and_busy_edit_bounce(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Проверяет Stage 1:
    1) Условную кнопку выбора голоса (`author_male` / `sister_female`): скрыта при пустом `ELEVENLABS_VOICE_ID_SISTER`,
       видна и пробрасывает `voice_key` + `gender` в сценарист/превью при обоих заданных ID.
    2) Защиту от устаревшей карточки превью по `rev` (`vid:render_noveo:<id>:<old_rev>` отклоняется без запуска воркера).
    3) Отклонение текстовой правки сцены во время активного `rendering` / `previewing` без потери состояния.
    """
    st = store.Store(str(tmp_path / "stage1_ui.db"), str(tmp_path / "pub.jsonl"))
    await st.init()
    bot = FakeBot()
    runner = FakeRunner(
        lambda kw: {
            "ok": True,
            "step": kw["step"],
            "script": {
                "lang": "ru",
                "voiceover_ru": "Я открыла серверный шкаф и увидела мигающий индикатор резервного шлюза.",
                "hud_title": "ШЛЮЗ // РЕЗЕРВ",
                "hud_tag": "СЕТИ",
                "beats": [
                    {"index": 1, "title": "ШКАФ", "visual": "открытая дверца серверного шкафа"},
                    {"index": 2, "title": "ШЛЮЗ", "visual": "патч-корд в резервном порту"},
                    {"index": 3, "title": "ЛОГ", "visual": "стрелка манометра нагрузки"},
                    {"index": 4, "title": "ИТОГ", "visual": "зелёный тумблер питания"},
                ],
            },
        }
    )
    ctx = vf.VideoFlowContext(
        st=st,
        admin_id=ADMIN_ID,
        list_channels_cb=AsyncMock(return_value=[]),
        run_essay_cb=AsyncMock(),
        runner=runner,
        jobs_dir=tmp_path / "jobs",
        use_opus=False,
    )
    router = vf.create_video_router(ctx)
    cb_handler = router.callback_query.handlers[0].callback

    # 1) Без ELEVENLABS_VOICE_ID_SISTER кнопка голоса скрыта
    monkeypatch.setenv("ELEVENLABS_VOICE_ID", "voice_male_111")
    monkeypatch.delenv("ELEVENLABS_VOICE_ID_SISTER", raising=False)
    kb_single = vf._kb_script_edit(10, script={"beats": [{}]}, voice_key="author_male")
    cbs_single = [b.callback_data for row in kb_single.inline_keyboard for b in row]
    assert not any(c.startswith("vid:voice:") for c in cbs_single)

    # При заданном ELEVENLABS_VOICE_ID_SISTER появляется переключатель голоса
    monkeypatch.setenv("ELEVENLABS_VOICE_ID_SISTER", "voice_sister_222")
    kb_dual = vf._kb_script_edit(10, script={"beats": [{}]}, voice_key="author_male")
    cbs_dual = [b.callback_data for row in kb_dual.inline_keyboard for b in row]
    assert "vid:voice:10:author_male" in cbs_dual
    assert "vid:voice:10:sister_female" in cbs_dual

    jid = await st.create_video_job(
        user_id=ADMIN_ID,
        source_text="Резервный шлюз дата-центра",
        state="script_edit",
        theme="cinema",
    )
    await st.update_video_job(
        jid,
        script_json=json.dumps({
            "lang": "ru",
            "voiceover_ru": "Я проверил резервный шлюз.",
            "beats": [{"index": 1, "title": "ШКАФ", "visual": "шкаф"}, {"index": 2, "title": "ИТОГ", "visual": "тумблер"}],
        }, ensure_ascii=False),
    )
    cq_answers: list[str] = []

    def _cq(data: str):
        class _M:
            chat = SimpleNamespace(id=ADMIN_ID, type="private")
            photo = None
            audio = None
            video = None
            async def edit_text(self, *a, **kw): pass
            async def edit_reply_markup(self, *a, **kw): pass
        return SimpleNamespace(
            from_user=SimpleNamespace(id=ADMIN_ID, username="admin"),
            data=data,
            message=_M(),
            bot=bot,
            answer=AsyncMock(side_effect=lambda txt="", **kw: cq_answers.append(txt)),
        )

    await cb_handler(_cq(f"vid:voice:{jid}:sister_female"))
    j_v = await st.get_video_job(jid)
    assert j_v is not None and j_v.job_overrides().get("voice_key") == "sister_female"
    assert j_v.script_dict().get("narrator_gender") == "female"

    # 2) Защита от устаревшей карточки превью по `rev`: текущая ревизия = 3, клик со старой карточки `:2` блокируется!
    await st.update_video_job(
        jid,
        state="preview_ready",
        job_overrides_json=json.dumps({"voice_key": "sister_female", "__card_rev": "3"}),
    )
    l_before = len(runner.launches)
    await cb_handler(_cq(f"vid:render_noveo:{jid}:2"))
    assert len(runner.launches) == l_before
    assert any("Карточка устарела" in a for a in cq_answers)

    # 3) Текстовая правка `Сцена 1: ...` во время активного `rendering` вежливо отклоняется без поломки задачи
    await st.update_video_job(jid, state="rendering")
    m_busy = make_message(bot, text="Сцена 1: Новый кадр во время рендера", mid=505)
    await ctx.handle_grouped_input([m_busy])
    assert len(runner.launches) == l_before
    assert any("дождись окончания" in a["text"].lower() for a in m_busy._answers)


@pytest.mark.asyncio
async def test_gi14n_true_crime_ui_and_daily_tester_quotas(tmp_path: Path, monkeypatch):
    """Проверяет доступ и суточные квоты для `@Gi14n` + шаблон `🕵️ True Crime` за $0.00:
    1) `@Gi14n` авто-привязывается в SQLite (и поддерживается `VIDEO_ALLOWED_USERS` по числовому `user_id`), выбирает `🕵️ True Crime` -> авто-голос `sister_female` + `$0` нуар-ревалидация.
    2) По умолчанию (`TESTER_ALLOW_PAID_I2V=1`, `DEFAULT_TESTER_DAILY_NANOBANANA_CAP=40`) НИКАКИЕ кнопки качества не скрыты: тестеру доступен боевой рендер `✨ Оживить сцены 1 и 4 + MP4` на Muse, выбор голоса и поцелевая правка кадров.
    3) Лимит `TESTER_DAILY_NANOBANANA_CAP` (в тесте `=5`, в проде `=40`) пропускает 4 кадра превью + 1 целевую правку (`5/5`), блокирует полный реролл (`5+4>5`), но оставляет рендер MP4.
    4) Лимит `TESTER_DAILY_VIDEO_CAP` (в тесте `=2`, в проде `=10`) разрешает правки внутри 2-го ролика, блокирует запуск 3-го ролика у тестера и не ограничивает `ADMIN_ID`.
    """
    assert vf.DEFAULT_TESTER_DAILY_VIDEO_CAP == 10
    assert vf.DEFAULT_TESTER_DAILY_NANOBANANA_CAP == 40
    assert vf.DEFAULT_TESTER_DAILY_I2V_SEC_CAP == 100
    monkeypatch.delenv("TESTER_ALLOW_PAID_I2V", raising=False)
    assert vf._is_tester_paid_i2v_allowed() is True

    monkeypatch.setenv("ELEVENLABS_VOICE_ID", "voice_male_111")
    monkeypatch.setenv("ELEVENLABS_VOICE_ID_SISTER", "voice_sister_222")
    monkeypatch.setenv("TESTER_DAILY_VIDEO_CAP", "2")
    monkeypatch.setenv("TESTER_DAILY_NANOBANANA_CAP", "5")
    monkeypatch.setenv("TESTER_DAILY_I2V_SEC_CAP", "14")
    monkeypatch.setenv("VIDEO_ALLOWED_USERS", "999111222")

    st = store.Store(str(tmp_path / "gi14n.db"), str(tmp_path / "pub.jsonl"))
    await st.init()
    await st.seed_default_video_testers(list(vf.DEFAULT_VIDEO_TESTER_USERNAMES), note="True Crime Dzen")
    assert "gi14n" in vf.DEFAULT_VIDEO_TESTER_USERNAMES

    bot = FakeBot()

    def _on_launch(kw: dict):
        step = kw["step"]
        wd = Path(kw["work_dir"])
        wd.mkdir(parents=True, exist_ok=True)
        if step == "script":
            return {
                "ok": True,
                "step": "script",
                "script": {
                    "lang": "ru",
                    "voiceover_ru": (
                        "В ноябре 1896 года на камине запертого кабинета нашли три монеты. "
                        "Дверь была заперта изнутри, а окна опечатаны сургучом. "
                        "На замочной скважине осталась тонкая царапина от струны. "
                        "Почему владелец ключа сам пришёл в участок через сутки?"
                    ),
                    "hud_title": "КАБИНЕТ // ТРИ МОНЕТЫ",
                    "hud_tag": "АРХИВ",
                    "beats": [
                        {"index": 1, "title": "КАБИНЕТ", "visual": "Монеты на камине", "keyframe_prompt": "Bloody corpse near fireplace"},
                        {"index": 2, "title": "ОКНО", "visual": "Сургучная печать", "keyframe_prompt": "Wax seal on dark window"},
                        {"index": 3, "title": "ЗАМОК", "visual": "Царапина на скважине", "keyframe_prompt": "Brass keyhole macro"},
                        {"index": 4, "title": "УЧАСТОК", "visual": "Силуэт под фонарём", "keyframe_prompt": "Coat silhouette in fog"},
                    ],
                },
            }
        if step in ("preview-gen", "rebuild-scene"):
            tgt = kw["request_payload"].get("target_indices") or []
            n_calls = len(tgt) if tgt else 4
            (wd / "voice_clean_48k.wav").write_bytes(b"RIFF0000WAVE")
            (wd / "preview_audio.mp3").write_bytes(b"ID3TC")
            (wd / "contact_sheet_12.jpg").write_bytes(b"\xff\xd8\xff\xe0JFIF")
            return {
                "ok": True,
                "step": step,
                "theme": kw["request_payload"].get("theme", "true_crime"),
                "scene_source": "true_crime_nano_banana",
                "tts_path": str(wd / "voice_clean_48k.wav"),
                "preview_mp3": str(wd / "preview_audio.mp3"),
                "sheet_path": str(wd / "contact_sheet_12.jpg"),
                "duration_s": 17.5,
                "flux_calls": n_calls,
                "flux_ok": n_calls,
                "flux_cost_usd": round(n_calls * 0.0398, 4),
                "cartoon_shots": 4,
            }
        if step == "preflight-sheet":
            return {
                "ok": True,
                "step": "preflight-sheet",
                "sheet_path": str(wd / "contact_sheet_12.jpg"),
                "preflight": {"ok": True, "theme": "true_crime"},
            }
        if step == "render":
            out_p = Path(kw["request_payload"]["out_mp4"])
            out_p.parent.mkdir(parents=True, exist_ok=True)
            out_p.write_bytes(b"\x00\x00\x00\x18ftypmp42TC")
            return {
                "ok": True,
                "step": "render",
                "no_veo": bool(kw["request_payload"].get("no_veo", True)),
                "mp4_path": str(out_p),
                "render": {"duration_s": 17.5, "size_mb": 2.1, "fps": 30},
            }
        return {"ok": True, "step": step}

    runner = FakeRunner(_on_launch)
    ctx = vf.VideoFlowContext(
        st=st,
        admin_id=ADMIN_ID,
        list_channels_cb=AsyncMock(return_value=[]),
        run_essay_cb=AsyncMock(),
        runner=runner,
        jobs_dir=tmp_path / "jobs",
        use_opus=False,
        enable_vlm_qc=False,
    )
    ctx.sync_testers_from_rows(await st.list_video_testers())
    router = vf.create_video_router(ctx)
    cb_handler = router.callback_query.handlers[0].callback

    async def _drain():
        for _ in range(40):
            await asyncio.sleep(0.01)
            if not vf._BG_TASKS:
                break
        if vf._BG_TASKS:
            await asyncio.gather(*list(vf._BG_TASKS), return_exceptions=True)

    def _cq(data: str, uid: int, uname: str):
        class _M:
            chat = SimpleNamespace(id=uid, type="private")
            photo = None
            audio = None
            video = None
            async def edit_text(self, *a, **kw): pass
            async def edit_caption(self, *a, **kw): pass
            async def edit_reply_markup(self, *a, **kw): pass
        return SimpleNamespace(
            from_user=SimpleNamespace(id=uid, username=uname),
            data=data,
            message=_M(),
            bot=bot,
            answer=AsyncMock(),
        )

    # 1. Вход `@Gi14n` -> создание Ролика #1 -> переключение на `🕵️ True Crime` -> авто-голос `sister_female` + чистка NSFW!
    GI14N_ID = 888414001
    m1 = make_message(bot, text="Тайна запертого кабинета на Мойке в 1896 году", uid=GI14N_ID, mid=101)
    m1.from_user.username = "Gi14n"
    assert ctx.is_video_user(m1.from_user)
    await ctx.handle_grouped_input([m1])
    testers = await st.list_video_testers()
    gi_row = next(r for r in testers if r["username"] == "gi14n")
    assert gi_row["user_id"] == GI14N_ID and gi_row["enabled"] == 1

    await cb_handler(_cq("vid:go:1", GI14N_ID, "Gi14n"))
    await cb_handler(_cq("vid:lang:1:ru", GI14N_ID, "Gi14n"))
    assert (await st.get_video_job(1)).state == "choose_length"
    await cb_handler(_cq("vid:len:1:4", GI14N_ID, "Gi14n"))
    await _drain()

    await cb_handler(_cq("vid:theme:1:true_crime", GI14N_ID, "Gi14n"))
    j1 = await st.get_video_job(1)
    assert j1 is not None and j1.theme == "true_crime"
    sc1 = j1.script_dict() or {}
    assert sc1.get("voice_key") == "sister_female"
    assert sc1.get("narrator_gender") == "female"
    assert "fal_nsfw_risk" in (sc1.get("pre_preview_warning_codes") or [])
    assert "corpse" not in sc1["beats"][0]["keyframe_prompt"].lower()
    kb_tc = vf._kb_script_edit(1, script=sc1)
    tc_btn_texts = [b.text for row in kb_tc.inline_keyboard for b in row]
    assert any("🎙 Автор (М)" in t for t in tc_btn_texts)
    assert any("✅ 🎙 Сестра (Ж)" in t for t in tc_btn_texts)
    assert any("нуар-кадра" in t for t in tc_btn_texts)

    # Доступ по числовому `user_id` через `VIDEO_ALLOWED_USERS` также работает сразу без username
    assert ctx.is_video_user(SimpleNamespace(id=999111222, username=None))

    # 2. Превью Ролика #1 списывает 4 из 5 сцен Nano Banana, а кнопка `✨ Оживить сцены 1 и 4 + MP4` ОТКРЫТА для тестера!
    await cb_handler(_cq("vid:prev:1", GI14N_ID, "Gi14n"))
    await _drain()
    usage_after_p1 = await st.get_tester_daily_usage(GI14N_ID)
    assert usage_after_p1["videos_used"] == 1 and usage_after_p1["scenes_used"] == 4
    photo_kb = bot.sent_photos[-1]["reply_markup"]
    photo_cbs = [b.callback_data for row in photo_kb.inline_keyboard for b in row]
    # Кнопки `🔥 Живое видео: ВСЕ сцены` и `✨ Живой ритм` стоят первыми строками сразу после генерации сцен!
    assert photo_kb.inline_keyboard[0][0].callback_data.startswith("vid:render_full:1")
    assert "Живое видео: ВСЕ сцены" in photo_kb.inline_keyboard[0][0].text and "+$" in photo_kb.inline_keyboard[0][0].text
    assert photo_kb.inline_keyboard[1][0].callback_data.startswith("vid:render_rhythm:1")
    assert "Живой ритм: 3/4 сцен" in photo_kb.inline_keyboard[1][0].text
    assert any(c.startswith("vid:render_noveo:1") for c in photo_cbs)

    # Даже если VLM вернул FAIL, кнопки `full` и `rhythm` остаются первыми строками (`vid:force_render_full`, `vid:force_render_rhythm`)!
    kb_vlm_fail = vf._kb_preview_ready(1, theme="true_crime", veo_est_cost_usd=1.28, rhythm_est_cost_usd=0.96, vlm_fail=True, rev=1)
    assert kb_vlm_fail.inline_keyboard[0][0].callback_data == "vid:force_render_full:1:1"
    assert "+$1.28" in kb_vlm_fail.inline_keyboard[0][0].text
    assert kb_vlm_fail.inline_keyboard[1][0].callback_data == "vid:force_render_rhythm:1:1"
    assert "+$0.96" in kb_vlm_fail.inline_keyboard[1][0].text

    # 3. Целевая правка 1 кадра (`4 + 1 = 5 <= 5`) проходит, а полный реролл 4 кадров (`5 + 4 > 5`) блокируется!
    m_sc_edit = make_message(bot, text="Кадр 2: Старинный ключ и сургучная печать на зелёном сукне", uid=GI14N_ID, mid=102)
    m_sc_edit.from_user.username = "Gi14n"
    await ctx.handle_grouped_input([m_sc_edit])
    await _drain()
    usage_after_ed = await st.get_tester_daily_usage(GI14N_ID)
    assert usage_after_ed["scenes_used"] == 5

    l_before_rscene = len(runner.launches)
    rev_cur = vf._get_card_rev(await st.get_video_job(1))
    await cb_handler(_cq(f"vid:rscene:1:{rev_cur}", GI14N_ID, "Gi14n"))
    assert len(runner.launches) == l_before_rscene
    assert "лимит сцен Nano Banana" in bot.sent_messages[-1]["text"]

    # Тестовому пользователю доступен боевой рендер `✨ Живой ритм: 3/4 сцен` (`vid:render_rhythm`, 12с <= 14с суточного лимита)!
    l_before_rhythm = len(runner.launches)
    await cb_handler(_cq(f"vid:render_rhythm:1:{rev_cur}", GI14N_ID, "Gi14n"))
    await _drain()
    assert runner.launches[l_before_rhythm]["step"] == "render"
    assert runner.launches[l_before_rhythm]["request_payload"]["animate_scenes"] == [1, 2, 4]
    assert (await st.get_video_job(1)).state == "done"

    # Фиксируем 12 секунд I2V за сегодня и проверяем `TESTER_DAILY_I2V_SEC_CAP=14`:
    # запрос `full` на ещё 4 новых секунды (`12 + 4 = 16 > 14`) блокируется у тестера, а статика `$0.00` остаётся открыта!
    await st.record_cost(0, GI14N_ID, True, 0, 0, 0, cost_usd=0.96, kind="video_veo", chars=12)
    usage_i2v_now = await st.get_tester_daily_usage(GI14N_ID)
    assert usage_i2v_now["i2v_sec_used"] >= 12
    l_before_cap = len(runner.launches)
    await cb_handler(_cq(f"vid:render_full:1:{rev_cur}", GI14N_ID, "Gi14n"))
    assert len(runner.launches) == l_before_cap
    assert "суточный лимит живого видео I2V" in bot.sent_messages[-1]["text"]

    # 4. Ролик #2 проходит (и текстовая правка внутри Ролика #2 разрешена), а Ролик #3 блокируется по `TESTER_DAILY_VIDEO_CAP=2`!
    m2 = make_message(bot, text="/v Дело об исчезнувшем саквояже на Николаевском вокзале", uid=GI14N_ID, mid=103)
    m2.from_user.username = "Gi14n"
    await ctx.handle_grouped_input([m2])
    await _drain()
    assert (await st.get_video_job(2)).state == "script_edit"
    # Текстовая правка текущего 2-го ролика НЕ блокируется (`exclude_job_id=2` видит только 1 другой ролик < 2)
    m2_edit = make_message(bot, text="Сделай финальный вопрос острее", uid=GI14N_ID, mid=104)
    m2_edit.from_user.username = "Gi14n"
    await ctx.handle_grouped_input([m2_edit])
    await _drain()
    assert (await st.get_video_job(2)).state == "script_edit"

    l_before_v3 = len(runner.launches)
    m3 = make_message(bot, text="/v Третья история за день сверх лимита", uid=GI14N_ID, mid=105)
    m3.from_user.username = "Gi14n"
    await ctx.handle_grouped_input([m3])
    await _drain()
    assert len(runner.launches) == l_before_v3
    assert "2 из 2" in bot.sent_messages[-1]["text"]

    # Суперадмин (`ADMIN_ID`) не ограничен суточными лимитами тестеров
    for adm_i in range(3):
        m_adm = make_message(bot, text=f"/v Админский ролик #{adm_i}", uid=ADMIN_ID, mid=200 + adm_i)
        await ctx.handle_grouped_input([m_adm])
        await _drain()
    assert len([j for j in runner.launches if j["step"] == "script"]) >= 6

    # Аварийный флаг `TESTER_ALLOW_PAID_I2V=0` также работает, если понадобится временно выключить платный I2V у тестеров
    monkeypatch.setenv("TESTER_ALLOW_PAID_I2V", "0")
    assert vf._is_tester_paid_i2v_allowed() is False
    kb_off = vf._kb_preview_ready(1, theme="true_crime", allow_paid_i2v=ctx._allow_paid_i2v_for_user(GI14N_ID))
    assert not any(
        b.callback_data.startswith(("vid:render_full:", "vid:render_rhythm:", "vid:render_anim14:"))
        for row in kb_off.inline_keyboard
        for b in row
    )


@pytest.mark.asyncio
async def test_post_job87_card_voice_profile_and_nonblocking_nb_vlm_note(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Проверяет UI-фиксы по итогам `job_87` ($0.00):
    1) Карточка Шага 1 на шаблонах Nano Banana (`true_crime` / `cinema` / `cartoon`) скрывает `🖼 Авто-фото ($0.00)`,
       показывает реальный активный профиль озвучки (`🎙 Автор (М) · author_male · v2` / `🎙 Сестра (Ж) · sister_female · v2`)
       вместо захардкоженного `clone_clean · v2`, считает произносимые слова и обновляет подсказку на `Сцена 2: Крупный план сургучной печати`.
    2) Вердикт `VLM FAIL` на Nano Banana шаблонах (`true_crime` / `cinema` / `cartoon`) НЕ блокирует рендер (`__vlm_fail == "0"`),
       показывается как `⚠️ VLM-заметка (не блокирует рендер)` и оставляет штатную кнопку `vid:render_anim14`.
    """
    monkeypatch.setenv("ELEVENLABS_VOICE_ID", "voice_male_test")
    monkeypatch.setenv("ELEVENLABS_VOICE_ID_SISTER", "voice_sister_test")

    tc_script_male = {
        "theme": "true_crime",
        "lang": "ru",
        "voice_key": "author_male",
        "hud_title": "АРХИВ // 1537",
        "voiceover_ru": "Пустой кувшин стоял у свечи в каменном шатре 1537 года.",
        "media_queries": ["ambroise pare portrait", "siege of turin"],
        "beats": [
            {"index": 1, "title": "ШАТЁР", "visual": "Пустой кувшин у восковой свечи"},
            {"index": 2, "title": "ПОВЯЗКА", "visual": "Чистый льняной бинт на дубовом столе"},
            {"index": 3, "title": "УТРО", "visual": "Спящие силуэты в полумраке"},
            {"index": 4, "title": "ТРАКТАТ", "visual": "Сургучная печать на рукописи"},
        ],
    }
    card_male = vf._format_script_card(87, tc_script_male)
    assert "clone_clean" not in card_male
    assert "author_male · v2" in card_male
    assert "Авто-фото" not in card_male
    assert "Кадр 2: Крупный план сургучной печати" in card_male
    # 9 слов в тексте + `1537` (4 произносимых слова) = 13 произносимых слов!
    assert "13 слов" in card_male

    tc_script_female = {**tc_script_male, "voice_key": "sister_female"}
    card_female = vf._format_script_card(87, tc_script_female)
    assert "sister_female · v2" in card_female

    # Проверяем неблокирующий VLM FAIL на `true_crime`
    st = store.Store(str(tmp_path / "nb_vlm.db"))
    await st.init()
    bot = FakeBot()

    class _NbVlmFailRunner:
        def __init__(self) -> None:
            self._res: dict[str, dict] = {}

        async def launch(self, **kw) -> None:
            step = kw["step"]
            unit = kw["unit_name"]
            wd: Path = kw["work_dir"]
            wd.mkdir(parents=True, exist_ok=True)
            if step == "preview-gen":
                (wd / "voice_clean_48k.wav").write_bytes(b"RIFF")
                mp3 = wd / "preview_audio.mp3"
                mp3.write_bytes(b"ID3")
                sheet = wd / "contact_sheet_12.jpg"
                sheet.write_bytes(b"\xff\xd8\xffTC")
                res = {
                    "ok": True,
                    "step": "preview-gen",
                    "theme": "true_crime",
                    "cost_usd": 0.04,
                    "tts_chars": 210,
                    "flux_cost_usd": 0.16,
                    "flux_calls": 4,
                    "flux_ok": 4,
                    "flux_generated": 4,
                    "duration_s": 19.5,
                    "preview_mp3": str(mp3),
                    "sheet_path": str(sheet),
                    "scene_source": "true_crime_nano_banana",
                    "anim14_est_cost_usd": 0.64,
                }
            elif step == "preflight-sheet":
                sheet = wd / "contact_sheet_12.jpg"
                res = {
                    "ok": True,
                    "step": "preflight-sheet",
                    "sheet_path": str(sheet),
                    "preflight": {"ok": True, "theme": "true_crime", "errors": [], "max_subs": 1},
                }
            elif step == "vlm-critique":
                res = {
                    "ok": True,
                    "step": "vlm-critique",
                    "vlm": {
                        "ok": True,
                        "verdict": "FAIL",
                        "passed_count": 3,
                        "total_checks": 4,
                        "elapsed_s": 4.2,
                        "issues": ["Frame 2 bandage looks dark in shadow"],
                    },
                }
            else:
                raise AssertionError(f"Unexpected step {step} for NB non-blocking VLM!")
            self._res[unit] = res
            kw["result_path"].write_text(json.dumps(res), encoding="utf-8")

        async def wait_result(self, unit_name: str, result_path: Path, *, max_wait_s: float = 640.0) -> dict:
            return self._res[unit_name]

        async def is_active(self, unit_name: str) -> bool:
            return False

        async def stop(self, unit_name: str) -> None:
            pass

    ctx = vf.VideoFlowContext(
        st=st,
        admin_id=ADMIN_ID,
        list_channels_cb=AsyncMock(return_value=[]),
        run_essay_cb=AsyncMock(),
        runner=_NbVlmFailRunner(),  # type: ignore[arg-type]
        jobs_dir=tmp_path / "jobs_nb",
        use_opus=True,
        enable_vlm_qc=True,
    )
    jid = await st.create_video_job(
        user_id=ADMIN_ID,
        source_text="Ambroise Pare 1537",
        state="script_edit",
        theme="true_crime",
    )
    await st.update_video_job(jid, script_json=json.dumps(tc_script_male, ensure_ascii=False))
    assert await ctx.start_preview_step(bot, ADMIN_ID, jid) is True
    for _ in range(10):
        if not vf._BG_TASKS:
            break
        await asyncio.gather(*list(vf._BG_TASKS))

    j_nb = await st.get_video_job(jid)
    assert j_nb is not None and j_nb.state == "preview_ready"
    assert j_nb.job_overrides().get("__vlm_fail") == "0"
    assert vf._vlm_gate_state(j_nb) == (False, [])
    photo_msg = bot.sent_photos[-1]
    assert "VLM-заметка</b> (не блокирует рендер)" in photo_msg["caption"]
    assert "VLM FAIL" not in photo_msg["caption"]
    first_btn = photo_msg["reply_markup"].inline_keyboard[0][0]
    assert first_btn.callback_data.startswith(f"vid:render_full:{jid}")


@pytest.mark.asyncio
async def test_video_jobs_prompt_version_migration_and_ab_split(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Проверяет миграцию `video_jobs.prompt_version` и опциональный `SCRIPT_AB_SPLIT=1` по `job_id % 2` ($0.00)."""
    import sqlite3 as _sq3

    db_file = tmp_path / "legacy_pver.db"
    with _sq3.connect(str(db_file)) as c0:
        c0.execute(
            "CREATE TABLE video_jobs ("
            "id INTEGER PRIMARY KEY AUTOINCREMENT, user_id INTEGER NOT NULL, source_msg_id INTEGER, "
            "channel_id INTEGER, source_text TEXT NOT NULL DEFAULT '', media_json TEXT NOT NULL DEFAULT '[]', "
            "state TEXT NOT NULL DEFAULT 'choose_format', script_json TEXT NOT NULL DEFAULT '', "
            "work_dir TEXT NOT NULL DEFAULT '', tts_path TEXT NOT NULL DEFAULT '', align_path TEXT NOT NULL DEFAULT '', "
            "sheet_path TEXT NOT NULL DEFAULT '', mp4_path TEXT NOT NULL DEFAULT '', cost_usd REAL NOT NULL DEFAULT 0.0, "
            "unit_name TEXT NOT NULL DEFAULT '', error_text TEXT NOT NULL DEFAULT '', card_msg_id INTEGER, "
            "created_at TEXT NOT NULL, updated_at TEXT NOT NULL)"
        )
    st = store.Store(str(db_file))
    await st.init()
    with _sq3.connect(str(db_file)) as c1:
        cols = {r[1] for r in c1.execute("PRAGMA table_info(video_jobs)").fetchall()}
    assert "prompt_version" in cols

    monkeypatch.setenv("SCRIPT_PROMPT_VERSION", "v3_director")
    monkeypatch.setenv("SCRIPT_AB_SPLIT", "1")
    monkeypatch.setenv("SCRIPT_PROMPT_VERSION_A", "v3_director")
    monkeypatch.setenv("SCRIPT_PROMPT_VERSION_B", "v3_director")
    with pytest.raises(ValueError, match="identical prompts by SHA-256"):
        vf._resolve_job_prompt_version(1, n_scenes=4)

    monkeypatch.setenv("SCRIPT_PROMPT_VERSION_A", "v3_director")
    monkeypatch.setenv("SCRIPT_PROMPT_VERSION_B", "v4_director_intrigue")

    payloads_seen: list[dict] = []

    class _AbRunner:
        async def launch(self, **kw) -> None:
            payloads_seen.append(dict(kw["request_payload"]))
            pver = kw["request_payload"].get("prompt_version", "")
            Path(kw["result_path"]).write_text(
                json.dumps(
                    {
                        "ok": True,
                        "step": "script",
                        "script": {
                            "prompt_version": pver,
                            "hud_title": "SINGLE // TEST",
                            "voiceover_ru": "Короткий сценарий для проверки версии промпта.",
                            "beats": [{"index": 1, "title": "СЦЕНА 1", "visual": "Свеча на столе"}],
                        },
                    },
                    ensure_ascii=False,
                ),
                encoding="utf-8",
            )

        async def wait_result(self, _u: str, res_p: Path, max_wait_s: float = 10.0) -> dict:
            return json.loads(Path(res_p).read_text("utf-8"))

    ctx = vf.VideoFlowContext(
        st=st,
        admin_id=ADMIN_ID,
        list_channels_cb=AsyncMock(return_value=[]),
        run_essay_cb=AsyncMock(),
        runner=_AbRunner(),  # type: ignore[arg-type]
        jobs_dir=tmp_path / "jobs_ab",
        use_opus=False,
    )
    bot = FakeBot()
    j1 = await st.create_video_job(user_id=ADMIN_ID, source_text="Topic odd", state="choose_format", theme="cinema")
    j2 = await st.create_video_job(user_id=ADMIN_ID, source_text="Topic even", state="choose_format", theme="cinema")
    assert j1 == 1 and j2 == 2

    await ctx.start_script_step(bot, ADMIN_ID, j1)
    await ctx.start_script_step(bot, ADMIN_ID, j2)
    for _ in range(8):
        if not vf._BG_TASKS:
            break
        await asyncio.gather(*list(vf._BG_TASKS))

    row1 = await st.get_video_job(j1)
    row2 = await st.get_video_job(j2)
    assert row1 is not None and row1.prompt_version == "v4_director_intrigue"
    assert row2 is not None and row2.prompt_version == "v3_director"
    assert (row1.script_dict() or {}).get("prompt_version") == "v4_director_intrigue"
    assert (row2.script_dict() or {}).get("prompt_version") == "v3_director"
    assert [p["prompt_version"] for p in payloads_seen] == ["v4_director_intrigue", "v3_director"]


@pytest.mark.asyncio
async def test_sticky_user_prefs_gi14n_default_and_story6_format_switch(tmp_path: Path, monkeypatch):
    """Проверяет липкие настройки `user_id` (`preferred_voice`, `preferred_scenes`), дефолт `@Gi14n`,
    переключатель `[⚡ ~22с (4 сц.) | 📖 ~40с (6 сц.)]` на Шаге 1 ($0 медиа) и правку `Сцена 6:`.
    """
    monkeypatch.setenv("ELEVENLABS_VOICE_ID", "voice_male_111")
    monkeypatch.setenv("ELEVENLABS_VOICE_ID_SISTER", "voice_sister_222")
    monkeypatch.delenv("SCRIPT_PROMPT_VERSION", raising=False)
    monkeypatch.delenv("SCRIPT_AB_SPLIT", raising=False)

    st = store.Store(str(tmp_path / "sticky_prefs.db"), str(tmp_path / "pub.jsonl"))
    await st.init()
    await st.seed_default_video_testers(["gi14n", "pavelmosk"])

    GI_UID = 1754380674
    PAVEL_UID = 1888000111
    await st.bind_video_tester_uid("gi14n", GI_UID)
    await st.bind_video_tester_uid("pavelmosk", PAVEL_UID)

    script_payloads: list[dict] = []

    def _on_launch(kw: dict):
        step = kw["step"]
        req = kw["request_payload"]
        if step == "script":
            script_payloads.append(dict(req))
            n_sc = int(req.get("n_scenes") or 4)
            vk = str(req.get("voice_key") or "author_male")
            pver = str(req.get("prompt_version") or ("v3_story6_arc" if n_sc == 6 else "v3_director"))
            return {
                "ok": True,
                "step": "script",
                "script": {
                    "lang": "ru",
                    "theme": req.get("theme", "true_crime"),
                    "target_scenes": n_sc,
                    "voice_key": vk,
                    "narrator_gender": "female" if vk == "sister_female" else "male",
                    "prompt_version": pver,
                    "hud_title": f"ТЕСТ // {n_sc} СЦЕН",
                    "voiceover_ru": "Тестовый закадровый рассказ для проверки шести сцен и липких настроек.",
                    "beats": [
                        {"index": idx, "title": f"СЦЕНА {idx}", "visual": f"Исходный кадр {idx}"}
                        for idx in range(1, n_sc + 1)
                    ],
                },
            }
        return {"ok": True, "step": step}

    bot = FakeBot()
    runner = FakeRunner(_on_launch)
    ctx = vf.VideoFlowContext(
        st=st,
        admin_id=ADMIN_ID,
        list_channels_cb=AsyncMock(return_value=[]),
        run_essay_cb=AsyncMock(),
        runner=runner,
        jobs_dir=tmp_path / "jobs_sticky",
        use_opus=False,
    )
    ctx.sync_testers_from_rows(await st.list_video_testers())
    router = vf.create_video_router(ctx)
    cb_handler = router.callback_query.handlers[0].callback

    def _cq(data: str, uid: int, uname: str):
        class _M:
            chat = SimpleNamespace(id=uid, type="private")
            photo = None
            audio = None
            video = None
            async def edit_text(self, *a, **kw): pass
            async def edit_reply_markup(self, *a, **kw): pass
        return SimpleNamespace(
            from_user=SimpleNamespace(id=uid, username=uname),
            data=data,
            message=_M(),
            bot=bot,
            answer=AsyncMock(),
        )

    # 1. Стартовый ролик `@Gi14n`: без ручных кликов дефолтом идёт `sister_female` и `4` сцены (`v3_director`)
    m_gi_1 = make_message(bot, text="/v Дело о пропавшем письме 1888 года", uid=GI_UID, mid=701)
    m_gi_1.from_user.username = "Gi14n"
    await ctx.handle_grouped_input([m_gi_1])
    await _drain_bg()

    assert script_payloads[-1]["voice_key"] == "sister_female"
    assert script_payloads[-1]["n_scenes"] == 4
    assert script_payloads[-1]["prompt_version"] == "v3_director"

    # На карточке Шага 1 есть переключатель `[✅ ⚡ 4 сц. | 📐 5 сц. | 📖 6 сц.]` (4–6 сцен)
    j1 = await st.get_video_job(1)
    assert j1 is not None and j1.state == "script_edit"
    kb1 = vf._kb_script_edit(1, script=j1.script_dict())
    btn_map1 = {b.callback_data: b.text for row in kb1.inline_keyboard for b in row}
    assert btn_map1["vid:scenes:1:4"].startswith("✅ ") and "⚡ 4 сц." in btn_map1["vid:scenes:1:4"]
    assert "📐 5 сц." in btn_map1["vid:scenes:1:5"]
    assert "📖 6 сц." in btn_map1["vid:scenes:1:6"]

    # 2. Переключение на `📖 ~33с (6 сц.)` на Шаге 1 перегенерирует сценарий в 6 сценах на `v3_story6_arc` ($0 медиа)
    await cb_handler(_cq("vid:scenes:1:6", GI_UID, "Gi14n"))
    await _drain_bg()
    assert script_payloads[-1]["n_scenes"] == 6
    assert script_payloads[-1]["prompt_version"] == "v5_prose_first"
    assert script_payloads[-1]["voice_key"] == "sister_female"

    j1_6 = await st.get_video_job(1)
    assert j1_6 is not None and len((j1_6.script_dict() or {}).get("beats") or []) == 6
    kb1_6 = vf._kb_script_edit(1, script=j1_6.script_dict())
    btn_map1_6 = {b.callback_data: b.text for row in kb1_6.inline_keyboard for b in row}
    assert btn_map1_6["vid:scenes:1:6"].startswith("✅ ")
    assert "6 кадров" in " ".join(btn_map1_6.values()) or "6 нуар-кадров" in " ".join(btn_map1_6.values())

    # Правка `Кадр 6: ...` на Шаге 1 обновляет визуал 6-й сцены за $0.00!
    m_ed6 = make_message(bot, text="Кадр 6: Газовый фонарь гаснет над пустой набережной", uid=GI_UID, mid=702)
    m_ed6.from_user.username = "Gi14n"
    await ctx.handle_grouped_input([m_ed6])
    j1_ed6 = await st.get_video_job(1)
    assert j1_ed6 is not None
    assert j1_ed6.script_dict()["beats"][5]["visual"] == "Газовый фонарь гаснет над пустой набережной"

    # 3. Следующий ролик `@Gi14n` автоматически наследует `sister_female` + `preferred_scenes == 6`!
    await st.update_video_job(1, state="done")
    m_gi_2 = make_message(bot, text="/v Вторая статья канала Дзен", uid=GI_UID, mid=703)
    m_gi_2.from_user.username = "Gi14n"
    await ctx.handle_grouped_input([m_gi_2])
    await _drain_bg()
    assert script_payloads[-1]["voice_key"] == "sister_female"
    assert script_payloads[-1]["n_scenes"] == 6
    assert script_payloads[-1]["prompt_version"] == "v5_prose_first"

    # Если `@Gi14n` вручную переключает голос на `author_male`, её выбор запоминается в следующих роликах
    await cb_handler(_cq("vid:voice:2:author_male", GI_UID, "Gi14n"))
    await st.update_video_job(2, state="done")
    m_gi_3 = make_message(bot, text="/v Третья статья после ручной смены голоса", uid=GI_UID, mid=704)
    m_gi_3.from_user.username = "Gi14n"
    await ctx.handle_grouped_input([m_gi_3])
    await _drain_bg()
    assert script_payloads[-1]["voice_key"] == "author_male"
    assert script_payloads[-1]["n_scenes"] == 6

    # 4. У другого тестера (`@pavelmosk`) стартовый дефолт остаётся `author_male` и `4` сцены,
    #    а при обычном входе (без `/v`) выбор длины `📖 ~40с (6 сцен)` идёт СРАЗУ после языка ДО генерации промпта!
    m_pv_1 = make_message(bot, text="Инженерный разбор сбоя DNS", uid=PAVEL_UID, mid=801, forward=True)
    m_pv_1.from_user.username = "pavelmosk"
    await ctx.handle_grouped_input([m_pv_1])
    pv_jid = 4
    launches_pre_pv = len(script_payloads)
    await cb_handler(_cq(f"vid:go:{pv_jid}", PAVEL_UID, "pavelmosk"))
    await cb_handler(_cq(f"vid:lang:{pv_jid}:ru", PAVEL_UID, "pavelmosk"))
    assert (await st.get_video_job(pv_jid)).state == "choose_length"
    assert len(script_payloads) == launches_pre_pv  # 0 вызовов LLM до выбора длины!

    await cb_handler(_cq(f"vid:len:{pv_jid}:6", PAVEL_UID, "pavelmosk"))
    await _drain_bg()
    assert len(script_payloads) == launches_pre_pv + 1
    assert script_payloads[-1]["voice_key"] == "author_male"
    assert script_payloads[-1]["n_scenes"] == 6
    assert script_payloads[-1]["prompt_version"] == "v5_prose_first"
    # И на следующей карточке выбора длины у `@pavelmosk` его выбор `6` помечен `⭐` (`📖 ~33с (6 сцен)`)
    kb_len_saved = vf._kb_choose_length(99, preferred_scenes=(await st.get_video_user_prefs(PAVEL_UID))["preferred_scenes"])
    len_btn_txts = [b.text for row in kb_len_saved.inline_keyboard for b in row]
    assert any(t.startswith("⭐ ") and "📖 ~33с (6 сцен)" in t for t in len_btn_txts)
    assert any("⚡ ~20с (4 сцены)" in t for t in len_btn_txts)
    assert "⚡ ~20с" in vf._format_choose_lang_card(99, "Тест") and "📖 ~33с" in vf._format_choose_lang_card(99, "Тест")
    assert "⚡ ~20с (4 сцены)" in vf._format_choose_length_card(99, lang="ru", source_text="Тест")
    assert "📖 ~33с (6 сцен)" in vf._format_choose_length_card(99, lang="ru", source_text="Тест")

    # Обратная совместимость старых `callback_data` и алиасов длины (`4`/`6`/`22s`/`40s`/`20s`/`33s`/`short`/`long`)
    for tok4 in ("4", "22s", "20s", "22с", "short"):
        assert vf._parse_format_scenes_token(tok4) == 4
    for tok6 in ("6", "40s", "33s", "40с", "long", "story6"):
        assert vf._parse_format_scenes_token(tok6) == 6
    assert vf._parse_format_scenes_token("invalid") is None
    # Вызов хендлера со старым токеном `vid:scenes:<id>:22s` также корректно резолвится в 4 сцены без ошибок
    await cb_handler(_cq(f"vid:scenes:{pv_jid}:22s", PAVEL_UID, "pavelmosk"))
    await _drain_bg()
    assert script_payloads[-1]["n_scenes"] == 4


@pytest.mark.asyncio
async def test_post_render_voice_swap_and_density_hint_card(tmp_path: Path, monkeypatch):
    """Проверяет:
    1) Мягкую подсказку `Плотность сюжета` на карточке Шага 1 при `target_scenes=6` и `recommended_scenes=4`.
    2) Кнопку смены голоса (`мужской <-> женский`) ПОСЛЕ финального рендера MP4 (`done`) и на `preview_ready`:
       переозвучивает через `revoice` с новым `voice_key` и автоматически пересобирает MP4 в том же режиме анимации
       (`anim:1,2,4,6`) за `$0.00` на кадры/I2V, сохраняя липкий `preferred_voice` за пользователем.
    """
    monkeypatch.setenv("ELEVENLABS_VOICE_ID", "voice_male_111")
    monkeypatch.setenv("ELEVENLABS_VOICE_ID_SISTER", "voice_sister_222")

    # 1. Подсказка плотности на карточке Шага 1
    card_6_on_4 = vf._format_script_card(
        10,
        {
            "lang": "ru",
            "theme": "cinema",
            "target_scenes": 6,
            "recommended_scenes": 4,
            "hud_title": "РИО // ВЕРТОЛЁТ",
            "voiceover_ru": "Короткая байка про полёт на вертолёте.",
            "beats": [{"index": i, "title": f"С{i}", "visual": f"Кадр {i}"} for i in range(1, 7)],
        },
    )
    assert "Плотность сюжета:" in card_6_on_4 and "⚡ ~20с (4 сц.)" in card_6_on_4 and "📖 История ~33с" in card_6_on_4

    card_6_on_6 = vf._format_script_card(
        10,
        {
            "lang": "ru",
            "theme": "cinema",
            "target_scenes": 6,
            "recommended_scenes": 6,
            "hud_title": "АРХИВ // ДЕЛО",
            "voiceover_ru": "Многоходовая история с двумя поворотами.",
            "beats": [{"index": i, "title": f"С{i}", "visual": f"Кадр {i}"} for i in range(1, 7)],
        },
    )
    assert "Плотность сюжета:" not in card_6_on_6

    # 2. Смена голоса после финального рендера (`done` -> `revoice` -> авто-`render` с сохранением `anim:1,2,4,6`)
    st = store.Store(str(tmp_path / "swap_voice.db"), str(tmp_path / "pub.jsonl"))
    await st.init()
    bot = FakeBot()

    def _on_launch(kw: dict):
        step = kw["step"]
        wd = Path(kw["work_dir"])
        req = kw["request_payload"]
        if step == "revoice":
            (wd / "voice_clean_48k.wav").write_bytes(b"RIFFNEWVOICE")
            (wd / "preview_audio.mp3").write_bytes(b"ID3NEWVOICE")
            return {
                "ok": True,
                "step": "revoice",
                "mode": req.get("revoice_mode", "voice_swap"),
                "tts_path": str(wd / "voice_clean_48k.wav"),
                "preview_mp3": str(wd / "preview_audio.mp3"),
                "duration_s": 39.4,
                "tts_chars": 420,
                "cost_usd": 0.05,
                "job_overrides": req.get("job_overrides") or {},
            }
        if step == "render":
            out_p = Path(req["out_mp4"])
            out_p.parent.mkdir(parents=True, exist_ok=True)
            out_p.write_bytes(b"\x00\x00\x00\x18ftypmp42REVOICED")
            return {
                "ok": True,
                "step": "render",
                "no_veo": bool(req.get("no_veo", False)),
                "mp4_path": str(out_p),
                "veo_cost_usd": 0.0,
                "veo_billable_sec": 0,
                "render": {"duration_s": 39.4, "size_mb": 4.2, "fps": 30},
            }
        return {"ok": True, "step": step}

    runner = FakeRunner(_on_launch)
    ctx = vf.VideoFlowContext(
        st=st,
        admin_id=ADMIN_ID,
        list_channels_cb=AsyncMock(return_value=[]),
        run_essay_cb=AsyncMock(),
        runner=runner,
        jobs_dir=tmp_path / "jobs_swap",
        use_opus=False,
    )
    router = vf.create_video_router(ctx)
    cb_handler = router.callback_query.handlers[0].callback

    jid = await st.create_video_job(
        user_id=ADMIN_ID,
        source_text="Парадокс Ферми",
        state="done",
        lang="ru",
        theme="cartoon",
    )
    wd = ctx.make_work_dir(jid)
    prev_mp4 = wd / f"essayist_video_{jid}_cartoon_rhythm.mp4"
    prev_mp4.write_bytes(b"\x00\x00\x00\x18ftypmp42ORIG")
    shots6 = [
        {"index": i, "t0": (i - 1) * 6.5, "t1": i * 6.5, "veo_duration": "4s", "veo_seconds": 4, "keyframe_path": str(wd / f"kf_{i}.jpg")}
        for i in range(1, 7)
    ]
    for s in shots6:
        Path(s["keyframe_path"]).write_bytes(b"\xff\xd8\xffJPEG")
    (wd / "story_data.json").write_text(
        json.dumps(
            {
                "theme": "cartoon",
                "lang": "ru",
                "duration_s": 41.7,
                "cartoon_plan": {
                    "shots": shots6,
                    "rhythm_indices": [1, 2, 4, 6],
                    "last_render_mode": "anim:1,2,4,6",
                },
            },
            ensure_ascii=False,
        ),
        encoding="utf-8",
    )
    await st.update_video_job(
        jid,
        work_dir=str(wd),
        mp4_path=str(prev_mp4),
        script_json=json.dumps(
            {
                "lang": "ru",
                "theme": "cartoon",
                "target_scenes": 6,
                "voice_key": "sister_female",
                "narrator_gender": "female",
                "voiceover_ru": "Машины могли бы заполнить галактику, но небо молчит.",
                "beats": [{"index": i, "title": f"С{i}", "visual": f"Кадр {i}"} for i in range(1, 7)],
            },
            ensure_ascii=False,
        ),
        job_overrides_json=json.dumps({"voice_key": "sister_female", "target_scenes": 6, "__card_rev": "2"}),
    )

    # На готовом MP4 с женским голосом есть кнопка `🎙 Озвучить мужским (~$0.06 TTS, $0 кадры)`
    kb_done_f = vf._kb_done(jid, lang="ru", n_shots=6, rev=2, voice_key="sister_female")
    done_btns = {b.callback_data: b.text for row in kb_done_f.inline_keyboard for b in row}
    assert f"vid:swapvoice:{jid}:author_male:2" in done_btns
    assert "Озвучить мужским" in done_btns[f"vid:swapvoice:{jid}:author_male:2"]

    class _M:
        chat = SimpleNamespace(id=ADMIN_ID, type="private")
        photo = None
        audio = None
        video = None
        async def edit_text(self, *a, **kw): pass
        async def edit_reply_markup(self, *a, **kw): pass

    cq_swap = SimpleNamespace(
        from_user=SimpleNamespace(id=ADMIN_ID, username="admin"),
        data=f"vid:swapvoice:{jid}:author_male:2",
        message=_M(),
        bot=bot,
        answer=AsyncMock(),
    )
    await cb_handler(cq_swap)
    await _drain_bg()

    # Запустились ровно 2 шага: `revoice` (с `author_male`) -> `render` (с сохранением `animate_scenes=[1, 2, 4, 6]`, 0 вызовов Nano Banana!)
    assert [x["step"] for x in runner.launches] == ["revoice", "render"]
    assert runner.launches[0]["request_payload"]["voice_key"] == "author_male"
    assert runner.launches[1]["request_payload"]["no_veo"] is False
    assert runner.launches[1]["request_payload"]["animate_scenes"] == [1, 2, 4, 6]

    j_after = await st.get_video_job(jid)
    assert j_after is not None and j_after.state == "done"
    assert j_after.job_overrides().get("voice_key") == "author_male"
    assert (await st.get_video_user_prefs(ADMIN_ID))["preferred_voice"] == "author_male"
    assert len(bot.sent_videos) == 1
    # А на новом MP4 с мужским голосом кнопка предлагает обратное переключение — `🎙 Озвучить женским`!
    new_vid_kb = bot.sent_videos[-1]["reply_markup"]
    new_done_cbs = [b.callback_data for row in new_vid_kb.inline_keyboard for b in row]
    assert any(c.startswith(f"vid:swapvoice:{jid}:sister_female:") for c in new_done_cbs)

    # 3. `last_render_mode == "no_veo"` распознаётся как статика (`no_veo=True`),
    #    а при сбое `revoice` на `done` голос в БД НЕ перезаписывается и пользователю возвращается клавиатура `_kb_done`!
    sd_noveo = {"cartoon_plan": {"last_render_mode": "no_veo", "shots": [{"index": 1}]}}
    (wd / "story_data.json").write_text(json.dumps(sd_noveo), encoding="utf-8")
    j_cur_done = await st.get_video_job(jid)
    assert ctx._infer_previous_render_animation(j_cur_done) == (True, [])

    def _on_fail_revoice(kw):
        if kw["step"] == "revoice":
            return {"ok": False, "step": "revoice", "error": "ElevenLabs 503"}
        return {"ok": True}

    runner.handler_fn = _on_fail_revoice
    rev_now = vf._get_card_rev(j_cur_done)
    cq_fail = SimpleNamespace(
        from_user=SimpleNamespace(id=ADMIN_ID, username="admin"),
        data=f"vid:swapvoice:{jid}:sister_female:{rev_now}",
        message=_M(),
        bot=bot,
        answer=AsyncMock(),
    )
    await cb_handler(cq_fail)
    await _drain_bg()

    j_rb = await st.get_video_job(jid)
    assert j_rb is not None and j_rb.state == "done"
    assert j_rb.job_overrides().get("voice_key") == "author_male"
    assert j_rb.script_dict().get("voice_key") == "author_male"
    last_msg_kb = bot.sent_messages[-1].get("reply_markup")
    assert last_msg_kb is not None
    rb_cbs = [b.callback_data for row in last_msg_kb.inline_keyboard for b in row]
    assert any(c.startswith(f"vid:swapvoice:{jid}:sister_female:") for c in rb_cbs)


@pytest.mark.asyncio
async def test_flexible_4_to_6_scenes_switching_keeps_v5_and_extracts_text_link_x_authors(tmp_path: Path) -> None:
    """Проверяет П.4 и П.10 после ревью Claude Opus:
    1) Переключение `4 -> 6 -> 5 -> auto` на задаче `v5_prose_first` реально меняет `n_scenes` в запросе к воркеру
       (старый `beats` из 4 сцен не зажимает `n_scenes=4` при переходе на `6`!) и НЕ сбрасывает 4 сцены в legacy `v3`.
    2) Скрытая гиперссылка (`text_link` entity) на X автоматически добавляет автора в пул питчера,
       а ложные домены вроде `dropbox.com` игнорируются.
    """
    st = store.Store(str(tmp_path / "flex_scenes.db"))
    await st.init()
    bot = FakeBot()
    script_reqs: list[dict] = []

    def _on_launch(kw: dict):
        req = dict(kw["request_payload"])
        script_reqs.append(req)
        n_ret = int(req.get("n_scenes") or 5)
        return {
            "ok": True,
            "step": "script",
            "script": {
                "lang": "ru",
                "theme": "cartoon",
                "prompt_version": req.get("prompt_version") or "v5_prose_first",
                "target_scenes": n_ret,
                "voiceover_ru": " ".join(f"Строка номер {i}." for i in range(1, n_ret + 1)),
                "hud_title": "ТЕСТ 4-6",
                "beats": [{"index": i, "title": f"С{i}", "visual": f"Кадр {i}"} for i in range(1, n_ret + 1)],
            },
        }

    runner = FakeRunner(_on_launch)
    ctx = vf.VideoFlowContext(
        st=st,
        admin_id=ADMIN_ID,
        list_channels_cb=AsyncMock(return_value=[]),
        run_essay_cb=AsyncMock(),
        runner=runner,
        jobs_dir=tmp_path / "jobs_flex",
        use_opus=False,
    )
    router = vf.create_video_router(ctx)
    cb_handler = router.callback_query.handlers[0].callback

    # Скрытая text_link ссылка на X + ложный домен dropbox.com в одном сообщении `/v`
    m_ent = make_message(bot, text="/v Посмотри разбор и зеркало https://dropbox.com/foo/status/123", mid=501)
    m_ent.entities = [SimpleNamespace(type="text_link", url="https://x.com/EntityOnlyLab/status/9876543210")]
    await ctx.handle_grouped_input([m_ent])
    await _drain_bg()

    # Скрытая text_link ссылка на X в /v НЕ должна молча подмешивать внешний аккаунт в пул питчера (питчер работает строго по Каналу #6)
    handles = {s["handle_lower"] for s in await st.list_video_pitch_sources(enabled_only=True)}
    assert "entityonlylab" not in handles
    assert "foo" not in handles

    j1 = await st.get_video_job(1)
    assert j1 is not None and j1.state == "script_edit"
    # Переводим задачу на `v5_prose_first` + `prose_flexible_scenes=1` (как у питчера и новых задач cartoon)
    ov0 = j1.job_overrides()
    ov0["prompt_version"] = "v5_prose_first"
    ov0["prose_flexible_scenes"] = "1"
    await st.update_video_job(1, job_overrides_json=json.dumps(ov0, ensure_ascii=False))

    class _CardMsg:
        chat = SimpleNamespace(id=ADMIN_ID, type="private")
        message_id = j1.card_msg_id or 700
        photo = None
        audio = None
        video = None
        async def edit_text(self, *a, **kw): pass
        async def edit_reply_markup(self, *a, **kw): pass

    for choice, exp_n in (("6", 6), ("4", 4), ("5", 5), ("auto", None)):
        cq = SimpleNamespace(
            from_user=SimpleNamespace(id=ADMIN_ID, username="admin"),
            data=f"vid:scenes:1:{choice}",
            message=_CardMsg(),
            bot=bot,
            answer=AsyncMock(),
        )
        await cb_handler(cq)
        await _drain_bg()
        last_req = script_reqs[-1]
        assert last_req.get("n_scenes") == exp_n, f"choice={choice} expected n_scenes={exp_n}, got {last_req.get('n_scenes')}"
        assert last_req.get("prompt_version") == "v5_prose_first"

    # Проверяем, что выбор `vid:len:<id>:4` и `vid:len:<id>:5` на карточке `choose_length` тоже ведёт в `v5_prose_first`
    for idx_l, len_choice in enumerate((4, 5), start=2):
        jid_l = await st.create_video_job(
            user_id=ADMIN_ID,
            source_text=f"Тест выбора длины {len_choice} сцен",
            state="choose_length",
            theme="cartoon",
        )
        cq_l = SimpleNamespace(
            from_user=SimpleNamespace(id=ADMIN_ID, username="admin"),
            data=f"vid:len:{jid_l}:{len_choice}",
            message=_CardMsg(),
            bot=bot,
            answer=AsyncMock(),
        )
        await cb_handler(cq_l)
        await _drain_bg()
        assert script_reqs[-1]["n_scenes"] == len_choice
        assert script_reqs[-1]["prompt_version"] == "v5_prose_first"

    # `/vpitch del` (upsert enabled=False) для несуществующего автора честно возвращает False, а для добавленного вручную — True
    assert (await st.upsert_video_pitch_source("NeverExisted99", added_by="manual_cmd", enabled=False)) is False
    assert (await st.upsert_video_pitch_source("EntityOnlyLab", added_by="manual_cmd", enabled=True)) is True
    assert (await st.upsert_video_pitch_source("EntityOnlyLab", added_by="manual_cmd", enabled=False)) is True

    # Для EN или `three3d` выбор 4 сцен через `vid:len` откатывается на `v3_director`, а не на 6-сценный `v3_story6_arc`
    jid_en4 = await st.create_video_job(user_id=ADMIN_ID, source_text="English 4-scene test", state="choose_length", lang="en", theme="cartoon")
    await cb_handler(
        SimpleNamespace(
            from_user=SimpleNamespace(id=ADMIN_ID, username="admin"),
            data=f"vid:len:{jid_en4}:4",
            message=_CardMsg(),
            bot=bot,
            answer=AsyncMock(),
        )
    )
    await _drain_bg()
    assert script_reqs[-1]["n_scenes"] == 4
    assert script_reqs[-1]["prompt_version"] == "v3_director"







