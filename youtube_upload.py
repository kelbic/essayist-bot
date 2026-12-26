"""Загрузка готовых MP4-роликов из Telegram-бота напрямую в YouTube Shorts (Data API v3, resumable upload).

Использует существующий OAuth2 refresh token (`YOUTUBE_OAUTH_CLIENT_ID`, `YOUTUBE_OAUTH_CLIENT_SECRET`,
`YOUTUBE_OAUTH_REFRESH_TOKEN` из `/etc/essayist-video.env`). Для записи нужен скоуп
`https://www.googleapis.com/auth/youtube.upload` (добавляется разовым запуском
`scripts/youtube_oauth_setup.py --save`).
"""
from __future__ import annotations

import json
import os
import re
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path
from typing import Any, Callable

import youtube_analytics as ya

YT_RESUMABLE_UPLOAD_URL = (
    "https://www.googleapis.com/upload/youtube/v3/videos"
    "?uploadType=resumable&part=snippet,status"
)
DEFAULT_TG_CTA_RU = (
    "📲 Ещё больше разборов об ИИ, роботах и технологиях — в Telegram-канале «AI за 5 минут» "
    "(ссылка в шапке профиля)."
)
DEFAULT_TG_CTA_EN = "📲 More AI & robotics stories — link in channel bio."
MAX_YT_TITLE_CHARS = 95
MAX_YT_DESC_CHARS = 4500


class YouTubeUploadError(RuntimeError):
    """Общая ошибка загрузки в YouTube Data API v3."""


class YouTubeUploadPermissionError(YouTubeUploadError):
    """Токен не содержит скоуп `youtube.upload` или не заданы OAuth-ключи."""


def _clean_line(text: str) -> str:
    return re.sub(r"\s+", " ", str(text or "")).strip()


def _sentence_case_if_all_caps(text: str) -> str:
    s = _clean_line(text)
    if not s:
        return ""
    letters = [ch for ch in s if ch.isalpha()]
    if letters and sum(1 for ch in letters if ch.isupper()) / len(letters) >= 0.8:
        return s[0].upper() + s[1:].lower()
    return s


def _trim_at_word(text: str, max_chars: int) -> str:
    s = _clean_line(text)
    if len(s) <= max_chars:
        return s
    cut = s[: max(10, max_chars - 1)].rsplit(" ", 1)[0]
    return (cut or s[: max_chars - 1]).rstrip(" ,;:-—–") + "…"


def _split_sentences(text: str) -> list[str]:
    clean = _clean_line(text)
    if not clean:
        return []
    return [s.strip() for s in re.split(r"(?<=[.!?…])\s+", clean) if s.strip()]


def build_shorts_metadata(
    script: dict[str, Any] | None,
    *,
    source_text: str = "",
    lang: str = "ru",
    tg_cta: str | None = None,
) -> dict[str, Any]:
    """Формирует краткое цепляющее название и описание для YouTube Shorts из сценария `VideoJob`."""
    sc = script if isinstance(script, dict) else {}
    eff_lang = "en" if str(lang or sc.get("lang") or "ru").strip().lower() == "en" else "ru"
    vo = _clean_line(str(sc.get("voiceover_en") if eff_lang == "en" else sc.get("voiceover_ru") or sc.get("voiceover_ru") or ""))
    sents = _split_sentences(vo)
    cp = sc.get("concept_passport") if isinstance(sc.get("concept_passport"), dict) else {}

    explicit_title = _clean_line(str(sc.get("youtube_title") or ""))
    hud_title = _sentence_case_if_all_caps(str(sc.get("hud_title") or ""))
    hook_title = _clean_line(str(cp.get("hook_text") or (sents[0] if sents else "")))

    # Краткое название: приоритет явному `youtube_title`, затем `hud_title` (если он осмысленный >= 10 симв.),
    # иначе компактная первая фраза хука (<= 88 симв.).
    if explicit_title:
        title = _trim_at_word(explicit_title, MAX_YT_TITLE_CHARS)
    elif len(hud_title) >= 10:
        title = _trim_at_word(hud_title, MAX_YT_TITLE_CHARS)
    elif hook_title:
        title = _trim_at_word(hook_title, 88)
    else:
        fallback = _clean_line(source_text)[:80]
        title = fallback or ("AI & Tech Short" if eff_lang == "en" else "История про ИИ и технологии")

    # Краткое описание: 2–3 первых предложения рассказа (или весь короткий текст до ~320 симв.) + CTA в TG + хэштеги
    lead_parts: list[str] = []
    acc = 0
    for sent in sents[:3]:
        if acc + len(sent) > 340 and lead_parts:
            break
        lead_parts.append(sent)
        acc += len(sent) + 1
    summary = " ".join(lead_parts).strip() or _trim_at_word(vo or source_text, 280)

    if tg_cta is None:
        env_cta = os.environ.get("YOUTUBE_SHORTS_TG_CTA", "").strip()
        cta_line = env_cta or (DEFAULT_TG_CTA_EN if eff_lang == "en" else DEFAULT_TG_CTA_RU)
    else:
        cta_line = tg_cta.strip()

    hashtags = "#Shorts #AI #Tech #Science" if eff_lang == "en" else "#Shorts #ИИ #технологии #наука #нейросети"
    desc_blocks = [b for b in (summary, cta_line, hashtags) if b]
    description = "\n\n".join(desc_blocks)[:MAX_YT_DESC_CHARS]

    tags = (
        ["Shorts", "AI", "technology", "robotics", "science"]
        if eff_lang == "en"
        else ["Shorts", "ИИ", "искусственный интеллект", "технологии", "наука", "роботы"]
    )
    return {
        "title": title,
        "description": description,
        "tags": tags,
        "category_id": "28",  # Science & Technology
        "default_language": eff_lang,
    }


def parse_yt_meta_edit(raw_text: str, current_title: str, current_desc: str) -> tuple[str, str]:
    """Разбирает ответ пользователя на карточку загрузки в YouTube:
    - Явные метки `Название: ...` и/или `Описание: ...`;
    - Либо абзацы: первая строка = название, остальное после переноса/пустой строки = описание;
    - Либо одна строка = новое название (описание сохраняется).
    """
    txt = str(raw_text or "").strip()
    if not txt:
        return current_title, current_desc

    m_title = re.search(r"(?im)^\s*(?:название|заголовок|title)\s*[:\-]\s*(.+)$", txt)
    m_desc = re.search(r"(?ims)^\s*(?:описание|description)\s*[:\-]\s*(.+)\Z", txt)
    if m_title or m_desc:
        new_title = _trim_at_word(m_title.group(1), MAX_YT_TITLE_CHARS) if m_title else current_title
        if m_desc:
            raw_d = m_desc.group(1).strip()
            # Если `Название:` шло после `Описание:`, отрежем его
            if m_title and m_title.start() > m_desc.start():
                raw_d = txt[m_desc.start() : m_title.start()]
                raw_d = re.sub(r"(?i)^\s*(?:описание|description)\s*[:\-]\s*", "", raw_d).strip()
            new_desc = raw_d[:MAX_YT_DESC_CHARS]
        else:
            new_desc = current_desc
        return new_title or current_title, new_desc or current_desc

    lines = [ln.rstrip() for ln in txt.splitlines()]
    first = _clean_line(lines[0])
    rest = "\n".join(lines[1:]).strip()
    if rest:
        return _trim_at_word(first, MAX_YT_TITLE_CHARS) or current_title, rest[:MAX_YT_DESC_CHARS]
    return _trim_at_word(first, MAX_YT_TITLE_CHARS) or current_title, current_desc


def _default_initiate_resumable(
    url: str,
    headers: dict[str, str],
    body_bytes: bytes,
    timeout_s: float = 30.0,
) -> tuple[int, dict[str, str], bytes]:
    req = urllib.request.Request(url, data=body_bytes, method="POST", headers=headers)
    try:
        with urllib.request.urlopen(req, timeout=timeout_s) as resp:
            hdrs = {k.lower(): v for k, v in resp.headers.items()}
            return int(resp.status), hdrs, resp.read()
    except urllib.error.HTTPError as exc:
        err_body = exc.read() if hasattr(exc, "read") else b""
        return int(exc.code), {k.lower(): v for k, v in (exc.headers.items() if exc.headers else [])}, err_body


def _default_upload_binary(
    upload_url: str,
    headers: dict[str, str],
    file_path: Path,
    timeout_s: float = 180.0,
) -> tuple[int, bytes]:
    data = file_path.read_bytes()
    req = urllib.request.Request(upload_url, data=data, method="PUT", headers=headers)
    try:
        with urllib.request.urlopen(req, timeout=timeout_s) as resp:
            return int(resp.status), resp.read()
    except urllib.error.HTTPError as exc:
        err_body = exc.read() if hasattr(exc, "read") else b""
        return int(exc.code), err_body


def upload_video_to_youtube(
    mp4_path: str | Path,
    *,
    title: str,
    description: str,
    tags: list[str] | None = None,
    privacy_status: str = "private",
    category_id: str = "28",
    default_language: str = "ru",
    creds: dict[str, str] | None = None,
    http_json: Callable[..., dict[str, Any]] | None = None,
    initiate_fn: Callable[..., tuple[int, dict[str, str], bytes]] | None = None,
    upload_fn: Callable[..., tuple[int, bytes]] | None = None,
) -> dict[str, Any]:
    """Заливает MP4 в YouTube через Data API v3 (`videos.insert`, resumable upload)."""
    path = Path(mp4_path)
    if not path.is_file():
        raise YouTubeUploadError(f"MP4 не найден на диске: {path}")
    file_size = path.stat().st_size
    if file_size < 1024:
        raise YouTubeUploadError(f"Слишком маленький MP4 ({file_size} байт)")

    c = creds if creds is not None else ya.get_youtube_api_credentials()
    if not (c.get("client_id") and c.get("client_secret") and c.get("refresh_token")):
        raise YouTubeUploadPermissionError(
            "Не настроены OAuth-ключи YouTube (`YOUTUBE_OAUTH_*`). Запусти scripts/youtube_oauth_setup.py --save."
        )

    access_token = ya.exchange_refresh_token(
        c["client_id"], c["client_secret"], c["refresh_token"], http_json=http_json
    )

    eff_privacy = str(privacy_status or "private").strip().lower()
    if eff_privacy not in ("private", "unlisted", "public"):
        eff_privacy = "private"
    clean_title = _trim_at_word(title, 100) or "YouTube Short"
    clean_desc = str(description or "").strip()[:5000]

    payload = {
        "snippet": {
            "title": clean_title,
            "description": clean_desc,
            "tags": [str(t).strip()[:40] for t in (tags or ["Shorts"]) if str(t).strip()][:15],
            "categoryId": str(category_id or "28"),
            "defaultLanguage": str(default_language or "ru"),
        },
        "status": {
            "privacyStatus": eff_privacy,
            "selfDeclaredMadeForKids": False,
        },
    }
    body_bytes = json.dumps(payload, ensure_ascii=False).encode("utf-8")
    init_headers = {
        "Authorization": f"Bearer {access_token}",
        "Content-Type": "application/json; charset=UTF-8",
        "X-Upload-Content-Length": str(file_size),
        "X-Upload-Content-Type": "video/mp4",
    }

    init_caller = initiate_fn or _default_initiate_resumable
    st_code, resp_hdrs, resp_body = init_caller(YT_RESUMABLE_UPLOAD_URL, init_headers, body_bytes)
    if st_code in (401, 403):
        err_txt = resp_body.decode("utf-8", "ignore")[:400]
        if any(k in err_txt.lower() for k in ("insufficient", "scope", "unauthorized", "permission", "forbidden")):
            raise YouTubeUploadPermissionError(
                "У текущего OAuth-токена нет прав `youtube.upload` (он выдан только на чтение аналитики). "
                "Запусти 1 раз на сервере:\n"
                "/root/twidgest-bot/venv/bin/python /root/essayist-bot/scripts/youtube_oauth_setup.py --save"
            )
        raise YouTubeUploadError(f"YouTube API HTTP {st_code}: {err_txt}")
    if st_code not in (200, 201):
        raise YouTubeUploadError(f"YouTube init upload HTTP {st_code}: {resp_body.decode('utf-8', 'ignore')[:300]}")

    upload_url = resp_hdrs.get("location") or ""
    if not upload_url:
        raise YouTubeUploadError("YouTube не вернул заголовок Location для resumable upload")

    up_headers = {
        "Authorization": f"Bearer {access_token}",
        "Content-Type": "video/mp4",
        "Content-Length": str(file_size),
    }
    up_caller = upload_fn or _default_upload_binary
    up_code, up_body = up_caller(upload_url, up_headers, path)
    if up_code not in (200, 201):
        raise YouTubeUploadError(f"YouTube binary upload HTTP {up_code}: {up_body.decode('utf-8', 'ignore')[:300]}")

    try:
        doc = json.loads(up_body.decode("utf-8", "ignore"))
    except ValueError as exc:
        raise YouTubeUploadError(f"YouTube вернул не-JSON после загрузки: {exc}") from exc

    vid = str(doc.get("id") or "").strip()
    if not vid:
        raise YouTubeUploadError(f"YouTube не вернул video id: {list(doc.keys())}")
    snip_out = doc.get("snippet") if isinstance(doc.get("snippet"), dict) else {}
    stat_out = doc.get("status") if isinstance(doc.get("status"), dict) else {}
    actual_privacy = str(stat_out.get("privacyStatus") or eff_privacy)
    return {
        "ok": True,
        "video_id": vid,
        "url": f"https://www.youtube.com/shorts/{vid}",
        "studio_url": f"https://studio.youtube.com/video/{vid}/edit",
        "title": str(snip_out.get("title") or clean_title),
        "description": str(snip_out.get("description") or clean_desc),
        "privacy_status": actual_privacy,
        "locked_private_by_audit": (eff_privacy == "public" and actual_privacy == "private"),
    }
