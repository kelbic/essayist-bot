"""Тесты авто-склейки YouTube Shorts ⇄ `video_jobs`, коннектора YouTube Analytics API и панели `/vloop`."""
from __future__ import annotations

import json
from datetime import datetime, timezone
from pathlib import Path
from types import SimpleNamespace

import pytest
from aiogram.filters import CommandObject

import bot as bot_mod
import store
import youtube_analytics as ya


RSS_WITH_DESCRIPTIONS = """<?xml version="1.0" encoding="UTF-8"?>
<feed xmlns:yt="http://www.youtube.com/xml/schemas/2015"
      xmlns:media="http://search.yahoo.com/mrss/"
      xmlns="http://www.w3.org/2005/Atom">
  <yt:channelId>UCYR9k55YiuTW6PkQBINCekg</yt:channelId>
  <title>Kelbic</title>
  <entry>
    <id>yt:video:6l8rzEYLTR8</id>
    <yt:videoId>6l8rzEYLTR8</yt:videoId>
    <title>«У меня на руках настоящий диплом, но настоящего образования я не получил»</title>
    <published>2026-12-22T09:09:54+00:00</published>
    <media:group>
      <media:description>Американский программист потратил 1500 долларов, чтобы ИИ прошёл за него 16 месяцев университета.</media:description>
      <media:community>
        <media:starRating count="100" average="5.00" min="1" max="5"/>
        <media:statistics views="6253"/>
      </media:community>
    </media:group>
  </entry>
  <entry>
    <id>yt:video:MKKLGtxKSiE</id>
    <yt:videoId>MKKLGtxKSiE</yt:videoId>
    <title>Чему котята учат роботов</title>
    <published>2026-12-24T09:16:04+00:00</published>
    <media:group>
      <media:description>Один котёнок ходил сам, а второго носили в корзине в классическом опыте восприятия.</media:description>
      <media:community>
        <media:starRating count="52" average="5.00" min="1" max="5"/>
        <media:statistics views="1635"/>
      </media:community>
    </media:group>
  </entry>
  <entry>
    <id>yt:video:nUNNraISwj0</id>
    <yt:videoId>nUNNraISwj0</yt:videoId>
    <title>Anthropic выпустила язык Rattle</title>
    <published>2026-12-19T05:41:43+00:00</published>
    <media:group>
      <media:description>Anthropic выпустила язык программирования Rattle, где корректность доказывается до байтов x86.</media:description>
      <media:community>
        <media:starRating count="0" average="0.00" min="1" max="5"/>
        <media:statistics views="173"/>
      </media:community>
    </media:group>
  </entry>
  <entry>
    <id>yt:video:vT4_1VXgvPs</id>
    <yt:videoId>vT4_1VXgvPs</yt:videoId>
    <title>Вы смотрели фильм Стивена Спилберга «Искусственный разум»?</title>
    <published>2026-12-22T14:20:50+00:00</published>
    <media:group>
      <media:description>Робота-мальчика находят во льдах спустя две тысячи лет в финале фильма Спилберга.</media:description>
      <media:community>
        <media:starRating count="93" average="5.00" min="1" max="5"/>
        <media:statistics views="3967"/>
      </media:community>
    </media:group>
  </entry>
  <entry>
    <id>yt:video:EROG1Gm91kk</id>
    <yt:videoId>EROG1Gm91kk</yt:videoId>
    <title>OpenAI запустила Skydive</title>
    <published>2026-12-14T21:51:43+00:00</published>
    <media:group>
      <media:description>OpenAI запустила Skydive под девизом вы говорите Skydive делает.</media:description>
      <media:community>
        <media:starRating count="3" average="5.00" min="1" max="5"/>
        <media:statistics views="275"/>
      </media:community>
    </media:group>
  </entry>
</feed>
"""


def test_youtube_analytics_oauth_and_data_api_enrichment() -> None:
    assert ya.parse_iso8601_duration_sec("PT34S") == 34
    assert ya.parse_iso8601_duration_sec("PT1M5S") == 65

    def _fake_google_http(url: str, *, method: str = "GET", headers=None, form_body=None, **_kw):
        if "oauth2.googleapis.com/token" in url:
            assert method == "POST" and form_body["grant_type"] == "refresh_token"
            return {"access_token": "ya29.mock_token"}
        if "googleapis.com/youtube/v3/videos" in url:
            assert headers["Authorization"] == "Bearer ya29.mock_token"
            return {
                "items": [
                    {
                        "id": "6l8rzEYLTR8",
                        "snippet": {"title": "Диплом за 1500$", "description": "Кейс с ботом", "publishedAt": "2026-12-22T09:09:54Z"},
                        "contentDetails": {"duration": "PT34S"},
                        "statistics": {"viewCount": "6300", "likeCount": "102", "commentCount": "19"},
                    }
                ]
            }
        if "youtubeanalytics.googleapis.com/v2/reports" in url:
            return {
                "columnHeaders": [
                    {"name": "video"},
                    {"name": "views"},
                    {"name": "engagedViews"},
                    {"name": "likes"},
                    {"name": "comments"},
                    {"name": "shares"},
                    {"name": "subscribersGained"},
                    {"name": "subscribersLost"},
                    {"name": "averageViewDuration"},
                    {"name": "averageViewPercentage"},
                ],
                "rows": [
                    ["6l8rzEYLTR8", 6100, 4636, 99, 18, 41, 7, 1, 29.8, 87.6],
                ],
            }
        raise AssertionError(f"Unexpected URL {url}")

    enriched = ya.fetch_optional_api_enrichment(
        ["6l8rzEYLTR8"],
        creds={"client_id": "cid", "client_secret": "sec", "refresh_token": "rtok", "api_key": ""},
        http_json=_fake_google_http,
    )
    rec = enriched["6l8rzEYLTR8"]
    assert rec["views"] == 6300  # берётся свежий максимум Data API vs Analytics
    assert rec["comments"] == 19
    assert rec["hold_3s_pct"] == 76.0  # 4636 / 6100
    assert rec["avg_view_pct"] == 87.6
    assert rec["subs_net"] == 6


@pytest.mark.asyncio
async def test_auto_match_youtube_shorts_to_jobs_and_vloop_playbook(tmp_path: Path, monkeypatch) -> None:
    db_p = tmp_path / "loop_test.db"
    st = store.Store(str(db_p))
    await st.init()
    await st.set_setting("youtube_channel_id", "UCYR9k55YiuTW6PkQBINCekg")

    specs = [
        ("cartoon", 6, "Один американский программист потратил 1500 долларов, чтобы ИИ прошёл за него 16 месяцев университета и получил настоящий диплом."),
        ("cartoon_35mm", 6, "Один котёнок ходил сам, а второго носили в корзине, и только активный котёнок научился видеть препятствия."),
        ("cartoon", 4, "Anthropic выпустила язык программирования Rattle, где корректность программ доказывается до байтов x86."),
        ("true_crime", 6, "Вы смотрели фильм Стивена Спилберга Искусственный разум? Робота-мальчика находят во льдах спустя две тысячи лет."),
        ("cartoon", 4, "OpenAI запустила сервис Skydive под девизом вы говорите, Skydive делает."),
    ]
    created_jids = []
    for idx, (theme, n_sc, vo) in enumerate(specs, 1):
        wd = tmp_path / f"job_{idx}"
        wd.mkdir()
        (wd / "story_data.json").write_text(json.dumps({"duration_s": 31.0 if n_sc == 6 else 20.0}), encoding="utf-8")
        sc = {"theme": theme, "voiceover_ru": vo, "hud_title": vo[:32].upper(), "beats": [{"index": i, "title": f"S{i}"} for i in range(1, n_sc + 1)]}
        jid = await st.create_video_job(user_id=265715923, source_text=vo, work_dir=str(wd), state="rendering")
        await st.update_video_job(jid, state="done", theme=theme, prompt_version="v5_prose_first", script_json=json.dumps(sc, ensure_ascii=False))
        await st.sync_job_export_attribution(jid, motion_mode="i2v_rhythm", voice_id="author_male", visual_style=theme, scenes_count=n_sc)
        created_jids.append(jid)

    # Опрашиваем RSS + мок Analytics API (comments/shares/APV) — все 5 Shorts должны САМИ сматчиться со своими `video_jobs`!
    def _mock_api_http(url: str, **_kw):
        if "oauth2.googleapis.com/token" in url:
            return {"access_token": "tok"}
        if "youtube/v3/videos" in url:
            return {"items": [{"id": "6l8rzEYLTR8", "statistics": {"viewCount": "6253", "likeCount": "100", "commentCount": "12"}}]}
        if "youtubeanalytics.googleapis.com" in url:
            return {
                "columnHeaders": [
                    {"name": "video"}, {"name": "views"}, {"name": "engagedViews"},
                    {"name": "likes"}, {"name": "comments"}, {"name": "shares"},
                    {"name": "subscribersGained"}, {"name": "subscribersLost"},
                    {"name": "averageViewDuration"}, {"name": "averageViewPercentage"},
                ],
                "rows": [["6l8rzEYLTR8", 6100, 4636, 100, 12, 27, 6, 0, 29.8, 88.4]],
            }
        raise AssertionError(url)

    monkeypatch.setenv("YOUTUBE_OAUTH_CLIENT_ID", "cid")
    monkeypatch.setenv("YOUTUBE_OAUTH_CLIENT_SECRET", "sec")
    monkeypatch.setenv("YOUTUBE_OAUTH_REFRESH_TOKEN", "rtok")

    res = await bot_mod.poll_youtube_channel_stats_once(
        st,
        http_get=lambda _u, _t: RSS_WITH_DESCRIPTIONS.encode("utf-8"),
        api_http_json=_mock_api_http,
        now_utc=datetime(2026, 12, 25, 8, 30, 0, tzinfo=timezone.utc),
        auto_refresh_playbook=False,
    )
    assert res["ok"] is True
    assert len(res["auto_matched_jobs"]) == 5
    pubs = await st.list_enriched_publications_for_loop()
    assert len(pubs) == 5
    assert {p["job_id"] for p in pubs} == set(created_jids)
    pub_diploma = next(p for p in pubs if p["youtube_video_id"] == "6l8rzEYLTR8")
    assert pub_diploma["comments"] == 12
    assert pub_diploma["shares"] == 27
    assert pub_diploma["avg_view_pct"] == 88.4
    assert "получил настоящий диплом" in pub_diploma["first_line"]

    # Повторный RSS-only тик без API НЕ затирает сохранённые `comments` и `shares` нулями
    monkeypatch.delenv("YOUTUBE_OAUTH_CLIENT_ID", raising=False)
    monkeypatch.delenv("YOUTUBE_OAUTH_CLIENT_SECRET", raising=False)
    monkeypatch.delenv("YOUTUBE_OAUTH_REFRESH_TOKEN", raising=False)
    await bot_mod.poll_youtube_channel_stats_once(
        st,
        http_get=lambda _u, _t: RSS_WITH_DESCRIPTIONS.encode("utf-8"),
        now_utc=datetime(2026, 12, 25, 9, 30, 0, tzinfo=timezone.utc),
        auto_refresh_playbook=False,
    )
    pubs_after = await st.list_enriched_publications_for_loop()
    pub_diploma_after = next(p for p in pubs_after if p["youtube_video_id"] == "6l8rzEYLTR8")
    assert pub_diploma_after["comments"] == 12
    assert pub_diploma_after["shares"] == 27

    # Генерируем `channel_playbook.json` и проверяем панель `/vloop` + переключение `toggle`
    monkeypatch.setattr(bot_mod, "st", st)
    monkeypatch.setattr(bot_mod, "ADMIN", 265715923)
    pb_path = tmp_path / "channel_playbook.json"
    monkeypatch.setenv("CHANNEL_PLAYBOOK_PATH", str(pb_path))

    ev_res = await bot_mod.refresh_channel_growth_playbook(
        st,
        use_llm=False,
        now_utc=datetime(2026, 12, 25, 8, 30, 0, tzinfo=timezone.utc),
    )
    assert ev_res["ok"] is True
    assert pb_path.is_file()

    answers: list[dict] = []
    fake_msg = SimpleNamespace(
        from_user=SimpleNamespace(id=265715923, username="kelbic"),
        answer=lambda text="", **kw: (answers.append({"text": text, **kw}), SimpleNamespace(delete=lambda: None))[1],
    )
    # _make async answer wrapper
    async def _ans_async(text: str = "", **kw):
        answers.append({"text": text, **kw})
        return SimpleNamespace(delete=lambda: None)

    fake_msg.answer = _ans_async
    await bot_mod.cmd_vloop(fake_msg, CommandObject(prefix="/", command="vloop", args=""))
    assert "Playbook: <b>v1</b>" in answers[-1]["text"]
    assert "АКТИВЕН" in answers[-1]["text"]

    await bot_mod.cmd_vloop(fake_msg, CommandObject(prefix="/", command="vloop", args="off"))
    assert "НА ПАУЗЕ" in answers[-1]["text"]


@pytest.mark.asyncio
async def test_backfill_initial_scripts_from_disk_survives_gc_and_feeds_contour2(tmp_path: Path, monkeypatch) -> None:
    """Ретроспективный бэкфилл `initial_script_json` из `res_script_1.json` сохраняет первый черновик ИИ в SQLite навсегда
    (даже после удаления временных файлов из `work_dir`) и выводит Контур 2 в `/vloop`.
    """
    st = store.Store(str(tmp_path / "contour2.db"))
    await st.init()
    for idx in (1, 2, 3):
        wd = tmp_path / f"job_c2_{idx}"
        wd.mkdir()
        init_sc = {
            "theme": "cartoon_35mm",
            "voiceover_ru": f"Модель утверждает: эксперимент номер {idx} якобы завершился сбоем системы.",
            "beats": [
                {"index": 1, "title": "СБОЙ", "visual": "Штекер кабеля входит в серверный порт"},
                {"index": 2, "title": "ИТОГ", "visual": "Пустой монитор в темноте"},
            ],
        }
        final_sc = {
            "theme": "cartoon_35mm",
            "voiceover_ru": f"Двум роботам в опыте номер {idx} отключили свет в лабиринте. Первый нашёл выход на ощупь.",
            "beats": [
                {"index": 1, "title": "ЛАБИРИНТ", "visual": "Лабиринт в разрезе сверху: маленький робот идёт с вытянутыми руками"},
                {"index": 2, "title": "ВЫХОД", "visual": "Распахнутая дверь в конце коридора"},
            ],
        }
        (wd / "res_script_1.json").write_text(json.dumps({"ok": True, "script": init_sc}, ensure_ascii=False), encoding="utf-8")
        jid = await st.create_video_job(user_id=265715923, source_text="Опыт в лабиринте", work_dir=str(wd), state="done")
        await st.update_video_job(jid, state="done", theme="cartoon_35mm", script_json=json.dumps(final_sc, ensure_ascii=False))

    backfilled = await st.backfill_initial_scripts_from_disk()
    assert backfilled == 3

    # Симулируем очистку `res_script_1.json` сборщиком мусора — пара `initial_script` + `final_script` остаётся в БД!
    for idx in (1, 2, 3):
        (tmp_path / f"job_c2_{idx}" / "res_script_1.json").unlink()

    edited_rows = await st.list_author_edited_jobs_for_loop()
    assert len(edited_rows) == 3
    assert "Штекер кабеля" in edited_rows[0]["initial_script"]["beats"][0]["visual"]
    assert "Лабиринт в разрезе" in edited_rows[0]["final_script"]["beats"][0]["visual"]

    monkeypatch.setattr(bot_mod, "st", st)
    monkeypatch.setattr(bot_mod, "ADMIN", 265715923)
    pb_p = tmp_path / "channel_playbook.json"
    monkeypatch.setenv("CHANNEL_PLAYBOOK_PATH", str(pb_p))
    ev = await bot_mod.refresh_channel_growth_playbook(st, use_llm=False)
    assert ev["ok"] is True

    txt, _kb = await bot_mod._format_vloop_dashboard()
    assert "Контур 2 (Твои правки Черновик → Финал)" in txt
    assert "финалы:" in txt
    assert "Финалы (досмотр, комм., репосты)" in txt
    assert "Почерк автора (текст)" in txt
    assert "Почерк автора (промпты кадров)" in txt


def test_should_auto_evolve_with_llm_requires_cooldown_and_batch_delta() -> None:
    """Автопилот Playbook не должен переписывать LLM-правила чаще 72ч и пока не наберётся +5 новых сигналов."""
    pb = {
        "version": 12,
        "evolved_by": "llm_dual_loop_evolver",
        "last_llm_evolved_at_utc": "2026-12-26T14:50:00Z",
        "last_llm_settled_count": 15,
        "last_llm_edited_count": 19,
        "settled_count": 15,
        "author_edit_stats": {"edited_jobs_count": 19},
    }
    # 1) Слишком рано (через 2 часа), даже если пришли новые сигналы -> False
    assert (
        bot_mod._should_auto_evolve_with_llm(
            pb,
            current_settled=25,
            current_edited=30,
            now_utc=datetime(2026, 12, 26, 16, 50, 0, tzinfo=timezone.utc),
        )
        is False
    )
    # 2) Прошло 4 дня (> 72ч), но новых зрелых роликов < 5 и правок < 5 -> False
    assert (
        bot_mod._should_auto_evolve_with_llm(
            pb,
            current_settled=17,
            current_edited=21,
            now_utc=datetime(2026, 12, 30, 15, 0, 0, tzinfo=timezone.utc),
        )
        is False
    )
    # 3) Прошло > 72ч И накопилось +5 новых зрелых роликов -> True
    assert (
        bot_mod._should_auto_evolve_with_llm(
            pb,
            current_settled=20,
            current_edited=20,
            now_utc=datetime(2026, 12, 30, 15, 0, 0, tzinfo=timezone.utc),
        )
        is True
    )


@pytest.mark.asyncio
async def test_poll_youtube_falls_back_to_data_api_when_rss_returns_503(tmp_path: Path, monkeypatch) -> None:
    """Если публичный YouTube Atom RSS отвечает HTTP 503, сборщик автоматически
    переходит на стабильный YouTube Data API v3 (`playlistItems` `UU...` + `videos.list`) + Analytics API v2.
    """
    st = store.Store(str(tmp_path / "yt_503.db"))
    await st.init()
    await st.set_setting("youtube_channel_id", "UCYR9k55YiuTW6PkQBINCekg")
    monkeypatch.setenv("YOUTUBE_OAUTH_CLIENT_ID", "cid")
    monkeypatch.setenv("YOUTUBE_OAUTH_CLIENT_SECRET", "sec")
    monkeypatch.setenv("YOUTUBE_OAUTH_REFRESH_TOKEN", "rtok")

    def _failing_rss(_u: str, _t: float) -> bytes:
        raise RuntimeError("HTTP Error 503: Service Unavailable")

    def _mock_data_api(url: str, **_kw):
        if "oauth2.googleapis.com/token" in url:
            return {"access_token": "tok"}
        if "youtube/v3/playlistItems" in url:
            assert "playlistId=UUYR9k55YiuTW6PkQBINCekg" in url
            return {
                "items": [
                    {
                        "snippet": {"channelTitle": "Kelbic", "title": "Шестой палец", "description": "desc"},
                        "contentDetails": {"videoId": "emLIM0J06hw", "videoPublishedAt": "2026-12-26T05:27:45Z"},
                    }
                ]
            }
        if "youtube/v3/videos" in url:
            return {
                "items": [
                    {
                        "id": "emLIM0J06hw",
                        "snippet": {"title": "Шестой палец", "description": "desc", "publishedAt": "2026-12-26T05:27:45Z"},
                        "contentDetails": {"duration": "PT27S"},
                        "statistics": {"viewCount": "2767", "likeCount": "41", "commentCount": "2"},
                    }
                ]
            }
        if "youtubeanalytics.googleapis.com" in url:
            return {
                "columnHeaders": [
                    {"name": "video"}, {"name": "views"}, {"name": "engagedViews"},
                    {"name": "likes"}, {"name": "comments"}, {"name": "shares"},
                    {"name": "subscribersGained"}, {"name": "subscribersLost"},
                    {"name": "averageViewDuration"}, {"name": "averageViewPercentage"},
                ],
                "rows": [["emLIM0J06hw", 2700, 1512, 41, 2, 5, 3, 0, 21.5, 79.6]],
            }
        raise AssertionError(url)

    res = await bot_mod.poll_youtube_channel_stats_once(
        st,
        http_get=_failing_rss,
        api_http_json=_mock_data_api,
        now_utc=datetime(2026, 12, 27, 8, 30, 0, tzinfo=timezone.utc),
        auto_refresh_playbook=False,
    )
    assert res["ok"] is True
    assert res["feed_source"] == "data_api_fallback"
    assert res["videos_upserted"] == 1
    assert res["api_enriched_count"] == 1



