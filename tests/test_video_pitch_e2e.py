"""Сквозные тесты P1-10 в `essayist-bot`: 12ч дайджест -> авто-OSINT (включая фильтр disputed) -> карточка Шага 1 -> смена №2 / отказ."""
from __future__ import annotations

import hashlib
import json
import sqlite3
from datetime import datetime, timedelta, timezone
from pathlib import Path
from types import SimpleNamespace

import pytest
from aiogram.filters import CommandObject

import bot as bot_mod
import store
import video_flow


class _FakeSentMsg:
    def __init__(self, message_id: int, chat_id: int, text: str, reply_markup=None):
        self.message_id = message_id
        self.chat = SimpleNamespace(id=chat_id)
        self.text = text
        self.reply_markup = reply_markup

    async def delete(self):
        return True


class _FakeBot:
    def __init__(self):
        self._seq = 500
        self.sent: list[dict] = []
        self.edited: list[dict] = []

    async def send_message(self, chat_id: int, text: str, **kwargs):
        self._seq += 1
        rec = {"message_id": self._seq, "chat_id": chat_id, "text": text, **kwargs}
        self.sent.append(rec)
        return _FakeSentMsg(self._seq, chat_id, text, kwargs.get("reply_markup"))

    async def edit_message_text(self, text: str, *, chat_id: int, message_id: int, **kwargs):
        rec = {"message_id": message_id, "chat_id": chat_id, "text": text, **kwargs}
        self.edited.append(rec)
        return _FakeSentMsg(message_id, chat_id, text, kwargs.get("reply_markup"))


def _seed_twidgest_db(path: Path) -> None:
    conn = sqlite3.connect(path)
    conn.executescript(
        """
        CREATE TABLE digest_queue (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            channel_id INTEGER NOT NULL,
            tweet_id TEXT NOT NULL,
            twitter_username TEXT NOT NULL,
            text TEXT NOT NULL,
            url TEXT NOT NULL,
            likes INTEGER DEFAULT 0,
            retweets INTEGER DEFAULT 0,
            media_url TEXT,
            queued_at TEXT NOT NULL,
            tweet_created_at TEXT,
            interest_score INTEGER,
            substance TEXT,
            cluster_id INTEGER,
            media_json TEXT,
            urls_json TEXT,
            quoted_json TEXT,
            source_kind TEXT,
            video_evidence_score INTEGER,
            posted_at_single TEXT,
            digested_at TEXT
        );
        """
    )
    now_sql = (datetime.now(timezone.utc) - timedelta(hours=1)).strftime("%Y-%m-%d %H:%M:%S")
    # Сюжет 1: вирусный слух (@dummerspast39) с приложенным роликом, по которому OSINT вернёт disputed -> автопереход на Сюжет 2!
    rumor_mp4 = json.dumps([{"type": "video", "best_mp4_url": "https://video.twimg.com/rumor.mp4", "duration_ms": 8000}])
    conn.execute(
        "INSERT INTO digest_queue (channel_id, tweet_id, twitter_username, text, url, likes, retweets, queued_at, tweet_created_at, interest_score, substance, media_json) "
        "VALUES (6, '2001', 'dummerspast39', 'Breaking leak: OpenAI allegedly deleted GPT-6 weights costing $500M after researcher revolt in SF', 'https://x.com/dummerspast39/status/2001', 19900, 2950, ?, ?, 10, 'ok', ?)",
        (now_sql, now_sql, rumor_mp4),
    )
    # Сюжет 2: эксперимент с роботом + MP4 (confirmed по OSINT)
    mp4_json = json.dumps([{"type": "video", "best_mp4_url": "https://video.twimg.com/g1.mp4", "duration_ms": 9000}])
    conn.execute(
        "INSERT INTO digest_queue (channel_id, tweet_id, twitter_username, text, url, likes, retweets, queued_at, tweet_created_at, interest_score, substance, media_json) "
        "VALUES (6, '2002', 'UnitreeRobotics', 'Unitree robot cooked scrambled eggs in a real home kitchen experiment without dropping a pan', 'https://x.com/UnitreeRobotics/status/2002', 5200, 610, ?, ?, 9, 'ok', ?)",
        (now_sql, now_sql, mp4_json),
    )
    # Сюжет 3: эксперимент профессора со студентами
    conn.execute(
        "INSERT INTO digest_queue (channel_id, tweet_id, twitter_username, text, url, likes, retweets, queued_at, tweet_created_at, interest_score, substance) "
        "VALUES (6, '2003', 'emollick', 'Wharton professor let 120 MBA students use AI agents for a 48-hour startup challenge and measured revenue', 'https://x.com/emollick/status/2003', 4100, 420, ?, ?, 9, 'ok')",
        (now_sql, now_sql),
    )
    conn.commit()
    conn.close()


@pytest.mark.asyncio
async def test_vpitch_auto_osint_disputed_guard_switch_and_reject_memory(tmp_path: Path, monkeypatch) -> None:
    tw_db = tmp_path / "twidgest.db"
    es_db = tmp_path / "essayist.db"
    jobs_dir = tmp_path / "video_jobs"
    _seed_twidgest_db(tw_db)

    test_store = store.Store(str(es_db))
    await test_store.init()

    monkeypatch.setattr(bot_mod, "st", test_store)
    monkeypatch.setattr(bot_mod, "ADMIN", 265715923)
    monkeypatch.setattr(bot_mod, "TWIDGEST_DB", str(tw_db))
    monkeypatch.setattr(bot_mod, "ESSBOT_DB", str(es_db))
    monkeypatch.setattr(video_flow, "VIDEO_JOBS_DIR", jobs_dir)

    started_scripts: list[int] = []

    class _StubVideoCtx:
        def make_work_dir(self, jid: int) -> Path:
            p = jobs_dir / f"job_{jid:05d}"
            p.mkdir(parents=True, exist_ok=True)
            return p

        async def start_script_step(self, bot, chat_id: int, jid: int) -> bool:
            started_scripts.append(jid)
            await test_store.update_video_job(jid, state="script_edit", card_msg_id=7770 + jid)
            return True

        runner = SimpleNamespace(stop=lambda _u: None)

    stub_vctx = _StubVideoCtx()
    monkeypatch.setattr(bot_mod, "_video_ctx", stub_vctx)
    monkeypatch.setattr(bot_mod, "_ensure_video_router", lambda: stub_vctx)

    osint_queries: list[str] = []

    async def fake_enrich(query: str):
        osint_queries.append(query)
        if "dummerspast39" in query or "deleted GPT-6" in query:
            return (
                "CLAIM_STATUS: disputed\n- Слух опровергнут инженерами лаборатории, пост оказался первоапрельской пародией.",
                0.003,
                320,
                110,
            )
        return (
            "CLAIM_STATUS: confirmed\n- Робот Unitree G1 действительно приготовил яичницу на демо в Ханчжоу за 4 минуты.",
            0.003,
            300,
            95,
        )

    async def fake_unfurl(_raw: str) -> str:
        return ""

    fake_bot = _FakeBot()
    res = await bot_mod.run_video_pitch_once(
        fake_bot,
        chat_id=265715923,
        channel_id=6,
        run_free_radar=False,
        use_llm=False,
        unfurl_fn=fake_unfurl,
        enrich_fn=fake_enrich,
    )

    assert res["ok"] is True
    # Сюжет №1 (@dummerspast39) получил disputed от OSINT -> автоматически поднят сюжет №2 (@UnitreeRobotics)!
    assert res["auto_skipped_disputed_first"] is True
    assert res["selected_idx"] == 1
    assert res["osint_status"] == "confirmed"
    jid_1 = res["job_id"]
    assert started_scripts == [jid_1]
    assert len(osint_queries) == 2

    created_job = await test_store.get_video_job(jid_1)
    assert created_job is not None
    assert created_job.theme == "cartoon"
    assert "https://x.com/UnitreeRobotics/status/2002" in created_job.source_text
    # Проверяем, что osint_brief.json предзаписан с точным source_hash (чтобы video_flow не тратил повторный поиск!)
    osint_cache = json.loads((Path(created_job.work_dir) / "osint_brief.json").read_text("utf-8"))
    expected_hash = hashlib.sha256(created_job.source_text.encode("utf-8")).hexdigest()[:16]
    assert osint_cache["source_hash"] == expected_hash
    assert "CLAIM_STATUS: confirmed" in osint_cache["brief"]

    # HIL переключается кнопкой на Сюжет №3 (vpitch:pick:<batch_id>:2)
    batch_id = res["batch_id"]
    batch_doc = await test_store.get_video_pitch_batch(batch_id)
    assert batch_doc is not None

    answers: list[str] = []

    class _FakeCQ:
        def __init__(self, data: str):
            self.data = data
            self.from_user = SimpleNamespace(id=265715923)
            self.bot = fake_bot
            self.message = SimpleNamespace(
                chat=SimpleNamespace(id=265715923),
                message_id=batch_doc["digest_msg_id"],
                edit_text=self._edit_text,
            )

        async def _edit_text(self, text: str, **kwargs):
            fake_bot.edited.append({"text": text, **kwargs})

        async def answer(self, txt: str = "", **_kw):
            answers.append(txt)

    monkeypatch.setattr(bot_mod, "_enrich_short_video_source", fake_enrich)
    monkeypatch.setattr(bot_mod, "_unfurl_video_text_only", fake_unfurl)

    await bot_mod.cb_vpitch(_FakeCQ(f"vpitch:pick:{batch_id}:2"))
    prev_job_after_switch = await test_store.get_video_job(jid_1)
    assert prev_job_after_switch.state == "cancelled"
    batch_after_pick = await test_store.get_video_pitch_batch(batch_id)
    assert batch_after_pick["selected_idx"] == 2
    jid_2 = batch_after_pick["active_job_id"]
    assert jid_2 != jid_1 and jid_2 in started_scripts

    # HIL отклоняет Сюжет №3 с причиной «Сухой релиз» (vpitch:rej:<batch_id>:dry_rel) -> причина сохраняется!
    await bot_mod.cb_vpitch(_FakeCQ(f"vpitch:rej:{batch_id}:dry_rel"))
    rej_job = await test_store.get_video_job(jid_2)
    assert rej_job.state == "cancelled"

    stats = await test_store.get_video_pitch_stats()
    assert stats["decisions"]["rejected"] == 1
    assert stats["decisions"]["switched"] >= 1
    assert stats["decisions"]["pitched"] >= 1

    # Проверяем, что причина отказа записана в БД и что 7 авторов питчера посеяны отдельно от ленты канала #6
    seeded_sources = await test_store.list_video_pitch_sources(enabled_only=True)
    seeded_handles = {s["handle_lower"] for s in seeded_sources}
    for expected_h in ("shayesbullshi", "kkayabali", "decisionos", "jamieaa_again", "dexerto", "andrewcurran_", "tylerhe01"):
        assert expected_h in seeded_handles

    # Автодобавление нового X-автора по ссылке владельца (без мусорных /i/status/, без ложных доменов dropbox.com и без изменения twidgest.db)
    added = await test_store.register_pitch_sources_from_text(
        "Посмотри https://x.com/FreshHardLab/status/1999888777666 и https://x.com/i/status/123 и https://dropbox.com/user/status/555",
        added_by="owner_link",
    )
    assert added == ["FreshHardLab"]
    updated_handles = {s["handle_lower"] for s in await test_store.list_video_pitch_sources(enabled_only=True)}
    assert "freshhardlab" in updated_handles and "user" not in updated_handles

    # Отмена карточки Шага 1 + клик по кнопке причины `vpitch:jreason:<job_id>:no_hero` дополняет существующее решение без дубля!
    jid_card = await test_store.create_video_job(user_id=265715923, source_text="Тест отмены питча", state="script_edit", theme="cartoon")
    await test_store.update_video_job(
        jid_card,
        job_overrides_json=json.dumps(
            {
                "__pitch_batch_id": str(batch_id),
                "__pitch_event_key": "tweet:2999",
                "__pitch_tweet_id": "2999",
                "__pitch_author": "OpenAI",
                "__pitch_url": "https://x.com/OpenAI/status/2999",
                "__pitch_headline": "Анонс SDK без героя",
            },
            ensure_ascii=False,
        ),
    )
    await test_store.record_video_pitch_decision(
        batch_id=batch_id,
        event_key="tweet:2999",
        decision="rejected",
        tweet_id="2999",
        author="OpenAI",
        url="https://x.com/OpenAI/status/2999",
        job_id=jid_card,
        headline="Анонс SDK без героя",
    )
    await bot_mod.cb_vpitch(_FakeCQ(f"vpitch:jreason:{jid_card}:no_hero"))

    # Следующий прогон исключает ВСЕ показанные в батче карточки (2001, 2002, 2003), а не только черновик!
    vpd = bot_mod._load_video_pitch_module()
    pool_next = vpd.collect_video_pitch_pool(tw_db, essayist_db=es_db, channel_id=6, now_utc="2026-12-25T11:30:00Z")
    assert pool_next == []
    prof = vpd.learn_selector_profile(es_db)
    assert any("сухой корпоративный/техно-релиз без истории" in ex for ex in prof["recent_rejected_examples"])
    assert any("нет героя или поступка, скучно" in ex and "Анонс SDK без героя" in ex for ex in prof["recent_rejected_examples"])

    # Если все карточки в батче получили `CLAIM_STATUS: disputed` от авто-OSINT — ни одной новой `video_job` не создаётся!
    tw_disp = tmp_path / "tw_all_disp.db"
    es_disp = tmp_path / "es_all_disp.db"
    _seed_twidgest_db(tw_disp)
    disp_store = store.Store(str(es_disp))
    await disp_store.init()
    monkeypatch.setattr(bot_mod, "st", disp_store)
    monkeypatch.setattr(bot_mod, "TWIDGEST_DB", str(tw_disp))
    monkeypatch.setattr(bot_mod, "ESSBOT_DB", str(es_disp))

    async def all_disputed_enrich(_q: str):
        return ("CLAIM_STATUS: disputed\n- Все слухи в этом батче опровергнуты.", 0.002, 200, 80)

    res_disp = await bot_mod.run_video_pitch_once(
        _FakeBot(),
        chat_id=265715923,
        channel_id=6,
        run_free_radar=False,
        use_llm=False,
        unfurl_fn=fake_unfurl,
        enrich_fn=all_disputed_enrich,
    )
    assert res_disp["ok"] is False and res_disp["reason"] == "all_disputed"
    assert await disp_store.get_video_job(1) is None


def test_video_pitch_fixed_msk_slots_0900_and_1830() -> None:
    from datetime import datetime, timezone

    # 08:50 МСК (05:50 UTC) -> ещё рано до слота 09:00 МСК
    assert bot_mod._due_video_pitch_slot_msk(datetime(2026, 12, 26, 5, 50, tzinfo=timezone.utc), "09:00,18:30") is None
    # 09:05 МСК (06:05 UTC) -> слот 09:00 МСК созрел!
    slot1 = bot_mod._due_video_pitch_slot_msk(datetime(2026, 12, 26, 6, 5, tzinfo=timezone.utc), "09:00,18:30")
    assert slot1 == "2026-12-26 09:00"
    # Повторный тик в 09:15 МСК при сохранённом last_slot_key не дублирует
    assert bot_mod._due_video_pitch_slot_msk(
        datetime(2026, 12, 26, 6, 15, tzinfo=timezone.utc), "09:00,18:30", last_slot_key=slot1
    ) is None
    # 18:32 МСК (15:32 UTC) -> созрел вечерний слот 18:30 МСК
    slot2 = bot_mod._due_video_pitch_slot_msk(
        datetime(2026, 12, 26, 15, 32, tzinfo=timezone.utc),
        "09:00,18:30",
        last_slot_key=slot1,
        last_at_raw="2026-12-26T06:05:00+00:00",
    )
    assert slot2 == "2026-12-26 18:30"
    # Ночью в 02:30 МСК (23:30 UTC) — тишина
    assert bot_mod._due_video_pitch_slot_msk(datetime(2026, 12, 25, 23, 30, tzinfo=timezone.utc), "09:00,18:30") is None
    # Если ручной питч был 30 мин назад (08:35 МСК), слот 09:00 МСК не дублируется
    assert bot_mod._due_video_pitch_slot_msk(
        datetime(2026, 12, 26, 6, 5, tzinfo=timezone.utc),
        "09:00,18:30",
        last_at_raw="2026-12-26T05:35:00+00:00",
    ) is None


@pytest.mark.asyncio
async def test_vpitch_zero_hil_90min_veto_auto_rhythm_render_and_youtube_upload(tmp_path: Path, monkeypatch) -> None:
    """Zero-HIL контур питчера:
    1) Кнопка «🛑 Отмена» есть и на дайджесте питчера, и на карточке Шага 1.
    2) Если за 90 минут НЕ нажали «Отмена» -> автозапуск превью -> рендер части кадров («✨ Живой ритм»: [1, 2, 4, 6]) -> автозагрузка в YouTube Shorts (public).
    3) Если нажали «🛑 Отмена» в течение 90 минут -> автосборка и загрузка в YouTube полностью блокируются ($0).
    """
    tw_db = tmp_path / "twidgest_auto.db"
    es_db = tmp_path / "essayist_auto.db"
    jobs_dir = tmp_path / "video_jobs_auto"
    _seed_twidgest_db(tw_db)

    test_store = store.Store(str(es_db))
    await test_store.init()

    monkeypatch.setattr(bot_mod, "st", test_store)
    monkeypatch.setattr(bot_mod, "ADMIN", 265715923)
    monkeypatch.setattr(bot_mod, "TWIDGEST_DB", str(tw_db))
    monkeypatch.setattr(bot_mod, "ESSBOT_DB", str(es_db))
    monkeypatch.setattr(video_flow, "VIDEO_JOBS_DIR", jobs_dir)

    vctx = video_flow.VideoFlowContext(
        st=test_store,
        admin_id=265715923,
        list_channels_cb=lambda *_a, **_kw: [],
        run_essay_cb=lambda *_a, **_kw: None,
    )
    monkeypatch.setattr(bot_mod, "_video_ctx", vctx)
    monkeypatch.setattr(bot_mod, "_ensure_video_router", lambda: vctx)

    preview_calls: list[int] = []
    render_calls: list[dict] = []
    yt_uploads: list[dict] = []

    async def fake_start_script_step(bot, chat_id: int, jid: int, **_kw) -> bool:
        job = await test_store.get_video_job(jid)
        ov = job.job_overrides()
        dl_iso = (datetime(2026, 12, 31, 12, 0, tzinfo=timezone.utc) + timedelta(minutes=90)).strftime("%Y-%m-%dT%H:%M:%SZ")
        ov["__pitch_auto_status"] = "armed"
        ov["__pitch_auto_deadline_utc"] = dl_iso
        script = {
            "theme": "cartoon",
            "lang": "ru",
            "target_scenes": 6,
            "hud_title": "РОБОТ ПРИГОТОВИЛ ЯИЧНИЦУ",
            "voiceover_ru": "Робот на домашней кухне приготовил яичницу за четыре минуты и не уронил сковороду.",
            "beats": [
                {"index": i, "title": f"Сцена {i}", "visual": f"Кадр {i}"}
                for i in range(1, 7)
            ],
            "__pitch_auto": {
                "mode": "rhythm_yt",
                "status": "armed",
                "deadline_utc": dl_iso,
                "veto_min": 90,
            },
        }
        card_txt = video_flow._format_script_card(jid, script, job_overrides=ov)
        card_kb = video_flow._kb_script_edit(jid, script=script, job_overrides=ov)
        sent = await bot.send_message(chat_id, card_txt, parse_mode="HTML", reply_markup=card_kb)
        await test_store.update_video_job(
            jid,
            state="script_edit",
            script_json=json.dumps(script, ensure_ascii=False),
            job_overrides_json=json.dumps(ov, ensure_ascii=False),
            card_msg_id=sent.message_id,
        )
        return True

    async def fake_start_preview_step(bot, chat_id: int, jid: int) -> bool:
        preview_calls.append(jid)
        job = await test_store.get_video_job(jid)
        wd = Path(job.work_dir)
        wd.mkdir(parents=True, exist_ok=True)
        # 6 сцен в cartoon_plan -> ритм должен оживить ТОЛЬКО часть кадров [1, 2, 4, 6] (4 из 6), а не все 6!
        story_data = {
            "cartoon_plan": {
                "shots": [{"index": i, "media_mode": "ai"} for i in range(1, 7)]
            }
        }
        (wd / "story_data.json").write_text(json.dumps(story_data, ensure_ascii=False), encoding="utf-8")
        await test_store.update_video_job(jid, state="preview_ready")
        await vctx._continue_pitch_auto_after_preview(bot, chat_id, jid)
        return True

    async def fake_start_render_step(bot, chat_id: int, jid: int, *, no_veo: bool = True, animate_scenes=None, **_kw) -> bool:
        render_calls.append({"job_id": jid, "no_veo": no_veo, "animate_scenes": list(animate_scenes or [])})
        job = await test_store.get_video_job(jid)
        wd = Path(job.work_dir)
        mp4_p = wd / "final.mp4"
        mp4_p.write_bytes(b"\x00\x00\x00\x18ftypmp42" + b"\x00" * 1024)
        await test_store.update_video_job(jid, state="done", mp4_path=str(mp4_p))
        await vctx._continue_pitch_auto_after_render(bot, chat_id, jid)
        return True

    def fake_upload_to_yt(mp4_path: Path, **kwargs):
        yt_uploads.append({"mp4_path": str(mp4_path), **kwargs})
        return {
            "video_id": "YtZeroHil01",
            "url": "https://www.youtube.com/shorts/YtZeroHil01",
            "studio_url": "https://studio.youtube.com/video/YtZeroHil01/edit",
            "privacy_status": kwargs.get("privacy_status", "public"),
            "title": kwargs.get("title", ""),
        }

    monkeypatch.setattr(vctx, "start_script_step", fake_start_script_step)
    monkeypatch.setattr(vctx, "start_preview_step", fake_start_preview_step)
    monkeypatch.setattr(vctx, "start_render_step", fake_start_render_step)
    monkeypatch.setattr(vctx, "_allow_paid_i2v_for_user", lambda _uid: True)
    monkeypatch.setattr(video_flow.youtube_upload, "upload_video_to_youtube", fake_upload_to_yt)

    async def fake_enrich(_q: str):
        return ("CLAIM_STATUS: confirmed\n- Подтверждено.", 0.002, 200, 80)

    async def fake_unfurl(_raw: str) -> str:
        return ""

    fake_bot = _FakeBot()
    res = await bot_mod.run_video_pitch_once(
        fake_bot,
        chat_id=265715923,
        channel_id=6,
        run_free_radar=False,
        use_llm=False,
        unfurl_fn=fake_unfurl,
        enrich_fn=fake_enrich,
    )
    assert res["ok"] is True
    jid_1 = res["job_id"]
    batch_1 = res["batch_id"]

    # Проверяем наличие кнопки «🛑 Отмена» И на дайджесте питчера, И на карточке сценария Шага 1
    all_btn_texts = [
        btn.text
        for msg in [*fake_bot.sent, *fake_bot.edited]
        if msg.get("reply_markup") is not None
        for row in msg["reply_markup"].inline_keyboard
        for btn in row
    ]
    assert any("🛑 Отмена" in t for t in all_btn_texts)
    assert any("Zero-HIL автосборка" in msg["text"] for msg in fake_bot.sent)

    # Через 60 минут (< 90 мин) — ничего ещё НЕ запускается
    early = await vctx.trigger_due_pitch_auto_jobs(
        fake_bot, now_utc=datetime(2026, 12, 31, 13, 0, tzinfo=timezone.utc)
    )
    assert early == []
    assert preview_calls == [] and render_calls == [] and yt_uploads == []

    # Через 91 минуту (>= 90 мин, без клика «Отмена») — полный проход: превью -> частичный I2V [1, 2, 4, 6] -> YouTube public!
    fired = await vctx.trigger_due_pitch_auto_jobs(
        fake_bot, now_utc=datetime(2026, 12, 31, 13, 31, tzinfo=timezone.utc)
    )
    assert len(fired) == 1 and fired[0]["job_id"] == jid_1 and fired[0]["ok"] is True
    assert preview_calls == [jid_1]
    assert len(render_calls) == 1
    assert render_calls[0]["no_veo"] is False
    assert render_calls[0]["animate_scenes"] == [1, 2, 4, 6]  # оживлена только часть кадров (4 из 6)!
    assert len(yt_uploads) == 1
    assert yt_uploads[0]["privacy_status"] == "public"

    # Повторный тик НЕ создаёт дубль на YouTube
    fired_again = await vctx.trigger_due_pitch_auto_jobs(
        fake_bot, now_utc=datetime(2026, 12, 31, 13, 35, tzinfo=timezone.utc)
    )
    assert fired_again == []
    assert len(yt_uploads) == 1
    pub_row = await test_store.get_video_publication_for_job(jid_1, "shorts")
    assert pub_row is not None and "YtZeroHil01" in str(pub_row.get("url") or "")

    # === ВЕТКА ВЕТО: пользователь нажимает «🛑 Отмена» на дайджесте до истечения 90 мин ===
    monkeypatch.setattr(bot_mod, "_enrich_short_video_source", fake_enrich)
    monkeypatch.setattr(bot_mod, "_unfurl_video_text_only", fake_unfurl)
    res_pick2 = await bot_mod._pitch_launch_selected_item(
        fake_bot,
        chat_id=265715923,
        batch_id=batch_1,
        pick_idx=1,
        unfurl_fn=fake_unfurl,
        enrich_fn=fake_enrich,
    )
    jid_2 = res_pick2["job_id"]

    class _CancelCQ:
        data = f"vpitch:cancel:{batch_1}"
        from_user = SimpleNamespace(id=265715923)
        bot = fake_bot
        message = SimpleNamespace(
            chat=SimpleNamespace(id=265715923),
            message_id=999,
            edit_text=lambda *_a, **_kw: asyncio.sleep(0),
        )

        async def answer(self, *_a, **_kw):
            return None

    import asyncio
    await bot_mod.cb_vpitch(_CancelCQ())

    cancelled_job = await test_store.get_video_job(jid_2)
    assert cancelled_job.state == "cancelled"
    assert cancelled_job.job_overrides().get("__pitch_auto_status") == "cancelled"

    # Даже через +3 часа отменённый питч НЕ запускает ни превью, ни рендер, ни залив на YouTube!
    fired_after_cancel = await vctx.trigger_due_pitch_auto_jobs(
        fake_bot, now_utc=datetime(2026, 12, 31, 16, 30, tzinfo=timezone.utc)
    )
    assert fired_after_cancel == []
    assert preview_calls == [jid_1]
    assert len(render_calls) == 1
    assert len(yt_uploads) == 1
