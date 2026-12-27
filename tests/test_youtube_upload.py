"""Тесты прямой загрузки готового ролика в YouTube Shorts (`youtube_upload.py` + `video_flow`)."""
from __future__ import annotations

import json
from pathlib import Path
from types import SimpleNamespace

import pytest

import store
import video_flow
import youtube_upload as yu


def test_build_shorts_metadata_and_parse_reply_edits() -> None:
    sc = {
        "hud_title": "ШЕСТОЙ ПАЛЕЦ НА РУКЕ",
        "voiceover_ru": (
            "Больше 100 человек согласились примерить на руку дополнительный мизинец. "
            "Это палец-робот, а надеть его предложили учёные из Кембриджского университета. "
            "Оказалось, мозг подстраивается под прибавку почти сразу."
        ),
    }
    meta = yu.build_shorts_metadata(sc, lang="ru")
    assert meta["title"] == "Шестой палец на руке"
    assert "Больше 100 человек" in meta["description"]
    assert "AI за 5 минут" in meta["description"]
    assert "#Shorts" in meta["description"]
    assert meta["category_id"] == "28"

    # Правка через 1-я строка = название, ниже = описание
    t2, d2 = yu.parse_yt_meta_edit("Учёные пришили шестой палец\n\nКороткое новое описание #Shorts", meta["title"], meta["description"])
    assert t2 == "Учёные пришили шестой палец"
    assert d2 == "Короткое новое описание #Shorts"

    # Правка через явные метки
    t3, d3 = yu.parse_yt_meta_edit("Название: Новый хит\nОписание: И вот почему это работает.", meta["title"], meta["description"])
    assert t3 == "Новый хит"
    assert d3 == "И вот почему это работает."

    # Одна строка меняет только название
    t4, d4 = yu.parse_yt_meta_edit("Только новое название", t3, d3)
    assert t4 == "Только новое название"
    assert d4 == d3


def test_upload_video_to_youtube_resumable_and_scope_error(tmp_path: Path) -> None:
    mp4 = tmp_path / "final.mp4"
    mp4.write_bytes(b"\x00\x00\x00\x18ftypmp42" + b"x" * 4096)

    creds = {"client_id": "cid", "client_secret": "sec", "refresh_token": "rtok", "api_key": ""}

    def _fake_oauth(url: str, **_kw):
        assert "oauth2.googleapis.com/token" in url
        return {"access_token": "ya29.test_upload_tok"}

    captured: dict = {}

    def _fake_init(url: str, headers: dict, body: bytes):
        captured["init_url"] = url
        captured["init_headers"] = headers
        captured["payload"] = json.loads(body.decode("utf-8"))
        return 200, {"location": "https://upload.example/session123"}, b""

    def _fake_put(url: str, headers: dict, path: Path):
        captured["put_url"] = url
        captured["put_size"] = path.stat().st_size
        return 200, json.dumps(
            {
                "id": "AbCdEfGh123",
                "snippet": {"title": "Шестой палец на руке", "description": "Описание #Shorts"},
                "status": {"privacyStatus": "private"},
            }
        ).encode("utf-8")

    res = yu.upload_video_to_youtube(
        mp4,
        title="Шестой палец на руке",
        description="Описание #Shorts",
        tags=["Shorts", "ИИ"],
        privacy_status="public",
        creds=creds,
        http_json=_fake_oauth,
        initiate_fn=_fake_init,
        upload_fn=_fake_put,
    )
    assert res["ok"] is True
    assert res["video_id"] == "AbCdEfGh123"
    assert res["url"] == "https://www.youtube.com/shorts/AbCdEfGh123"
    assert res["studio_url"] == "https://studio.youtube.com/video/AbCdEfGh123/edit"
    assert res["locked_private_by_audit"] is True
    assert captured["payload"]["snippet"]["title"] == "Шестой палец на руке"
    assert captured["payload"]["status"]["privacyStatus"] == "public"

    # Проверка 403 insufficientPermissions -> понятная ошибка с подсказкой переавторизации
    with pytest.raises(yu.YouTubeUploadPermissionError, match="youtube_oauth_setup.py"):
        yu.upload_video_to_youtube(
            mp4,
            title="Test",
            description="Desc",
            creds=creds,
            http_json=_fake_oauth,
            initiate_fn=lambda _u, _h, _b: (403, {}, b'{"error":{"message":"ACCESS_TOKEN_SCOPE_INSUFFICIENT"}}'),
            upload_fn=_fake_put,
        )


@pytest.mark.asyncio
async def test_kb_done_has_youtube_upload_button_and_links_publication(tmp_path: Path, monkeypatch) -> None:
    st = store.Store(str(tmp_path / "yt_flow.db"))
    await st.init()
    wd = tmp_path / "job_1"
    wd.mkdir()
    mp4 = wd / "final.mp4"
    mp4.write_bytes(b"\x00\x00\x00\x18ftypmp42" + b"y" * 4096)
    sc = {
        "theme": "cartoon",
        "hud_title": "ШЕСТОЙ ПАЛЕЦ",
        "voiceover_ru": "Больше 100 человек примерили робопалец. Мозг привык почти сразу.",
        "beats": [{"index": 1, "title": "ПАЛЕЦ"}],
    }
    jid = await st.create_video_job(user_id=265715923, source_text="test", work_dir=str(wd), state="done")
    await st.update_video_job(jid, state="done", mp4_path=str(mp4), script_json=json.dumps(sc, ensure_ascii=False))

    kb = video_flow._kb_done(jid, has_cover=True, allow_youtube_upload=True)
    cbs = [btn.callback_data for row in kb.inline_keyboard for btn in row]
    assert f"vid:ytmenu:{jid}" in cbs
    kb_tester = video_flow._kb_done(jid, has_cover=True, allow_youtube_upload=False)
    assert f"vid:ytmenu:{jid}" not in [btn.callback_data for row in kb_tester.inline_keyboard for btn in row]

    job = await st.get_video_job(jid)
    assert job is not None
    meta = video_flow._resolve_job_yt_meta(job)
    assert meta["title"] == "Шестой палец"
    assert "#Shorts" in meta["description"]

    # Идемпотентная защита от двойной загрузки на YouTube:
    # 1) Пока видео не загружено — `_find_existing_yt_upload` возвращает None
    assert await video_flow._find_existing_yt_upload(st, job) is None

    # 2) Если уже есть запись в `video_publications` (даже без `__yt_video_id` в overrides) — дубль блокируется!
    await st.upsert_video_publication(jid, "shorts", url="https://www.youtube.com/shorts/DupeGuard11")
    found_pub = await video_flow._find_existing_yt_upload(st, job)
    assert found_pub is not None and found_pub["video_id"] == "DupeGuard11"

    # 3) Если `__yt_video_id` сохранён в overrides — также распознаётся мгновенно
    await st.update_video_job(jid, job_overrides_json=json.dumps({"__yt_video_id": "OverrideId9"}))
    job2 = await st.get_video_job(jid)
    found_ov = await video_flow._find_existing_yt_upload(st, job2)
    assert found_ov is not None and found_ov["video_id"] == "OverrideId9"

