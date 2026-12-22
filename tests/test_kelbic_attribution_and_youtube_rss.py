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

