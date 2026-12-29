"""Коннектор YouTube Data API v3 + YouTube Analytics API v2 (OAuth2 Refresh Token / API Key).

Работает поверх бесплатного RSS-трекера:
1. Без ключей (`RSS $0`): бот уже собирает `views` и `likes` на точках `6h / 24h / 48h / 7d`.
2. С `YOUTUBE_API_KEY` (Data API v3, 1 квота на 50 роликов): добирает `commentCount`, точный `duration_s`
   и статистику старых роликов за пределами 15 элементов RSS.
3. С `YOUTUBE_OAUTH_CLIENT_ID` + `YOUTUBE_OAUTH_CLIENT_SECRET` + `YOUTUBE_OAUTH_REFRESH_TOKEN`
   (YouTube Analytics API v2, read-only): добирает главные сигналы алгоритма Shorts:
   - `hold_3s_pct` (`engagedViews / views * 100` — доля не смахнувших ролик зрителей),
   - `avg_view_pct` (`averageViewPercentage` — средний % досмотра),
   - `avg_view_duration_s` (`averageViewDuration`),
   - `comments`, `shares`, `subs_gained`, `subs_lost`.
"""
from __future__ import annotations

import json
import os
import re
import ssl
import urllib.parse
import urllib.request
from datetime import datetime, timedelta, timezone
from typing import Any, Callable

OAUTH_TOKEN_URL = "https://oauth2.googleapis.com/token"
YT_DATA_VIDEOS_URL = "https://www.googleapis.com/youtube/v3/videos"
YT_DATA_PLAYLIST_ITEMS_URL = "https://www.googleapis.com/youtube/v3/playlistItems"
YT_ANALYTICS_REPORTS_URL = "https://youtubeanalytics.googleapis.com/v2/reports"
MAX_API_BYTES = 2 * 1024 * 1024

_ISO_DUR_RE = re.compile(r"^PT(?:(\d+)H)?(?:(\d+)M)?(?:(\d+)S)?$", re.I)


def parse_iso8601_duration_sec(raw: str | None) -> int:
    m = _ISO_DUR_RE.match(str(raw or "").strip())
    if not m:
        return 0
    h = int(m.group(1) or 0)
    mn = int(m.group(2) or 0)
    s = int(m.group(3) or 0)
    return h * 3600 + mn * 60 + s


def get_youtube_api_credentials(env_file: str | None = None) -> dict[str, str]:
    file_vars: dict[str, str] = {}
    ef = env_file or os.environ.get("VIDEO_ENV_FILE", "/etc/essayist-video.env")
    if ef and os.path.isfile(ef) and not os.environ.get("PYTEST_CURRENT_TEST"):
        try:
            with open(ef, encoding="utf-8") as fh:
                for raw_ln in fh:
                    ln = raw_ln.strip()
                    if not ln or ln.startswith("#") or "=" not in ln:
                        continue
                    k, v = ln.split("=", 1)
                    file_vars[k.strip()] = v.strip().strip("'\"")
        except OSError:
            pass

    def _pick(key: str) -> str:
        return (os.environ.get(key) or file_vars.get(key) or "").strip()

    return {
        "api_key": _pick("YOUTUBE_API_KEY"),
        "client_id": _pick("YOUTUBE_OAUTH_CLIENT_ID"),
        "client_secret": _pick("YOUTUBE_OAUTH_CLIENT_SECRET"),
        "refresh_token": _pick("YOUTUBE_OAUTH_REFRESH_TOKEN"),
    }


def describe_connection_mode(creds: dict[str, str] | None = None) -> dict[str, Any]:
    c = creds if creds is not None else get_youtube_api_credentials()
    has_oauth = bool(c.get("client_id") and c.get("client_secret") and c.get("refresh_token"))
    has_key = bool(c.get("api_key"))
    if has_oauth:
        mode = "oauth_analytics"
        label = "YouTube Analytics API v2 + Data API v3 (OAuth2: удержание, свайпы, комменты, подписки)"
    elif has_key:
        mode = "data_api_key"
        label = "YouTube Data API v3 + RSS (просмотры, лайки, комменты, длительность)"
    else:
        mode = "rss_public"
        label = "Публичный YouTube RSS ($0, без ключей: просмотры и лайки 6ч/24ч/48ч/7д)"
    return {
        "mode": mode,
        "has_oauth": has_oauth,
        "has_api_key": has_key,
        "label": label,
    }


def _https_json_request(
    url: str,
    *,
    method: str = "GET",
    headers: dict[str, str] | None = None,
    form_body: dict[str, str] | None = None,
    timeout_s: float = 15.0,
) -> dict[str, Any]:
    if os.environ.get("PYTEST_CURRENT_TEST"):
        raise RuntimeError("Live YouTube API network call is blocked inside pytest")
    parsed = urllib.parse.urlparse(url)
    if parsed.scheme != "https" or parsed.hostname not in (
        "oauth2.googleapis.com",
        "www.googleapis.com",
        "youtubeanalytics.googleapis.com",
    ):
        raise ValueError(f"Disallowed Google API host: {url!r}")
    data_bytes = urllib.parse.urlencode(form_body).encode("utf-8") if form_body is not None else None
    req_headers = {"Accept": "application/json", "User-Agent": "EssayistYouTubeAnalytics/1.0"}
    if form_body is not None:
        req_headers["Content-Type"] = "application/x-www-form-urlencoded"
    if headers:
        req_headers.update(headers)
    req = urllib.request.Request(url, data=data_bytes, headers=req_headers, method=method)
    ctx = ssl.create_default_context()
    with urllib.request.urlopen(req, timeout=timeout_s, context=ctx) as resp:
        raw = resp.read(MAX_API_BYTES + 1)
    if len(raw) > MAX_API_BYTES:
        raise ValueError("Google API response exceeded size limit")
    doc = json.loads(raw.decode("utf-8"))
    return doc if isinstance(doc, dict) else {}


def exchange_refresh_token(
    client_id: str,
    client_secret: str,
    refresh_token: str,
    *,
    http_json: Callable[..., dict[str, Any]] | None = None,
) -> str:
    caller = http_json or _https_json_request
    doc = caller(
        OAUTH_TOKEN_URL,
        method="POST",
        form_body={
            "client_id": client_id,
            "client_secret": client_secret,
            "refresh_token": refresh_token,
            "grant_type": "refresh_token",
        },
    )
    tok = str(doc.get("access_token") or "").strip()
    if not tok:
        raise RuntimeError(f"OAuth2 token refresh returned no access_token: {list(doc.keys())}")
    return tok


def fetch_data_api_video_stats(
    video_ids: list[str],
    *,
    access_token: str = "",
    api_key: str = "",
    http_json: Callable[..., dict[str, Any]] | None = None,
) -> dict[str, dict[str, Any]]:
    """Запрашивает `videos.list(part=snippet,contentDetails,statistics)` батчами до 50 ID (1 единица квоты)."""
    clean_ids = [str(v).strip() for v in video_ids if re.fullmatch(r"[A-Za-z0-9_-]{11}", str(v or "").strip())]
    if not clean_ids or (not access_token and not api_key):
        return {}
    caller = http_json or _https_json_request
    out: dict[str, dict[str, Any]] = {}
    for start in range(0, len(clean_ids), 50):
        batch = clean_ids[start : start + 50]
        params = {
            "part": "snippet,contentDetails,statistics",
            "id": ",".join(batch),
        }
        headers: dict[str, str] = {}
        if access_token:
            headers["Authorization"] = f"Bearer {access_token}"
        elif api_key:
            params["key"] = api_key
        url = f"{YT_DATA_VIDEOS_URL}?{urllib.parse.urlencode(params)}"
        doc = caller(url, headers=headers)
        for item in doc.get("items") or []:
            if not isinstance(item, dict):
                continue
            vid = str(item.get("id") or "").strip()
            if not vid:
                continue
            snip = item.get("snippet") if isinstance(item.get("snippet"), dict) else {}
            cdet = item.get("contentDetails") if isinstance(item.get("contentDetails"), dict) else {}
            st = item.get("statistics") if isinstance(item.get("statistics"), dict) else {}
            out[vid] = {
                "video_id": vid,
                "title": str(snip.get("title") or "")[:200],
                "description": str(snip.get("description") or "")[:800],
                "published_at_utc": str(snip.get("publishedAt") or ""),
                "duration_s": parse_iso8601_duration_sec(cdet.get("duration")),
                "views": int(st.get("viewCount") or 0),
                "likes": int(st.get("likeCount") or 0),
                "comments": int(st.get("commentCount") or 0),
            }
    return out


def fetch_analytics_api_retention(
    video_ids: list[str],
    *,
    access_token: str,
    start_date: str | None = None,
    end_date: str | None = None,
    http_json: Callable[..., dict[str, Any]] | None = None,
) -> dict[str, dict[str, Any]]:
    """Запрашивает глубокие метрики удержания Shorts из YouTube Analytics API v2 (`ids=channel==MINE`)."""
    clean_ids = [str(v).strip() for v in video_ids if re.fullmatch(r"[A-Za-z0-9_-]{11}", str(v or "").strip())]
    if not clean_ids or not access_token:
        return {}
    caller = http_json or _https_json_request
    now_utc = datetime.now(timezone.utc).date()
    s_date = start_date or (now_utc - timedelta(days=180)).isoformat()
    e_date = end_date or now_utc.isoformat()
    out: dict[str, dict[str, Any]] = {}

    for start in range(0, len(clean_ids), 40):
        batch = clean_ids[start : start + 40]
        params = {
            "ids": "channel==MINE",
            "startDate": s_date,
            "endDate": e_date,
            "dimensions": "video",
            "metrics": "views,engagedViews,likes,comments,shares,subscribersGained,subscribersLost,averageViewDuration,averageViewPercentage",
            "filters": f"video=={','.join(batch)}",
        }
        url = f"{YT_ANALYTICS_REPORTS_URL}?{urllib.parse.urlencode(params)}"
        doc = caller(url, headers={"Authorization": f"Bearer {access_token}"})
        col_headers = [str(h.get("name") or "") for h in (doc.get("columnHeaders") or []) if isinstance(h, dict)]
        for row in doc.get("rows") or []:
            if not isinstance(row, list) or len(row) != len(col_headers):
                continue
            rec = dict(zip(col_headers, row))
            vid = str(rec.get("video") or "").strip()
            if not vid:
                continue
            views = max(0, int(rec.get("views") or 0))
            engaged = max(0, int(rec.get("engagedViews") or 0))
            # Для Shorts `engagedViews / views` отражает долю зрителей, оставшихся смотреть, а не смахнувших в первые секунды
            hold_pct = round(min(100.0, (engaged / views) * 100.0), 1) if views > 0 and engaged > 0 else None
            avg_pct_raw = rec.get("averageViewPercentage")
            avg_pct = round(float(avg_pct_raw), 1) if avg_pct_raw is not None and float(avg_pct_raw) > 0 else None
            avg_dur_raw = rec.get("averageViewDuration")
            avg_dur = round(float(avg_dur_raw), 1) if avg_dur_raw is not None and float(avg_dur_raw) > 0 else None
            subs_net = int(rec.get("subscribersGained") or 0) - int(rec.get("subscribersLost") or 0)
            out[vid] = {
                "video_id": vid,
                "views": views,
                "engaged_views": engaged,
                "likes": max(0, int(rec.get("likes") or 0)),
                "comments": max(0, int(rec.get("comments") or 0)),
                "shares": max(0, int(rec.get("shares") or 0)),
                "subs_net": subs_net,
                "hold_3s_pct": hold_pct,
                "avg_view_pct": avg_pct,
                "avg_view_duration_s": avg_dur,
            }
    return out


def fetch_optional_api_enrichment(
    video_ids: list[str],
    *,
    creds: dict[str, str] | None = None,
    http_json: Callable[..., dict[str, Any]] | None = None,
) -> dict[str, dict[str, Any]]:
    """Обогащает список `video_id` данными YouTube Data API v3 и/или YouTube Analytics API v2, если заданы ключи."""
    c = creds if creds is not None else get_youtube_api_credentials()
    info = describe_connection_mode(c)
    if info["mode"] == "rss_public" or not video_ids:
        return {}
    access_tok = ""
    if info["has_oauth"]:
        access_tok = exchange_refresh_token(
            c["client_id"], c["client_secret"], c["refresh_token"], http_json=http_json
        )
    data_map = fetch_data_api_video_stats(
        video_ids, access_token=access_tok, api_key=c.get("api_key", ""), http_json=http_json
    )
    analytics_map = (
        fetch_analytics_api_retention(video_ids, access_token=access_tok, http_json=http_json)
        if access_tok
        else {}
    )
    merged: dict[str, dict[str, Any]] = {}
    for vid in set(data_map) | set(analytics_map):
        d = dict(data_map.get(vid) or {})
        a = dict(analytics_map.get(vid) or {})
        # В Analytics API просмотры агрегируются с задержкой ~24–48ч, поэтому для свежих счётчиков берём максимум с Data API
        best_views = max(int(d.get("views") or 0), int(a.get("views") or 0))
        best_likes = max(int(d.get("likes") or 0), int(a.get("likes") or 0))
        best_comments = max(int(d.get("comments") or 0), int(a.get("comments") or 0))
        merged[vid] = {
            **d,
            **a,
            "views": best_views,
            "likes": best_likes,
            "comments": best_comments,
        }
    return merged


def fetch_channel_uploads_via_data_api(
    channel_id: str,
    *,
    max_results: int = 25,
    creds: dict[str, str] | None = None,
    http_json: Callable[..., dict[str, Any]] | None = None,
) -> tuple[dict[str, Any], dict[str, dict[str, Any]]]:
    """Читает список последних роликов канала через YouTube Data API v3 (`playlistItems` `UU...` + `videos.list`)
    плюс удержание из Analytics API v2 за один обмен OAuth-токена.

    Полностью избавляет сборщик от частых `HTTP 503` на публичном Atom RSS и видит до 25+ роликов вместо 15.
    """
    cid = str(channel_id or "").strip()
    if not cid.startswith("UC") or len(cid) < 10:
        raise ValueError(f"Invalid YouTube channel_id={channel_id!r} (expected UC...)")
    c = creds if creds is not None else get_youtube_api_credentials()
    info = describe_connection_mode(c)
    if info["mode"] == "rss_public":
        raise RuntimeError("YouTube Data API credentials are not configured")

    caller = http_json or _https_json_request
    access_tok = ""
    if info["has_oauth"]:
        access_tok = exchange_refresh_token(
            c["client_id"], c["client_secret"], c["refresh_token"], http_json=caller
        )
    uploads_pid = "UU" + cid[2:]
    params: dict[str, str] = {
        "part": "snippet,contentDetails,status",
        "playlistId": uploads_pid,
        "maxResults": str(max(1, min(50, int(max_results)))),
    }
    headers: dict[str, str] = {}
    if access_tok:
        headers["Authorization"] = f"Bearer {access_tok}"
    else:
        params["key"] = c.get("api_key", "")
    url = f"{YT_DATA_PLAYLIST_ITEMS_URL}?{urllib.parse.urlencode(params)}"
    doc = caller(url, headers=headers)

    vids: list[str] = []
    ch_title = ""
    raw_meta: dict[str, dict[str, str]] = {}
    for item in doc.get("items") or []:
        if not isinstance(item, dict):
            continue
        snip = item.get("snippet") if isinstance(item.get("snippet"), dict) else {}
        cdet = item.get("contentDetails") if isinstance(item.get("contentDetails"), dict) else {}
        stat = item.get("status") if isinstance(item.get("status"), dict) else {}
        if str(stat.get("privacyStatus") or "").strip().lower() == "private":
            continue
        rid = snip.get("resourceId") if isinstance(snip.get("resourceId"), dict) else {}
        vid = str(cdet.get("videoId") or rid.get("videoId") or "").strip()
        if not re.fullmatch(r"[A-Za-z0-9_-]{11}", vid) or vid in raw_meta:
            continue
        if not ch_title and snip.get("channelTitle"):
            ch_title = str(snip.get("channelTitle") or "").strip()
        raw_meta[vid] = {
            "title": str(snip.get("title") or "")[:200],
            "description": str(snip.get("description") or "")[:800],
            "published_at_utc": str(cdet.get("videoPublishedAt") or snip.get("publishedAt") or ""),
        }
        vids.append(vid)

    data_map = fetch_data_api_video_stats(
        vids, access_token=access_tok, api_key=c.get("api_key", ""), http_json=caller
    )
    analytics_map = (
        fetch_analytics_api_retention(vids, access_token=access_tok, http_json=caller)
        if access_tok
        else {}
    )

    entries: list[dict[str, Any]] = []
    enrichment: dict[str, dict[str, Any]] = {}
    for vid in vids:
        d = dict(data_map.get(vid) or {})
        a = dict(analytics_map.get(vid) or {})
        rm = raw_meta.get(vid) or {}
        best_views = max(int(d.get("views") or 0), int(a.get("views") or 0))
        best_likes = max(int(d.get("likes") or 0), int(a.get("likes") or 0))
        best_comments = max(int(d.get("comments") or 0), int(a.get("comments") or 0))
        pub_utc = str(d.get("published_at_utc") or rm.get("published_at_utc") or "")
        title = str(d.get("title") or rm.get("title") or "")[:200]
        desc = str(d.get("description") or rm.get("description") or "")[:800]
        entries.append(
            {
                "video_id": vid,
                "channel_id": cid,
                "title": title,
                "description": desc,
                "url": f"https://www.youtube.com/shorts/{vid}",
                "published_at_utc": pub_utc,
                "updated_at_utc": pub_utc,
                "views": best_views,
                "likes": best_likes,
            }
        )
        enrichment[vid] = {
            **d,
            **a,
            "video_id": vid,
            "title": title,
            "description": desc,
            "published_at_utc": pub_utc,
            "views": best_views,
            "likes": best_likes,
            "comments": best_comments,
        }
    feed = {
        "channel_id": cid,
        "channel_title": ch_title,
        "entries": entries,
        "source": "data_api",
    }
    return feed, enrichment
