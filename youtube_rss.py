"""Лёгкий $0-коллектор публичных метрик YouTube-канала через стандартный Atom/RSS фид.

URL фида: `https://www.youtube.com/feeds/videos.xml?channel_id=<UC...>` (без API-ключей и квот).
Извлекает `video_id`, `title`, `url`, `published_at_utc`, `views` (`media:statistics`)
и `likes` (`media:starRating/@count`), чтобы сохранять динамику на отметках 6ч / 24ч / 48ч / 7д.
"""
from __future__ import annotations

import os
import re
import ssl
import urllib.parse
import urllib.request
import xml.etree.ElementTree as ET
from datetime import datetime, timezone
from typing import Any, Callable

YOUTUBE_FEED_URL_TEMPLATE = "https://www.youtube.com/feeds/videos.xml?channel_id={channel_id}"
USER_AGENT = "Mozilla/5.0 (X11; Linux x86_64) EssayistYouTubeRSS/1.0"
MAX_FEED_BYTES = 2 * 1024 * 1024

_YT_VIDEO_ID_RE = re.compile(r"^[A-Za-z0-9_-]{11}$")
_YT_CHANNEL_ID_RE = re.compile(r"\b(UC[A-Za-z0-9_-]{20,30})\b")
_YT_URL_VID_RE = re.compile(
    r"(?:youtube\.com/(?:shorts/|watch\?(?:[^#\s]*&)?v=|embed/|v/)|youtu\.be/)([A-Za-z0-9_-]{11})(?:[?&#/\s]|$)",
    re.I,
)

# Непересекающиеся окна фиксации контрольных точек (checkpoint, target_h, min_age_h, max_age_h)
YOUTUBE_CHECKPOINT_WINDOWS: tuple[tuple[str, float, float, float], ...] = (
    ("6h", 6.0, 5.0, 18.0),
    ("24h", 24.0, 20.0, 40.0),
    ("48h", 48.0, 42.0, 84.0),
    ("7d", 168.0, 144.0, 336.0),
)

_ATOM_NS = "{http://www.w3.org/2005/Atom}"
_YT_NS = "{http://www.youtube.com/xml/schemas/2015}"
_MEDIA_NS = "{http://search.yahoo.com/mrss/}"


def normalize_utc_iso(raw_ts: str | datetime | None) -> str:
    """Нормализует дату/время к каноническому UTC ISO-8601 (`YYYY-MM-DDTHH:MM:SSZ`)."""
    if raw_ts is None:
        return ""
    if isinstance(raw_ts, datetime):
        dt = raw_ts
    else:
        s = str(raw_ts).strip()
        if not s:
            return ""
        if s.endswith("Z"):
            s = s[:-1] + "+00:00"
        try:
            dt = datetime.fromisoformat(s)
        except ValueError:
            return ""
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    else:
        dt = dt.astimezone(timezone.utc)
    return dt.strftime("%Y-%m-%dT%H:%M:%SZ")


def parse_utc_datetime(raw_ts: str | datetime | None) -> datetime | None:
    if isinstance(raw_ts, datetime):
        return raw_ts.astimezone(timezone.utc) if raw_ts.tzinfo else raw_ts.replace(tzinfo=timezone.utc)
    iso = normalize_utc_iso(raw_ts)
    if not iso:
        return None
    return datetime.strptime(iso, "%Y-%m-%dT%H:%M:%SZ").replace(tzinfo=timezone.utc)


def extract_youtube_video_id(url_or_id: str | None) -> str:
    """Извлекает 11-символьный `video_id` из ссылки Shorts/Watch/youtu.be либо голого ID."""
    s = str(url_or_id or "").strip()
    if not s:
        return ""
    if _YT_VIDEO_ID_RE.match(s):
        return s
    m = _YT_URL_VID_RE.search(s)
    if m:
        return m.group(1)
    try:
        parsed = urllib.parse.urlparse(s)
        qs = urllib.parse.parse_qs(parsed.query)
        v_cand = (qs.get("v") or [""])[0].strip()
        if _YT_VIDEO_ID_RE.match(v_cand):
            return v_cand
    except Exception:
        pass
    return ""


def extract_youtube_channel_id(raw: str | None) -> str:
    """Извлекает `UC...` идентификатор YouTube-канала из строки или URL `/channel/UC...`."""
    s = str(raw or "").strip()
    if not s:
        return ""
    m = _YT_CHANNEL_ID_RE.search(s)
    return m.group(1) if m else ""


def resolve_configured_youtube_channel_id(explicit: str | None = None, saved_setting: str | None = None) -> str:
    for cand in (
        explicit,
        saved_setting,
        os.environ.get("YOUTUBE_CHANNEL_ID"),
        os.environ.get("KELBIC_YOUTUBE_CHANNEL_ID"),
    ):
        cid = extract_youtube_channel_id(cand)
        if cid:
            return cid
    return ""


def select_due_checkpoint(age_hours: float, existing_checkpoints: set[str]) -> str | None:
    """Возвращает код контрольной точки (`6h`, `24h`, `48h`, `7d`), если возраст ролика попал в её окно."""
    if age_hours < 0:
        return None
    for code, _target_h, lo_h, hi_h in YOUTUBE_CHECKPOINT_WINDOWS:
        if code not in existing_checkpoints and lo_h <= age_hours <= hi_h:
            return code
    return None


def _safe_int(val: Any) -> int:
    try:
        s = str(val or "").strip()
        return max(0, int(s)) if s else 0
    except (TypeError, ValueError):
        return 0


def parse_youtube_feed_xml(xml_data: bytes | str) -> dict[str, Any]:
    """Парсит стандартный Atom XML фида YouTube (`feeds/videos.xml?channel_id=...`)."""
    raw_bytes = xml_data.encode("utf-8") if isinstance(xml_data, str) else bytes(xml_data or b"")
    if not raw_bytes.strip():
        raise ValueError("Empty YouTube RSS XML payload")
    if len(raw_bytes) > MAX_FEED_BYTES:
        raise ValueError(f"YouTube RSS XML exceeds {MAX_FEED_BYTES} bytes")
    # Защита от DOCTYPE / внешних сущностей
    head_ascii = raw_bytes[:1024].decode("utf-8", errors="ignore").upper()
    if "<!DOCTYPE" in head_ascii or "<!ENTITY" in head_ascii:
        raise ValueError("XML DOCTYPE/ENTITY declarations are forbidden")

    root = ET.fromstring(raw_bytes)
    ch_id = (root.findtext(f"{_YT_NS}channelId") or "").strip()
    ch_title = (root.findtext(f"{_ATOM_NS}title") or root.findtext("title") or "").strip()

    entries: list[dict[str, Any]] = []
    for entry in root.findall(f"{_ATOM_NS}entry") or root.findall("entry"):
        vid = (entry.findtext(f"{_YT_NS}videoId") or "").strip()
        entry_ch = (entry.findtext(f"{_YT_NS}channelId") or ch_id).strip()
        title = (entry.findtext(f"{_ATOM_NS}title") or entry.findtext("title") or "").strip()
        link_url = ""
        for lnk in entry.findall(f"{_ATOM_NS}link") or entry.findall("link"):
            href = str(lnk.attrib.get("href") or "").strip()
            rel = str(lnk.attrib.get("rel") or "alternate").strip().lower()
            if href and rel == "alternate":
                link_url = href
                break
            if href and not link_url:
                link_url = href
        if not vid:
            raw_id = (entry.findtext(f"{_ATOM_NS}id") or entry.findtext("id") or "").strip()
            if raw_id.startswith("yt:video:"):
                vid = extract_youtube_video_id(raw_id.split("yt:video:", 1)[1])
            if not vid and link_url:
                vid = extract_youtube_video_id(link_url)
        if not vid:
            continue
        if not link_url:
            link_url = f"https://www.youtube.com/shorts/{vid}"

        pub_utc = normalize_utc_iso(entry.findtext(f"{_ATOM_NS}published") or entry.findtext("published"))
        upd_utc = normalize_utc_iso(entry.findtext(f"{_ATOM_NS}updated") or entry.findtext("updated"))

        views = 0
        likes = 0
        description = ""
        mgroup = entry.find(f"{_MEDIA_NS}group")
        if mgroup is not None:
            if not title:
                title = (mgroup.findtext(f"{_MEDIA_NS}title") or "").strip()
            description = (mgroup.findtext(f"{_MEDIA_NS}description") or "").strip()
            comm = mgroup.find(f"{_MEDIA_NS}community")
            if comm is not None:
                stats_el = comm.find(f"{_MEDIA_NS}statistics")
                if stats_el is not None:
                    views = _safe_int(stats_el.attrib.get("views"))
                stars_el = comm.find(f"{_MEDIA_NS}starRating")
                if stars_el is not None:
                    likes = _safe_int(stars_el.attrib.get("count"))
        yt_stats = entry.find(f"{_YT_NS}statistics")
        if yt_stats is not None and views == 0:
            views = _safe_int(yt_stats.attrib.get("viewCount") or yt_stats.attrib.get("views"))

        entries.append(
            {
                "video_id": vid,
                "channel_id": entry_ch or ch_id,
                "title": title[:200],
                "description": description[:800],
                "url": link_url[:400],
                "published_at_utc": pub_utc,
                "updated_at_utc": upd_utc,
                "views": views,
                "likes": likes,
            }
        )
    return {
        "channel_id": ch_id,
        "channel_title": ch_title,
        "entries": entries,
    }


def _default_https_get(url: str, timeout_s: float = 12.0) -> bytes:
    parsed = urllib.parse.urlparse(url)
    if parsed.scheme != "https" or parsed.hostname not in ("www.youtube.com", "youtube.com"):
        raise ValueError(f"Disallowed YouTube RSS URL: {url!r}")
    req = urllib.request.Request(
        url,
        headers={
            "User-Agent": USER_AGENT,
            "Accept": "application/atom+xml, application/xml, text/xml;q=0.9, */*;q=0.1",
            "Accept-Encoding": "identity",
        },
        method="GET",
    )
    ctx = ssl.create_default_context()
    with urllib.request.urlopen(req, timeout=timeout_s, context=ctx) as resp:
        data = resp.read(MAX_FEED_BYTES + 1)
    if len(data) > MAX_FEED_BYTES:
        raise ValueError(f"YouTube RSS response exceeded {MAX_FEED_BYTES} bytes")
    return data


def fetch_youtube_channel_feed(
    channel_id: str,
    *,
    http_get: Callable[[str, float], bytes] | None = None,
    timeout_s: float = 12.0,
) -> dict[str, Any]:
    """Загружает и парсит публичный YouTube RSS фид канала ($0.00, без API-ключей)."""
    if os.environ.get("PYTEST_CURRENT_TEST") and http_get is None:
        raise RuntimeError("Live YouTube RSS network fetch is blocked inside pytest without http_get mock")
    cid = extract_youtube_channel_id(channel_id)
    if not cid:
        raise ValueError(f"Invalid YouTube channel_id={channel_id!r} (expected UC...)")
    feed_url = YOUTUBE_FEED_URL_TEMPLATE.format(channel_id=cid)
    getter = http_get or _default_https_get
    raw_xml = getter(feed_url, timeout_s)
    parsed = parse_youtube_feed_xml(raw_xml)
    if not parsed.get("channel_id"):
        parsed["channel_id"] = cid
    parsed["feed_url"] = feed_url
    return parsed
