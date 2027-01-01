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

    # Проверяем наличие кнопки «🛑 Отмена» ОТДЕЛЬНО и на дайджесте питчера, и на карточке сценария Шага 1
    digest_msgs = [m for m in [*fake_bot.sent, *fake_bot.edited] if "Видео-Дайджест БД" in m["text"]]
    script_msgs = [m for m in fake_bot.sent if "Шаг 1/3 — Сценарий" in m["text"]]
    assert digest_msgs and script_msgs
    digest_btns = [b.text for r in digest_msgs[-1]["reply_markup"].inline_keyboard for b in r]
    script_btns = [b.text for r in script_msgs[-1]["reply_markup"].inline_keyboard for b in r]
    assert any("🛑 Отмена" in t for t in digest_btns)
    assert any("🛑 Отмена" in t for t in script_btns)
    assert "Zero-HIL автосборка" in script_msgs[-1]["text"]

    # H1: насыщаем БД 35 старыми задачами `done` и `script_edit` — они НЕ должны вытеснить свежий питч!
    for i in range(35):
        old_jid = await test_store.create_video_job(
            user_id=265715923,
            source_text=f"old_{i}",
            state="done" if i % 2 == 0 else "script_edit",
            theme="cartoon",
        )
        assert old_jid > 0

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

    # H3: нажатие «Отмена» ПОСЛЕ публикации в YouTube блокируется (не ставит cancelled и не пишет ложный rejected!)
    import asyncio
    c_after_pub = await test_store.cancel_video_job_atomic(jid_1)
    assert c_after_pub["ok"] is False and c_after_pub["reason"] == "already_uploaded"
    assert (await test_store.get_video_job(jid_1)).state == "done"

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


@pytest.mark.asyncio
async def test_vpitch_zero_hil_edge_cases_await_script_races_retries_and_recovery(tmp_path: Path, monkeypatch) -> None:
    """Проверяет критические краевые случаи:
    - Реальный `_await_script` сам взводит `armed` и `__pitch_auto_deadline_utc`.
    - M3: правка на 89-й минуте продлевает дедлайн минимум на +20 минут.
    - M1: две параллельные попытки `auto_upload_job_to_youtube` заливают ролик ровно 1 раз.
    - M7: запрет платного I2V ставит паузу `paused_no_i2v` вместо тихого залива статики Ken Burns.
    - M4: 3 неудачных старта `start_preview_step -> False` с backoff переводят задачу в `auto_failed` без спама.
    - M6: застрявший после рестарта `uploading_yt` переводится в `upload_interrupted` без слепого дубля.
    - M2: выключение тумблера разоружает активные таймеры, а просрочка > 180 мин помечает `expired`.
    """
    import asyncio

    es_db = tmp_path / "es_edges.db"
    jobs_dir = tmp_path / "jobs_edges"
    st_e = store.Store(str(es_db))
    await st_e.init()
    monkeypatch.setattr(video_flow, "VIDEO_JOBS_DIR", jobs_dir)

    vctx = video_flow.VideoFlowContext(
        st=st_e,
        admin_id=265715923,
        list_channels_cb=lambda *_a, **_kw: [],
        run_essay_cb=lambda *_a, **_kw: None,
    )
    fake_bot = _FakeBot()

    # 1) Реальный `_await_script` взводит `armed` + `deadline_utc` из `waiting_script`
    jid_real = await st_e.create_video_job(user_id=265715923, source_text="Unitree demo", state="scripting", theme="cartoon")
    wd_real = vctx.make_work_dir(jid_real)
    wd_real.mkdir(parents=True, exist_ok=True)
    res_p = wd_real / "res_sc.json"
    await st_e.update_video_job(
        jid_real,
        work_dir=str(wd_real),
        job_overrides_json=json.dumps(
            {"__pitch_auto_mode": "rhythm_yt", "__pitch_auto_status": "waiting_script", "__pitch_auto_veto_min": "90"},
            ensure_ascii=False,
        ),
    )

    async def fake_wait_res(_unit: str, _rp: Path, **_kw):
        return {
            "ok": True,
            "script": {
                "theme": "cartoon",
                "lang": "ru",
                "target_scenes": 4,
                "hud_title": " ТЕСТ ",
                "voiceover_ru": "Раз два три четыре пять шесть семь восемь.",
                "beats": [{"index": i, "title": f"С{i}", "visual": f"К{i}"} for i in range(1, 5)],
            },
        }

    monkeypatch.setattr(vctx.runner, "wait_result", fake_wait_res)
    await vctx._await_script(fake_bot, 265715923, jid_real, "unit-1", res_p)
    j_armed = await st_e.get_video_job(jid_real)
    assert j_armed.state == "script_edit"
    ov_armed = j_armed.job_overrides()
    assert ov_armed["__pitch_auto_status"] == "armed"
    dl_initial = video_flow._parse_iso_utc(ov_armed["__pitch_auto_deadline_utc"])
    assert dl_initial is not None

    # 2) M3: правка за 1 минуту до дедлайна продлевает дедлайн минимум на +20 мин
    near_dl_now = dl_initial - timedelta(minutes=1)
    sc_edit = j_armed.script_dict()
    video_flow._touch_pitch_auto_on_edit(ov_armed, sc_edit, now_utc=near_dl_now)
    dl_after_edit = video_flow._parse_iso_utc(ov_armed["__pitch_auto_deadline_utc"])
    assert dl_after_edit >= near_dl_now + timedelta(minutes=19, seconds=58)
    assert sc_edit["__pitch_auto"]["deadline_utc"] == ov_armed["__pitch_auto_deadline_utc"]
    await st_e.set_pitch_auto_status_atomic(jid_real, "disarmed")

    # 3) M7: при отключённом платном I2V `_continue_pitch_auto_after_preview` ставит `paused_no_i2v`, НЕ рендерит статику!
    jid_noi2v = await st_e.create_video_job(user_id=265715923, source_text="No I2V", state="preview_ready", theme="cartoon")
    wd_n = vctx.make_work_dir(jid_noi2v)
    wd_n.mkdir(parents=True, exist_ok=True)
    (wd_n / "story_data.json").write_text(
        json.dumps({"cartoon_plan": {"shots": [{"index": 1, "media_mode": "ai"}, {"index": 2, "media_mode": "ai"}]}}),
        encoding="utf-8",
    )
    await st_e.update_video_job(
        jid_noi2v,
        work_dir=str(wd_n),
        job_overrides_json=json.dumps({"__pitch_auto_mode": "rhythm_yt", "__pitch_auto_status": "running_preview"}),
    )
    monkeypatch.setattr(vctx, "_allow_paid_i2v_for_user", lambda _u: False)
    cont_ok = await vctx._continue_pitch_auto_after_preview(fake_bot, 265715923, jid_noi2v)
    assert cont_ok is False
    assert (await st_e.get_video_job(jid_noi2v)).job_overrides()["__pitch_auto_status"] == "paused_no_i2v"

    # 4) M1: две одновременные корутины `auto_upload_job_to_youtube` вызывают YouTube API строго ОДИН раз!
    jid_race = await st_e.create_video_job(user_id=265715923, source_text="Race YT", state="done", theme="cartoon")
    wd_r = vctx.make_work_dir(jid_race)
    wd_r.mkdir(parents=True, exist_ok=True)
    mp4_r = wd_r / "final.mp4"
    mp4_r.write_bytes(b"\x00" * 512)
    await st_e.update_video_job(
        jid_race,
        work_dir=str(wd_r),
        mp4_path=str(mp4_r),
        job_overrides_json=json.dumps({"__pitch_auto_mode": "rhythm_yt", "__pitch_auto_status": "running_render"}),
    )
    upload_cnt = 0

    def slow_yt_upload(_p, **kw):
        nonlocal upload_cnt
        import time as _t
        _t.sleep(0.05)
        upload_cnt += 1
        return {
            "video_id": f"RaceVid{upload_cnt}",
            "url": f"https://www.youtube.com/shorts/RaceVid{upload_cnt}",
            "studio_url": f"https://studio.youtube.com/video/RaceVid{upload_cnt}/edit",
            "privacy_status": kw.get("privacy_status", "public"),
            "title": kw.get("title", "Race"),
        }

    monkeypatch.setattr(video_flow.youtube_upload, "upload_video_to_youtube", slow_yt_upload)
    r1, r2 = await asyncio.gather(
        vctx.auto_upload_job_to_youtube(fake_bot, 265715923, jid_race),
        vctx.auto_upload_job_to_youtube(fake_bot, 265715923, jid_race),
    )
    assert upload_cnt == 1
    assert sum(1 for r in (r1, r2) if r.get("ok") and not r.get("already_uploaded")) == 1

    # 5) M6: застрявший после рестарта `uploading_yt` переводится в `upload_interrupted` без повторной загрузки
    jid_int = await st_e.create_video_job(user_id=265715923, source_text="Interrupted YT", state="done", theme="cartoon")
    await st_e.update_video_job(
        jid_int,
        mp4_path=str(mp4_r),
        job_overrides_json=json.dumps({"__pitch_auto_mode": "rhythm_yt", "__pitch_auto_status": "uploading_yt"}),
    )
    await vctx.trigger_due_pitch_auto_jobs(fake_bot, now_utc=datetime(2026, 12, 31, 18, 0, tzinfo=timezone.utc))
    assert (await st_e.get_video_job(jid_int)).job_overrides()["__pitch_auto_status"] == "upload_interrupted"
    assert upload_cnt == 1

    # 6) M4: 3 сбоя `start_preview_step -> False` переводят задачу в `auto_failed` и не блокируют очередь
    jid_flaky = await st_e.create_video_job(user_id=265715923, source_text="Flaky", state="script_edit", theme="cartoon")
    await st_e.update_video_job(
        jid_flaky,
        job_overrides_json=json.dumps(
            {
                "__pitch_auto_mode": "rhythm_yt",
                "__pitch_auto_status": "armed",
                "__pitch_auto_deadline_utc": "2026-12-31T12:00:00Z",
            }
        ),
    )

    async def always_false_prev(*_a, **_kw) -> bool:
        return False

    monkeypatch.setattr(vctx, "start_preview_step", always_false_prev)
    t_base = datetime(2026, 12, 31, 12, 5, tzinfo=timezone.utc)
    for step_i in range(3):
        await vctx.trigger_due_pitch_auto_jobs(fake_bot, now_utc=t_base + timedelta(minutes=step_i * 3))
    assert (await st_e.get_video_job(jid_flaky)).job_overrides()["__pitch_auto_status"] == "auto_failed"

    # 7) M2: просрочка > 180 мин помечает `expired`, а `disarm_armed_pitch_auto_jobs` снимает активные таймеры
    jid_old = await st_e.create_video_job(user_id=265715923, source_text="Stale", state="script_edit", theme="cartoon")
    await st_e.update_video_job(
        jid_old,
        job_overrides_json=json.dumps(
            {
                "__pitch_auto_mode": "rhythm_yt",
                "__pitch_auto_status": "armed",
                "__pitch_auto_deadline_utc": "2026-12-30T10:00:00Z",
            }
        ),
    )
    await vctx.trigger_due_pitch_auto_jobs(fake_bot, now_utc=datetime(2026, 12, 31, 12, 0, tzinfo=timezone.utc))
    assert (await st_e.get_video_job(jid_old)).job_overrides()["__pitch_auto_status"] == "expired"

    jid_active_arm = await st_e.create_video_job(user_id=265715923, source_text="ActiveArmed", state="script_edit", theme="cartoon")
    await st_e.update_video_job(
        jid_active_arm,
        job_overrides_json=json.dumps(
            {
                "__pitch_auto_mode": "rhythm_yt",
                "__pitch_auto_status": "armed",
                "__pitch_auto_deadline_utc": "2027-01-01T12:00:00Z",
            }
        ),
    )
    disarmed = await st_e.disarm_armed_pitch_auto_jobs()
    assert jid_active_arm in disarmed
    assert (await st_e.get_video_job(jid_active_arm)).job_overrides()["__pitch_auto_status"] == "disarmed"

    # 8) Pass-2 Blocker #2: `_upsert_overflow_breakdown_message` со старым снимком `VideoJob` НЕ затирает конкурентный `cancelled`
    jid_ovf = await st_e.create_video_job(user_id=265715923, source_text="OverflowRace", state="done", theme="cartoon")
    await st_e.update_video_job(
        jid_ovf,
        job_overrides_json=json.dumps({"__pitch_auto_mode": "rhythm_yt", "__pitch_auto_status": "running_render"}),
    )
    stale_snapshot = await st_e.get_video_job(jid_ovf)
    await st_e.cancel_video_job_atomic(jid_ovf)
    await video_flow._upsert_overflow_breakdown_message(fake_bot, st_e, stale_snapshot, 265715923, "<b>Сцены</b>")
    ov_after_ovf = (await st_e.get_video_job(jid_ovf)).job_overrides()
    assert ov_after_ovf["__pitch_auto_status"] == "cancelled"
    assert ov_after_ovf.get("__preview_breakdown_msg_id")

    # 9) Pass-2 Blocker #1: ручной `vid:ytgo:<id>:public` работает без TypeError и синхронизирует дайджест питчера
    synced_batches: list[tuple[int, int]] = []

    async def on_sync_cb(_b, cid: int, bid: int) -> None:
        synced_batches.append((cid, bid))

    vctx.on_pitch_batch_sync_cb = on_sync_cb
    vrouter = video_flow.create_video_router(vctx)
    cb_video_fn = vrouter.callback_query.handlers[0].callback

    jid_man_yt = await st_e.create_video_job(user_id=265715923, source_text="ManualYT", state="done", theme="cartoon")
    await st_e.update_video_job(
        jid_man_yt,
        mp4_path=str(mp4_r),
        job_overrides_json=json.dumps(
            {"__pitch_auto_mode": "rhythm_yt", "__pitch_auto_status": "manual_takeover", "__pitch_batch_id": "77"}
        ),
    )

    class _YtGoCQ:
        data = f"vid:ytgo:{jid_man_yt}:public"
        from_user = SimpleNamespace(id=265715923, username="owner")
        bot = fake_bot
        message = SimpleNamespace(
            chat=SimpleNamespace(id=265715923),
            message_id=888,
            caption=None,
            text="preview",
            edit_text=lambda *_a, **_kw: asyncio.sleep(0),
            edit_reply_markup=lambda *_a, **_kw: asyncio.sleep(0),
        )

        async def answer(self, *_a, **_kw):
            return None

    await cb_video_fn(_YtGoCQ())
    j_man_after = await st_e.get_video_job(jid_man_yt)
    assert j_man_after.job_overrides().get("__yt_video_id")
    assert j_man_after.job_overrides().get("__pitch_auto_status") == "uploaded_yt"
    assert synced_batches == [(265715923, 77)]

    # 10) Pass-2 Blocker #3 + #4: реальный `start_preview_step` переживает сбой `send_message`,
    # а при параллельной отмене во время сбоя `runner.launch` НЕ воскрешает `cancelled` обратно в `script_edit`!
    vctx_real_start = video_flow.VideoFlowContext(
        st=st_e,
        admin_id=265715923,
        list_channels_cb=lambda *_a, **_kw: [],
        run_essay_cb=lambda *_a, **_kw: None,
    )
    jid_tg_err = await st_e.create_video_job(user_id=265715923, source_text="TgErr", state="script_edit", theme="cartoon")
    wd_tg = vctx_real_start.make_work_dir(jid_tg_err)
    wd_tg.mkdir(parents=True, exist_ok=True)
    await st_e.update_video_job(
        jid_tg_err,
        work_dir=str(wd_tg),
        script_json=json.dumps({"theme": "cartoon", "lang": "ru", "voiceover_ru": "Тест.", "beats": [{"index": 1}]}),
    )

    class _FlakyTgBot(_FakeBot):
        async def send_message(self, *_a, **_kw):
            raise RuntimeError("Telegram 502 Bad Gateway")

    launched_units: list[str] = []

    async def fake_launch_ok(**kw):
        launched_units.append(str(kw["unit_name"]))

    async def fake_await_noop(*_a, **_kw):
        return None

    monkeypatch.setattr(vctx_real_start.runner, "launch", fake_launch_ok)
    monkeypatch.setattr(vctx_real_start, "_await_preview_pipeline", fake_await_noop)
    ok_tg = await vctx_real_start.start_preview_step(_FlakyTgBot(), 265715923, jid_tg_err)
    assert ok_tg is True and len(launched_units) == 1
    await st_e.update_video_job(jid_tg_err, state="preview_ready", unit_name="")

    # Теперь проверяем отмену задачи прямо в момент падения `runner.launch`
    jid_cancel_race = await st_e.create_video_job(user_id=265715923, source_text="CancelRace", state="script_edit", theme="cartoon")
    wd_cr = vctx_real_start.make_work_dir(jid_cancel_race)
    wd_cr.mkdir(parents=True, exist_ok=True)
    await st_e.update_video_job(
        jid_cancel_race,
        work_dir=str(wd_cr),
        script_json=json.dumps({"theme": "cartoon", "lang": "ru", "voiceover_ru": "Тест.", "beats": [{"index": 1}]}),
        job_overrides_json=json.dumps({"__pitch_auto_mode": "rhythm_yt", "__pitch_auto_status": "running_preview"}),
    )

    async def cancel_then_crash(**_kw):
        await st_e.cancel_video_job_atomic(jid_cancel_race)
        raise RuntimeError("systemd transient failure")

    monkeypatch.setattr(vctx_real_start.runner, "launch", cancel_then_crash)
    ok_cr = await vctx_real_start.start_preview_step(fake_bot, 265715923, jid_cancel_race)
    assert ok_cr is False
    j_cr_after = await st_e.get_video_job(jid_cancel_race)
    assert j_cr_after.state == "cancelled"
    assert j_cr_after.job_overrides()["__pitch_auto_status"] == "cancelled"

    # 11) Pass-3 Blocker: `disputed` на выходе воркера сценария (`waiting_script` -> `paused_disputed`)
    # и после добора OSINT на уже взведённой карточке (`armed` -> `paused_disputed`) НЕ запускают автосборку и автозалив!
    for idx_d, init_st_d in enumerate(("waiting_script", "armed"), start=1):
        jid_disp = await st_e.create_video_job(user_id=265715923, source_text=f"Disputed_{idx_d}", state="scripting", theme="cartoon")
        wd_d = vctx.make_work_dir(jid_disp)
        wd_d.mkdir(parents=True, exist_ok=True)
        res_d = wd_d / "res_disp.json"
        ov_d_init = {"__pitch_auto_mode": "rhythm_yt", "__pitch_auto_status": init_st_d, "__pitch_auto_veto_min": "90"}
        if init_st_d == "armed":
            ov_d_init["__pitch_auto_deadline_utc"] = "2026-12-31T12:00:00Z"
        await st_e.update_video_job(
            jid_disp,
            work_dir=str(wd_d),
            job_overrides_json=json.dumps(ov_d_init, ensure_ascii=False),
        )

        async def fake_wait_disputed(_unit: str, _rp: Path, **_kw):
            return {
                "ok": True,
                "script": {
                    "theme": "cartoon",
                    "lang": "ru",
                    "target_scenes": 4,
                    "topic_claim_status": "disputed",
                    "hud_title": "СПОРНЫЙ СЮЖЕТ",
                    "voiceover_ru": "В вебе нашли опровержение этого заявления.",
                    "beats": [{"index": i, "title": f"С{i}", "visual": f"К{i}"} for i in range(1, 5)],
                },
            }

        monkeypatch.setattr(vctx.runner, "wait_result", fake_wait_disputed)
        await vctx._await_script(fake_bot, 265715923, jid_disp, f"unit-disp-{idx_d}", res_d)
        j_disp_saved = await st_e.get_video_job(jid_disp)
        assert j_disp_saved.state == "script_edit"
        assert j_disp_saved.job_overrides()["__pitch_auto_status"] == "paused_disputed"
        assert j_disp_saved.script_dict()["__pitch_auto"]["status"] == "paused_disputed"

    fired_disp = await vctx.trigger_due_pitch_auto_jobs(
        fake_bot, now_utc=datetime(2026, 12, 31, 15, 0, tzinfo=timezone.utc)
    )
    assert fired_disp == []

    # 12) Pass-4 Blocker: `start_script_step` передаёт пустой `topic_claim_status` при `confirmed` в overrides
    # (чтобы реальный `classify_topic_claim_status` в воркере сам поймал `CLAIM_STATUS: disputed` / `[COMMUNITY NOTE]`),
    # но передаёт липкий `"disputed"`, если сюжет УЖЕ помечен спорным!
    video_flow._ensure_twidgest_on_sys_path()
    from core import canvas_story_engine as cse  # type: ignore[import-not-found]

    captured_payloads: list[dict] = []

    async def capture_script_launch(**kw):
        captured_payloads.append(dict(kw["request_payload"]))

    async def noop_await_script(*_a, **_kw):
        return None

    monkeypatch.setattr(vctx_real_start.runner, "launch", capture_script_launch)
    monkeypatch.setattr(vctx_real_start, "_await_script", noop_await_script)

    jid_p_conf = await st_e.create_video_job(
        user_id=265715923,
        source_text="Robot startup claims 1000x battery [COMMUNITY NOTE: debunked fake]",
        state="choose_format",
        theme="cartoon",
    )
    wd_pc = vctx_real_start.make_work_dir(jid_p_conf)
    wd_pc.mkdir(parents=True, exist_ok=True)
    await st_e.update_video_job(
        jid_p_conf,
        work_dir=str(wd_pc),
        job_overrides_json=json.dumps({"topic_claim_status": "confirmed", "__pitch_auto_mode": "rhythm_yt"}),
    )
    assert await vctx_real_start.start_script_step(fake_bot, 265715923, jid_p_conf) is True
    assert captured_payloads[-1]["topic_claim_status"] == ""
    assert (
        cse.classify_topic_claim_status(
            captured_payloads[-1]["source_text"],
            osint_brief="CLAIM_STATUS: disputed\nНезависимые тесты опровергли заявление.",
            explicit_status=captured_payloads[-1]["topic_claim_status"],
        )
        == "disputed"
    )
    # И `_keep_script_without_new_facts` НЕ глотает новый `CLAIM_STATUS: disputed` как «нет новых фактов»
    await st_e.update_video_job(
        jid_p_conf,
        state="scripting",
        unit_name="",
        script_json=json.dumps({"theme": "cartoon", "topic_claim_status": "confirmed", "voiceover_ru": "Старый текст."}),
    )
    j_pc_loaded = await st_e.get_video_job(jid_p_conf)
    kept_disp = await vctx_real_start._keep_script_without_new_facts(
        fake_bot,
        265715923,
        j_pc_loaded,
        wd_pc,
        "CLAIM_STATUS: disputed",
        "",
        j_pc_loaded,
    )
    assert kept_disp is False
    await st_e.update_video_job(jid_p_conf, state="script_edit", unit_name="")

    jid_p_sticky = await st_e.create_video_job(
        user_id=265715923,
        source_text="Already disputed claim",
        state="choose_format",
        theme="cartoon",
    )
    wd_ps = vctx_real_start.make_work_dir(jid_p_sticky)
    wd_ps.mkdir(parents=True, exist_ok=True)
    await st_e.update_video_job(
        jid_p_sticky,
        work_dir=str(wd_ps),
        job_overrides_json=json.dumps({"topic_claim_status": "disputed"}),
    )
    assert await vctx_real_start.start_script_step(fake_bot, 265715923, jid_p_sticky) is True
    assert captured_payloads[-1]["topic_claim_status"] == "disputed"
    await st_e.update_video_job(jid_p_sticky, state="script_edit", unit_name="")

    # 13) Pass-5 Blocker: нейтральный `source_text`, в `osint_brief.json` закэширован `confirmed` с верным `source_hash`,
    # задача `armed`, а повторный `start_script_step(force_osint=True)` получает `CLAIM_STATUS: disputed` БЕЗ цифр:
    # кэш обязан обновиться, воркер получает новый `disputed`-бриф, а `_await_script` ставит `paused_disputed`!
    import hashlib as _hashlib_t

    neutral_src = "Robot startup unveiled a new home battery prototype on stage today"
    neutral_hash = _hashlib_t.sha256(neutral_src.encode("utf-8")).hexdigest()[:16]

    async def fake_disputed_enrich_no_nums(_q: str):
        return ("CLAIM_STATUS: disputed\n- Независимые тесты опровергли заявление стартапа.", 0.0, 0, 0)

    vctx_real_start.enrich_short_cb = fake_disputed_enrich_no_nums
    vctx_real_start.on_pitch_batch_sync_cb = on_sync_cb
    synced_batches.clear()

    jid_cache_disp = await st_e.create_video_job(
        user_id=265715923,
        source_text=neutral_src,
        state="script_edit",
        theme="cartoon",
    )
    wd_cd = vctx_real_start.make_work_dir(jid_cache_disp)
    wd_cd.mkdir(parents=True, exist_ok=True)
    (wd_cd / "osint_brief.json").write_text(
        json.dumps(
            {
                "source_hash": neutral_hash,
                "brief": "CLAIM_STATUS: confirmed\n- Презентация прошла в Сан-Франциско.",
                "from_pitch": True,
            },
            ensure_ascii=False,
        ),
        encoding="utf-8",
    )
    await st_e.update_video_job(
        jid_cache_disp,
        work_dir=str(wd_cd),
        script_json=json.dumps(
            {
                "theme": "cartoon",
                "lang": "ru",
                "topic_claim_status": "confirmed",
                "voiceover_ru": "Стартап показал новую домашнюю батарею на сцене.",
                "beats": [{"index": 1, "title": "С1", "visual": "К1"}],
                "__pitch_auto": {
                    "mode": "rhythm_yt",
                    "status": "armed",
                    "deadline_utc": "2026-12-31T14:00:00Z",
                    "veto_min": 90,
                },
            },
            ensure_ascii=False,
        ),
        job_overrides_json=json.dumps(
            {
                "topic_claim_status": "confirmed",
                "__pitch_auto_mode": "rhythm_yt",
                "__pitch_auto_status": "armed",
                "__pitch_auto_deadline_utc": "2026-12-31T14:00:00Z",
                "__pitch_auto_veto_min": "90",
                "__pitch_batch_id": "88",
            },
            ensure_ascii=False,
        ),
    )

    assert await vctx_real_start.start_script_step(fake_bot, 265715923, jid_cache_disp, force_osint=True) is True
    last_pl = captured_payloads[-1]
    assert "CLAIM_STATUS: disputed" in last_pl["osint_brief"]
    assert "Сан-Франциско" in last_pl["osint_brief"]  # прежняя фактура сохранена без старого CLAIM_STATUS!
    computed_claim = cse.classify_topic_claim_status(
        last_pl["source_text"],
        osint_brief=last_pl["osint_brief"],
        explicit_status=last_pl["topic_claim_status"],
    )
    assert computed_claim == "disputed"

    async def fake_worker_returns_computed(_u: str, _rp: Path, **_kw):
        return {
            "ok": True,
            "script": {
                "theme": "cartoon",
                "lang": "ru",
                "target_scenes": 4,
                "topic_claim_status": computed_claim,
                "hud_title": "БАТАРЕЯ ПОД ВОПРОСОМ",
                "voiceover_ru": "Стартап показал батарею, но независимые тесты опровергли заявление.",
                "beats": [{"index": i, "title": f"С{i}", "visual": f"К{i}"} for i in range(1, 5)],
            },
        }

    monkeypatch.setattr(vctx.runner, "wait_result", fake_worker_returns_computed)
    await vctx._await_script(fake_bot, 265715923, jid_cache_disp, "unit-cd", wd_cd / "res_cd.json")
    j_cd_after = await st_e.get_video_job(jid_cache_disp)
    assert j_cd_after.job_overrides()["__pitch_auto_status"] == "paused_disputed"
    assert j_cd_after.script_dict()["__pitch_auto"]["status"] == "paused_disputed"

    # Повторный `force_osint=True` на УЖЕ спорном сценарии без новых фактов идёт через `_keep_script_without_new_facts` и сохраняет `paused_disputed` + синхронизацию дайджеста
    await st_e.update_video_job(
        jid_cache_disp,
        job_overrides_json=json.dumps(
            {
                **j_cd_after.job_overrides(),
                "__pitch_auto_status": "armed",
            },
            ensure_ascii=False,
        ),
    )
    synced_batches.clear()
    assert await vctx_real_start.start_script_step(fake_bot, 265715923, jid_cache_disp, force_osint=True) is False
    assert (await st_e.get_video_job(jid_cache_disp)).job_overrides()["__pitch_auto_status"] == "paused_disputed"
    assert (265715923, 88) in synced_batches
    assert "Сан-Франциско" in (wd_cd / "osint_brief.json").read_text(encoding="utf-8")


class _StopLoop(BaseException):
    pass


@pytest.mark.asyncio
async def test_pitcher_tells_owner_why_a_slot_is_empty(tmp_path: Path, monkeypatch) -> None:
    """Пропущенный слот — одно сообщение с причиной и ближайшими темами; первый сбой модели ещё не пропуск."""
    test_store = store.Store(str(tmp_path / "es.db"))
    await test_store.init()
    fake = _FakeBot()
    monkeypatch.setattr(bot_mod, "st", test_store)
    monkeypatch.setattr(bot_mod, "ADMIN", 265715923)
    monkeypatch.setattr(bot_mod, "_ensure_video_router", lambda: None)
    near = [{"headline_ru": "Фермеры сравнили <датчики>", "why": "нет неожиданности", "author": "beta", "url": "https://x.com/beta/status/1"}]
    replies = [
        {"ok": False, "reason": "no_strong_topics", "pool_size": 66, "near_misses": near},
        {"ok": False, "reason": "llm_unavailable", "pool_size": 40},
        {"ok": False, "reason": "llm_unavailable", "pool_size": 40},
    ]
    slots = ["2027-01-02 09:00", "2027-01-02 18:30"]

    async def fake_once(_bot, **_kw):
        return replies.pop(0)

    def fake_due(*_a, last_slot_key="", **_kw):
        rest = [s for s in slots if s > last_slot_key]
        return rest[0] if rest else None

    sent_after: list[int] = []

    async def fake_sleep(_sec):
        sent_after.append(len(fake.sent))
        if len(sent_after) > 5:
            raise _StopLoop

    monkeypatch.setattr(bot_mod, "run_video_pitch_once", fake_once)
    monkeypatch.setattr(bot_mod, "_due_video_pitch_slot_msk", fake_due)
    monkeypatch.setattr(bot_mod.asyncio, "sleep", fake_sleep)
    monkeypatch.delenv("PYTEST_CURRENT_TEST", raising=False)
    with pytest.raises(_StopLoop):
        await bot_mod.video_pitch_loop(fake)

    assert sent_after == [0, 1, 1, 2, 2, 2]  # слот 09:00; сбой модели; слот 18:30 пропущен; дальше тишина
    first, second = fake.sent[0], fake.sent[1]
    assert first["chat_id"] == 265715923 and "Питчер 09:00 МСК: ролика не будет" in first["text"]
    assert "сильной темы не нашлось" in first["text"] and "Просмотрено тем: 66" in first["text"]
    assert "Фермеры сравнили &lt;датчики&gt;" in first["text"] and "нет неожиданности" in first["text"]
    assert "18:30" in second["text"] and "не ответила ни одна модель" in second["text"]


def test_pitch_card_names_backup_model_and_shows_what_to_check() -> None:
    items = [{"headline_ru": "Хинтон пожалел о работе", "author": "a", "hook_idea_ru": "Инженер Хинтон пожалел.", "check_notes": ["«Инженер»", "14"]}]

    def card(ranked_by: str) -> str:
        return bot_mod._format_video_pitch_digest_card({"id": 1, "items": items, "pool_size": 5, "ranked_by": ranked_by})[0]

    assert "Проверь по посту: «Инженер», 14" in card("llm_producer")
    assert "запасная модель: Gemini" in card("llm_producer_gemini_fallback") and "эвристика" not in card("llm_producer_gemini_fallback")
    assert "запасная модель" in card("llm_producer_gateway_fallback") and "эвристика" not in card("llm_producer_gateway_fallback")
    assert "эвристика" in card("heuristic_strong_fallback")
    disputed = bot_mod._format_pitch_skip_note({"reason": "all_disputed", "near_misses": [{"headline_ru": "Слух про GPT"}]})
    assert "Опровергнуты:" in disputed and "пришли мне ссылку" not in disputed
