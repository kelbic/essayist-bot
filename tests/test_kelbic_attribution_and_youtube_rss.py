"""Zero-cost ($0.00) unit tests for publication attribution, /vpub grouping, YouTube RSS /vstats, and claim status."""
from __future__ import annotations

import json
import sqlite3
from datetime import datetime, timezone
from pathlib import Path
from types import SimpleNamespace

import pytest
from aiogram.filters import CommandObject

import bot as bot_mod
import essayist as ess_mod
import store
import youtube_rss


SAMPLE_YOUTUBE_ATOM_XML = """<?xml version="1.0" encoding="UTF-8"?>
<feed xmlns:yt="http://www.youtube.com/xml/schemas/2015"
      xmlns:media="http://search.yahoo.com/mrss/"
      xmlns="http://www.w3.org/2005/Atom">
  <yt:channelId>UC_KELBIC_TEST_CHANNEL_0001</yt:channelId>
  <title>Kelbic</title>
  <entry>
    <id>yt:video:dQw4w9WgXcQ</id>
    <yt:videoId>dQw4w9WgXcQ</yt:videoId>
    <yt:channelId>UC_KELBIC_TEST_CHANNEL_0001</yt:channelId>
    <title>ИИ-хакер завис в аркадной игре на 104 минуты</title>
    <link rel="alternate" href="https://www.youtube.com/shorts/dQw4w9WgXcQ"/>
    <published>2026-12-20T00:00:00+00:00</published>
    <updated>2026-12-22T06:00:00+00:00</updated>
    <media:group>
      <media:title>ИИ-хакер завис в аркадной игре на 104 минуты</media:title>
      <media:community>
        <media:starRating count="48" average="5.00" min="1" max="5"/>
        <media:statistics views="1450"/>
      </media:community>
    </media:group>
  </entry>
</feed>
"""


def _make_fake_msg(text: str, uid: int = 265715923) -> Any:
    answers: list[dict] = []

    class _Sent:
        async def edit_text(self, txt: str, **kw) -> None:
            answers.append({"text": txt, **kw})

    class _Msg:
        from_user = SimpleNamespace(id=uid, username="owner")
        _answers = answers

        async def answer(self, txt: str, **kw):
            answers.append({"text": txt, **kw})
            return _Sent()

    return _Msg()


@pytest.mark.asyncio
async def test_video_publications_migration_export_attribution_and_vpub_grouping(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    db_p = tmp_path / "legacy_pubs.db"
    # 1) Создаём старую схему `video_publications` БЕЗ новых колонок, чтобы проверить ALTER TABLE миграцию
    with sqlite3.connect(str(db_p)) as conn:
        conn.execute(
            """
            CREATE TABLE video_publications (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                job_id INTEGER NOT NULL,
                platform TEXT NOT NULL,
                url TEXT NOT NULL DEFAULT '',
                published_at TEXT NOT NULL,
                views INTEGER NOT NULL DEFAULT 0,
                avg_view_pct REAL,
                completion_pct REAL,
                hold_3s_pct REAL,
                comments INTEGER NOT NULL DEFAULT 0,
                script_profile TEXT NOT NULL DEFAULT 'hook_first',
                captions_mode TEXT NOT NULL DEFAULT 'karaoke',
                theme TEXT NOT NULL DEFAULT '',
                updated_at TEXT NOT NULL,
                UNIQUE(job_id, platform)
            )
            """
        )

    st = store.Store(str(db_p), str(tmp_path / "pub.jsonl"))
    await st.init()

    with sqlite3.connect(str(db_p)) as conn:
        cols = {r[1] for r in conn.execute("PRAGMA table_info(video_publications)").fetchall()}
    for required_col in (
        "prompt_version",
        "scenes_count",
        "voice_id",
        "motion_mode",
        "visual_style",
        "topic_claim_status",
        "published_at_utc",
    ):
        assert required_col in cols, f"Missing migrated column: {required_col}"

    # 2) Создаём 2 ролика с разными реальными параметрами и фиксируем экспорт
    j1 = await st.create_video_job(
        user_id=265715923,
        source_text="Tracebit honeypot",
        state="done",
        theme="cartoon",
        prompt_version="v3_director",
    )
    await st.update_video_job(
        j1,
        script_json=json.dumps(
            {
                "theme": "cartoon",
                "prompt_version": "v3_director",
                "target_scenes": 4,
                "voice_key": "author_male",
                "topic_claim_status": "confirmed",
                "voiceover_ru": "Бот вскрыл облако и завис в аркаде.",
                "beats": [{"index": i} for i in range(1, 5)],
            },
            ensure_ascii=False,
        ),
    )
    await st.sync_job_export_attribution(
        j1,
        motion_mode="i2v_rhythm",
        voice_id="author_male",
        visual_style="cartoon",
        scenes_count=4,
    )

    j2 = await st.create_video_job(
        user_id=265715923,
        source_text="Vegas roulette demo",
        state="done",
        theme="cinema",
        prompt_version="v3_story6_arc",
    )
    await st.update_video_job(
        j2,
        script_json=json.dumps(
            {
                "theme": "cinema",
                "prompt_version": "v3_story6_arc",
                "target_scenes": 6,
                "voice_key": "sister_female",
                "topic_claim_status": "author_only",
                "voiceover_ru": "Автор опыта утверждает, что смартфон угадал сектор рулетки.",
                "beats": [{"index": i} for i in range(1, 7)],
            },
            ensure_ascii=False,
        ),
    )
    await st.sync_job_export_attribution(
        j2,
        motion_mode="i2v_full",
        voice_id="sister_female",
        visual_style="cinema",
        scenes_count=6,
    )

    rec1 = await st.upsert_video_publication(
        j1,
        "shorts",
        url="https://www.youtube.com/shorts/dQw4w9WgXcQ",
        views=900,
        likes=31,
        published_at_utc="2026-12-20T00:00:00Z",
    )
    rec2 = await st.upsert_video_publication(
        j2,
        "shorts",
        url="https://www.youtube.com/shorts/aBcDeFgHiJk",
        views=2600,
        likes=140,
        published_at_utc="2026-12-21T12:00:00Z",
    )
    assert rec1["prompt_version"] == "v3_director"
    assert rec1["scenes_count"] == 4
    assert rec1["voice_id"] == "author_male"
    assert rec1["motion_mode"] == "i2v_rhythm"
    assert rec1["visual_style"] == "cartoon"
    assert rec1["topic_claim_status"] == "confirmed"
    assert rec1["published_at_utc"] == "2026-12-20T00:00:00Z"
    assert rec1["youtube_video_id"] == "dQw4w9WgXcQ"

    assert rec2["prompt_version"] == "v3_story6_arc"
    assert rec2["scenes_count"] == 6
    assert rec2["voice_id"] == "sister_female"
    assert rec2["motion_mode"] == "i2v_full"
    assert rec2["visual_style"] == "cinema"
    assert rec2["topic_claim_status"] == "author_only"

    # Сводка `/vpub` группирует по реальным параметрам (2 отдельные группы, а не одна свалка `hook_first/karaoke`!)
    summary = await st.summarize_video_publications_by_profile()
    assert len(summary) == 2
    monkeypatch.setattr(bot_mod, "st", st)
    monkeypatch.setattr(bot_mod, "ADMIN", 265715923)
    msg_vpub = _make_fake_msg("/vpub")
    await bot_mod.cmd_vpub(msg_vpub, CommandObject(prefix="/", command="vpub", args=""))
    vpub_html = msg_vpub._answers[-1]["text"]
    assert "v3_director" in vpub_html and "4sc" in vpub_html and "i2v_rhythm" in vpub_html
    assert "v3_story6_arc" in vpub_html and "6sc" in vpub_html and "claim:author_only" in vpub_html


@pytest.mark.asyncio
async def test_youtube_rss_6h_24h_48h_7d_checkpoints_and_vstats_command(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    st = store.Store(str(tmp_path / "yt_metrics.db"), str(tmp_path / "pub.jsonl"))
    await st.init()

    jid = await st.create_video_job(
        user_id=265715923,
        source_text="Tracebit honeypot",
        state="done",
        theme="cartoon",
        prompt_version="v3_director",
    )
    await st.upsert_video_publication(
        jid,
        "shorts",
        url="https://youtube.com/shorts/dQw4w9WgXcQ?feature=share",
        views=10,
    )

    feed_parsed = youtube_rss.parse_youtube_feed_xml(SAMPLE_YOUTUBE_ATOM_XML)
    assert feed_parsed["channel_id"] == "UC_KELBIC_TEST_CHANNEL_0001"
    assert len(feed_parsed["entries"]) == 1
    assert feed_parsed["entries"][0]["views"] == 1450
    assert feed_parsed["entries"][0]["likes"] == 48

    # Прогоняем 4 последовательных часовых среза на отметках +6ч, +24ч, +48ч и +7д (168ч) от `2026-12-20T00:00:00Z`
    schedule = [
        ("6h", datetime(2026, 12, 20, 6, 15, 0, tzinfo=timezone.utc), 320, 14),
        ("24h", datetime(2026, 12, 21, 0, 10, 0, tzinfo=timezone.utc), 1180, 39),
        ("48h", datetime(2026, 12, 22, 0, 20, 0, tzinfo=timezone.utc), 2450, 81),
        ("7d", datetime(2026, 12, 27, 0, 30, 0, tzinfo=timezone.utc), 5900, 215),
    ]
    for cp_code, poll_dt, v_cnt, l_cnt in schedule:
        xml_cur = SAMPLE_YOUTUBE_ATOM_XML.replace('views="1450"', f'views="{v_cnt}"').replace(
            'count="48"', f'count="{l_cnt}"'
        )
        res = await bot_mod.poll_youtube_channel_stats_once(
            st,
            channel_id="UC_KELBIC_TEST_CHANNEL_0001",
            http_get=lambda _u, _t, payload=xml_cur: payload.encode("utf-8"),
            now_utc=poll_dt,
        )
        assert res["ok"] is True
        assert [c["checkpoint"] for c in res["checkpoints_saved"]] == [cp_code]

    rows = await st.list_youtube_video_metrics()
    assert len(rows) == 1
    r0 = rows[0]
    assert r0["job_id"] == jid
    assert (r0["views_6h"], r0["likes_6h"]) == (320, 14)
    assert (r0["views_24h"], r0["likes_24h"]) == (1180, 39)
    assert (r0["views_48h"], r0["likes_48h"]) == (2450, 81)
    assert (r0["views_7d"], r0["likes_7d"]) == (5900, 215)
    assert (r0["views"], r0["likes"]) == (5900, 215)

    # Привязанная публикация в `video_publications` автоматически обновила `views`, `likes` и `published_at_utc`!
    pubs = await st.list_video_publications()
    assert pubs[0]["views"] == 5900
    assert pubs[0]["likes"] == 215
    assert pubs[0]["published_at_utc"] == "2026-12-20T00:00:00Z"

    # Проверка `/vstats` без живой сети (из локального кэша БД)
    monkeypatch.setattr(bot_mod, "st", st)
    monkeypatch.setattr(bot_mod, "ADMIN", 265715923)
    msg_vs = _make_fake_msg("/vstats")
    await bot_mod.cmd_vstats(msg_vs, CommandObject(prefix="/", command="vstats", args=""))
    vs_html = msg_vs._answers[-1]["text"]
    assert "6ч:320👁/14👍" in vs_html
    assert "24ч:1180👁/39👍" in vs_html
    assert "48ч:2450👁/81👍" in vs_html
    assert "7д:5900👁/215👍" in vs_html


def test_essayist_brief_claim_status_helper() -> None:
    st_p, body_p = ess_mod.classify_brief_claim_status(
        "TOPIC_PARTIAL\n- Статья есть только в блоге автора — [blog.example] (один источник)\nНЕ ПОДТВЕРЖДЕНО: независимых замеров нет."
    )
    assert st_p == "author_only" and not body_p.startswith("TOPIC_PARTIAL")

    st_d, _ = ess_mod.classify_brief_claim_status(
        "CLAIM_STATUS: disputed\n- Авторы демо опровергли спонтанность протокола (конфликт)."
    )
    assert st_d == "disputed"

    st_c, _ = ess_mod.classify_brief_claim_status(
        "CLAIM_STATUS: confirmed\n- Доклад опубликован в Nature — [nature.com]\n- Данные воспроизведены MIT — [mit.edu]"
    )
    assert st_c == "confirmed"


@pytest.mark.asyncio
async def test_length_button_clears_markup_before_slow_osint_and_handles_double_tap(tmp_path: Path) -> None:
    """Регрессия job_114: кнопки выбора длины убираются ДО 10-секундного OSINT, а повторный тап не кидает show_alert."""
    import asyncio
    import video_flow as vf

    st = store.Store(str(tmp_path / "test_len_race.db"))
    await st.init()
    wd_root = tmp_path / "video_jobs"
    wd_root.mkdir(parents=True, exist_ok=True)
    jid = await st.create_video_job(
        user_id=265715923,
        source_msg_id=101,
        channel_id=0,
        source_text="https://x.com/SHAyesbullshi/status/2135034869822689352",
        media_paths=[],
        work_dir=str(wd_root / "job_1"),
        state="choose_length",
    )

    osint_entered = asyncio.Event()
    release_osint = asyncio.Event()

    async def _slow_enrich(_txt: str):
        osint_entered.set()
        await release_osint.wait()
        return ("CLAIM_STATUS: author_only\n- Пост автора без внешней верификации.", 0.0, 0, 0)

    class _FakeRunner:
        async def launch(self, **_kw):
            return None

        async def wait_result(self, *_a, **_kw):
            await asyncio.sleep(3600)
            return {"ok": True}

        async def stop(self, *_a, **_kw):
            return None

    class _FakeBot:
        def __init__(self) -> None:
            self.sent: list[str] = []

        async def send_message(self, _cid: int, text: str, **_kw):
            self.sent.append(text)
            return SimpleNamespace(message_id=999)

    ctx = vf.VideoFlowContext(
        st=st,
        admin_id=265715923,
        list_channels_cb=lambda _u: asyncio.sleep(0, result=[]),
        run_essay_cb=lambda *_a: asyncio.sleep(0),
        runner=_FakeRunner(),  # type: ignore[arg-type]
        jobs_dir=wd_root,
        enrich_short_cb=_slow_enrich,
        unfurl_text_cb=lambda _u: asyncio.sleep(0, result="Author claims AI passed exam in 12 seconds"),
    )
    router = vf.create_video_router(ctx)
    cb_handler = router.callback_query.handlers[0].callback

    markup_edits: list[Any] = []
    fake_bot = _FakeBot()
    fake_card_msg = SimpleNamespace(
        chat=SimpleNamespace(id=265715923, type="private"),
        photo=None,
        audio=None,
        video=None,
        edit_reply_markup=lambda reply_markup=None: (markup_edits.append(reply_markup), asyncio.sleep(0))[1],
    )

    answers_1: list[tuple[str, bool]] = []
    cq1 = SimpleNamespace(
        data=f"vid:len:{jid}:6",
        from_user=SimpleNamespace(id=265715923, username="kelbic"),
        message=fake_card_msg,
        bot=fake_bot,
        answer=lambda text="", show_alert=False: (answers_1.append((text, show_alert)), asyncio.sleep(0))[1],
    )

    t1 = asyncio.create_task(cb_handler(cq1))
    await asyncio.wait_for(osint_entered.wait(), timeout=2.0)

    # Клавиатура ОБЯЗАНА исчезнуть сразу при захвате `scripting`, ещё пока идёт 10-секундный OSINT!
    assert markup_edits == [None]

    # Повторный клик в полёте (double-tap) не выбрасывает модальный алерт "Выбор длины недоступен (scripting)"!
    answers_2: list[tuple[str, bool]] = []
    cq2 = SimpleNamespace(
        data=f"vid:len:{jid}:6",
        from_user=SimpleNamespace(id=265715923, username="kelbic"),
        message=fake_card_msg,
        bot=fake_bot,
        answer=lambda text="", show_alert=False: (answers_2.append((text, show_alert)), asyncio.sleep(0))[1],
    )
    await cb_handler(cq2)
    assert len(answers_2) == 1
    assert answers_2[0][1] is False
    assert "Выбор длины недоступен" not in answers_2[0][0]
    assert "уже пишется" in answers_2[0][0]

    release_osint.set()
    await asyncio.wait_for(t1, timeout=2.0)
    await st.update_video_job(jid, state="cancelled")


@pytest.mark.asyncio
async def test_per_scene_cards_1024_caption_overflow_compact_buttons_and_batch_edit_png_cache(tmp_path: Path) -> None:
    """Проверяет:
    1) Посценовую раскладку `1️⃣..6️⃣` и подсветку `⚠️ >9` на Шаге 1, Шаге 2/3 и под готовым MP4;
    2) Укладывание в `caption <= 1024` без лишнего сообщения И фоллбэк в ответное сообщение (с обновлением через `editMessageText`) при `> 1024` БЕЗ обрезки сцен;
    3) Укороченные двухколоночные кнопки Шага 2/3 (`🎨 Стиль ($0)`, `🔄 Кадры ($0.24)`, `🎲 Дубль ($0.03)`, `📝 Текст`);
    4) Пакетную правку `Сцена 1: ...\\nСцена 2: ...` на `preview_ready`, сохраняющую кэш PNG/JPG кадров Nano Banana на диске ($0.00 картинок).
    """
    import asyncio
    import video_flow as vf

    vo_overloaded = (
        "Один американский программист потратил 1500 долларов, чтобы ИИ полностью автоматически прошёл за него 16 месяцев учёбы в университете. "
        "Он не прочитал ни одной страницы учебника, но успешно получил диплом. "
        "Чтобы обмануть проверку, бот изображал троечника: вставлял опечатки, подмешивал сленг, сдавал работы днём. "
        "Но именно эта небрежность растрогала профессора антропологии: наконец-то текст живого человека! "
        "А 22 устных экзамена он сдал по суфлёру: бот подсказывал даже запинки. "
        "Сам автор признаётся: «У меня на руках настоящий диплом, но настоящего образования я не получил»"
    )
    beats6 = [
        {"index": 1, "title": "АВТОПИЛОТ", "anchor_phrase": "Один американский программист", "visual": "Аудитория с роботом", "keyframe_prompt": "KF1"},
        {"index": 2, "title": "ДИПЛОМ", "anchor_phrase": "Он не прочитал", "visual": "Закрытые учебники", "keyframe_prompt": "KF2"},
        {"index": 3, "title": "ОПЕЧАТКИ", "anchor_phrase": "Чтобы обмануть проверку,", "visual": "Лист бумаги", "keyframe_prompt": "KF3"},
        {"index": 4, "title": "ПРОФЕССОР", "anchor_phrase": "Но именно эта", "visual": "Профессор в кардигане", "keyframe_prompt": "KF4"},
        {"index": 5, "title": "СУФЛЁР", "anchor_phrase": "А 22 устных", "visual": "Веб-камера на мониторе", "keyframe_prompt": "KF5"},
        {"index": 6, "title": "ПРИЗНАНИЕ", "anchor_phrase": "Сам автор признаётся:", "visual": "Кабинет со стопкой бумаг", "keyframe_prompt": "KF6"},
    ]
    script6 = {
        "lang": "ru",
        "theme": "cartoon",
        "target_scenes": 6,
        "hud_title": "ДИПЛОМ ЗА 1500 ДОЛЛАРОВ",
        "author_edited_text": True,
        "voiceover_ru": vo_overloaded,
        "beats": beats6,
    }

    # 1. Шаг 1: посценовая раскладка + флаг `⚠️ >9` на перегруженной Сцене 1
    card_step1 = vf._format_script_card(116, script6)
    for em in ("1️⃣", "2️⃣", "3️⃣", "4️⃣", "5️⃣", "6️⃣"):
        assert em in card_step1
    assert "⚠️ &gt;9]" in card_step1
    assert "<blockquote>" not in card_step1

    # 2. Короткие мобильные кнопки Шага 2/3 (все двухколоночные подписи <= 18 символов)
    kb_prev = vf._kb_preview_ready(116, theme="cartoon", veo_est_cost_usd=2.16, rhythm_est_cost_usd=1.44, n_shots=6, rhythm_count=4)
    two_col_labels = [b.text for row in kb_prev.inline_keyboard if len(row) == 2 for b in row]
    assert two_col_labels == ["🎨 Стиль ($0)", "🔄 Кадры ($0.24)", "🎲 Дубль ($0.03)", "📝 Текст"]
    assert all(len(lbl) <= 18 for lbl in two_col_labels)

    # 3. Шаг 2/3 (`_deliver_preview_bundle`): сначала умещается в `<= 1024`, затем проверяем overflow `> 1024`
    st = store.Store(str(tmp_path / "cards_116.db"))
    await st.init()
    wd_root = tmp_path / "video_jobs"
    wd = wd_root / "job_1"
    (wd / "keyframes").mkdir(parents=True, exist_ok=True)
    for idx in range(1, 7):
        (wd / "keyframes" / f"kf_{idx:02d}.jpg").write_bytes(b"\xff\xd8\xff\xe0" + bytes([idx]) * 4096)
    (wd / "contact_sheet_12.jpg").write_bytes(b"\xff\xd8\xff\xe0SHEET")
    (wd / "voice_clean_48k.wav").write_bytes(b"RIFF0000WAVE")
    (wd / "preview_audio.mp3").write_bytes(b"ID3AUDIO")

    shots_sd = [
        {"index": 1, "t0": 0.0, "t1": 8.0, "beat_dur_s": 8.0, "veo_seconds": 8, "spoken_text": "Один американский программист потратил 1500 долларов, чтобы ИИ полностью автоматически прошёл за него 16 месяцев учёбы в университете."},
        {"index": 2, "t0": 8.0, "t1": 12.1, "beat_dur_s": 4.1, "veo_seconds": 4, "spoken_text": "Он не прочитал ни одной страницы учебника, но успешно получил диплом."},
        {"index": 3, "t0": 12.1, "t1": 18.4, "beat_dur_s": 6.3, "veo_seconds": 6, "spoken_text": "Чтобы обмануть проверку, бот изображал троечника: вставлял опечатки, подмешивал сленг, сдавал работы днём."},
        {"index": 4, "t0": 18.4, "t1": 24.1, "beat_dur_s": 5.7, "veo_seconds": 6, "spoken_text": "Но именно эта небрежность растрогала профессора антропологии: наконец-то текст живого человека!"},
        {"index": 5, "t0": 24.1, "t1": 28.7, "beat_dur_s": 4.6, "veo_seconds": 5, "spoken_text": "А 22 устных экзамена он сдал по суфлёру: бот подсказывал даже запинки."},
        {"index": 6, "t0": 28.7, "t1": 34.4, "beat_dur_s": 5.7, "veo_seconds": 6, "spoken_text": "Сам автор признаётся: «У меня на руках настоящий диплом, но настоящего образования я не получил»"},
    ]
    (wd / "story_data.json").write_text(
        json.dumps({"duration_s": 34.4, "cartoon_plan": {"shots": shots_sd, "rhythm_indices": [1, 2, 4, 6]}}, ensure_ascii=False),
        encoding="utf-8",
    )
    (wd / "script.json").write_text(json.dumps(script6, ensure_ascii=False), encoding="utf-8")

    jid = await st.create_video_job(
        user_id=265715923,
        source_msg_id=501,
        channel_id=0,
        source_text="Тема диплома",
        media_paths=[],
        work_dir=str(wd),
        state="preview_ready",
    )
    await st.update_video_job(jid, theme="cartoon", cost_usd=0.3082, script_json=json.dumps(script6, ensure_ascii=False), sheet_path=str(wd / "contact_sheet_12.jpg"), preview_mp3_path=str(wd / "preview_audio.mp3"))

    class _RecBot:
        def __init__(self) -> None:
            self.photos: list[dict[str, Any]] = []
            self.videos: list[dict[str, Any]] = []
            self.messages: list[dict[str, Any]] = []
            self.edited_texts: list[dict[str, Any]] = []
            self._next_mid = 700

        async def send_audio(self, chat_id: int, **kw):
            self._next_mid += 1
            return SimpleNamespace(message_id=self._next_mid)

        async def send_photo(self, chat_id: int, **kw):
            self._next_mid += 1
            self.photos.append({"message_id": self._next_mid, **kw})
            return SimpleNamespace(message_id=self._next_mid)

        async def send_video(self, chat_id: int, **kw):
            self._next_mid += 1
            self.videos.append({"message_id": self._next_mid, **kw})
            return SimpleNamespace(message_id=self._next_mid)

        async def send_message(self, chat_id: int, text: str, **kw):
            self._next_mid += 1
            self.messages.append({"message_id": self._next_mid, "text": text, **kw})
            return SimpleNamespace(message_id=self._next_mid)

        async def edit_message_text(self, text: str, chat_id: int, message_id: int, **kw):
            self.edited_texts.append({"message_id": message_id, "text": text, **kw})
            return SimpleNamespace(message_id=message_id)

    class _NoopRunner:
        def __init__(self) -> None:
            self.launches: list[dict[str, Any]] = []

        async def launch(self, **kw):
            self.launches.append(kw)

        async def wait_result(self, *_a, **_kw):
            return {
                "ok": True,
                "mp4_path": str(wd / "final.mp4"),
                "animated_indices": [1, 2, 4, 6],
                "render": {"duration_s": 35.97, "size_mb": 8.4, "fps": 30, "veo_total_sec": 24, "veo_cost_usd": 1.44},
            }

        async def stop(self, *_a, **_kw):
            return None

    bot = _RecBot()
    runner = _NoopRunner()
    ctx = vf.VideoFlowContext(
        st=st,
        admin_id=265715923,
        list_channels_cb=lambda _u: asyncio.sleep(0, result=[]),
        run_essay_cb=lambda *_a: asyncio.sleep(0),
        runner=runner,  # type: ignore[arg-type]
        jobs_dir=wd_root,
    )

    # 3a. Компактная 6-сценная карточка укладывается прямо в caption фото (`<= 1024` видимых UTF-16 единиц)!
    await ctx._deliver_preview_bundle(
        bot,  # type: ignore[arg-type]
        265715923,
        jid,
        meta={"duration_s": 34.4, "cartoon_shots": 6, "veo_est_cost_usd": 2.16, "rhythm_est_cost_usd": 1.44},
        pf={"cartoon_shots": 6},
    )
    assert len(bot.photos) == 1
    cap_fit = bot.photos[0]["caption"]
    assert vf._telegram_visible_utf16_len(cap_fit) <= 1024
    assert "1️⃣ 🎬" in cap_fit and "3️⃣ 🖼" in cap_fit and "6️⃣ 🎬" in cap_fit
    assert "8.0с ⚠️ &gt;9]" in cap_fit
    assert len(bot.messages) == 0

    # 3b. При длинных заметках/сценах (`> 1024`) сцены НЕ режутся: шапка остаётся в caption, а полная раскладка `1️⃣..6️⃣` уходит отдельным сообщением!
    await ctx._deliver_preview_bundle(
        bot,  # type: ignore[arg-type]
        265715923,
        jid,
        meta={
            "duration_s": 34.4,
            "cartoon_shots": 6,
            "veo_est_cost_usd": 2.16,
            "rhythm_est_cost_usd": 1.44,
            "warning": "Длинная диагностическая заметка превью " * 5,
            "vlm_status": "WARN (" + ("проверь деталь кадра; " * 6) + ")",
        },
        pf={"cartoon_shots": 6, "warnings": ["Дополнительное предупреждение префлайта для теста лимита 1024"]},
    )
    assert len(bot.photos) == 2
    cap_short = bot.photos[1]["caption"]
    assert vf._telegram_visible_utf16_len(cap_short) <= 1024
    assert "в сообщении ниже" in cap_short
    assert len(bot.messages) == 1
    ov_txt = bot.messages[0]["text"]
    for em in ("1️⃣ 🎬", "2️⃣ 🎬", "3️⃣ 🖼", "4️⃣ 🎬", "5️⃣ 🖼", "6️⃣ 🎬"):
        assert em in ov_txt
    assert "настоящего образования я не получил" in ov_txt  # без обрезки финала!

    # 4. Пакетная правка `Сцена 1: ...\nСцена 2: ...` одним сообщением:
    #    - сохраняет все 6 PNG/JPG кадров Nano Banana на диске (`0` запусков воркера / `$0.00` картинок);
    #    - инвалидирует старый `voice_clean_48k.wav`;
    #    - обновляет overflow-сообщение через `editMessageText`;
    #    - снимает перегруз `⚠️ >9` со Сцены 1!
    kf_bytes_before = {i: (wd / "keyframes" / f"kf_{i:02d}.jpg").read_bytes() for i in range(1, 7)}
    answers_batch: list[str] = []
    batch_msg = SimpleNamespace(
        message_id=888,
        text=(
            "Сцена 1: Программист отдал 1500 долларов автономному боту.\n"
            "Сцена 2: ИИ прошёл за него 16 месяцев вуза и получил диплом без учебников."
        ),
        caption=None,
        photo=None,
        media_group_id=None,
        reply_to_message=None,
        from_user=SimpleNamespace(id=265715923, username="kelbic"),
        chat=SimpleNamespace(id=265715923, type="private"),
        bot=bot,
        answer=lambda text="", **_kw: (answers_batch.append(text), asyncio.sleep(0, result=SimpleNamespace(message_id=889)))[1],
    )
    await ctx.handle_grouped_input([batch_msg])  # type: ignore[list-item]
    assert runner.launches == []
    for i in range(1, 7):
        assert (wd / "keyframes" / f"kf_{i:02d}.jpg").read_bytes() == kf_bytes_before[i]
    assert not (wd / "voice_clean_48k.wav").exists()
    assert len(bot.edited_texts) == 1
    assert "⚠️ &gt;9]" not in answers_batch[-1]
    assert "1️⃣ <code>[7 сл" in answers_batch[-1]

    # 5. Финальный MP4 (`_await_render`) тоже выводит посценовую раскладку с иконками `🎬` / `🖼`
    (wd / "final.mp4").write_bytes(b"\x00\x00\x00\x18ftypmp42MOCKMP4")
    await st.update_video_job(jid, state="rendering")
    await ctx._await_render(bot, 265715923, jid, "essvid-1-render-1", wd / "res_render.json")  # type: ignore[arg-type]
    assert len(bot.videos) == 1
    vid_cap = bot.videos[0]["caption"]
    assert vf._telegram_visible_utf16_len(vid_cap) <= 1024
    assert ("1️⃣ 🎬" in vid_cap) or any("1️⃣ 🎬" in m["text"] for m in bot.messages[1:])


