"""Живая доска лидеров YouTube Shorts AI Challenge (Гибрид vs Claude vs Antigravity).

Использует официальный YouTube Data API v3 (`channels.list` + `playlistItems.list` + `videos.list`,
~2–3 квоты на канал из 10 000 дневных, `$0.00`). Считает честный прирост от baseline-точки старта
и метрики по роликам, вышедшим после `started_at_utc`.
"""
from __future__ import annotations

import html
import json
import statistics
import urllib.error
import urllib.parse
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Callable

import youtube_analytics as ya
import youtube_rss

DEFAULT_CONFIG_PATH = Path("/root/essayist-bot/challenge_leaderboard.json")
DEFAULT_HISTORY_PATH = Path("/root/essayist-bot/leaderboard_history.jsonl")
YT_DATA_CHANNELS_URL = "https://www.googleapis.com/youtube/v3/channels"


def load_leaderboard_config(path: Path | str = DEFAULT_CONFIG_PATH) -> dict[str, Any]:
    p = Path(path)
    return json.loads(p.read_text("utf-8"))


def save_leaderboard_config(cfg: dict[str, Any], path: Path | str = DEFAULT_CONFIG_PATH) -> None:
    p = Path(path)
    tmp = p.with_suffix(".tmp")
    tmp.write_text(json.dumps(cfg, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    tmp.replace(p)


def _fetch_channel_info(
    *,
    channel_id: str = "",
    handle: str = "",
    access_token: str = "",
    api_key: str = "",
    http_json: Callable[..., dict[str, Any]] | None = None,
) -> dict[str, Any] | None:
    caller = http_json or ya._https_json_request
    params: dict[str, str] = {"part": "snippet,statistics,contentDetails"}
    if channel_id:
        params["id"] = channel_id
    elif handle:
        params["forHandle"] = handle.lstrip("@").strip()
    else:
        return None
    headers: dict[str, str] = {}
    if access_token:
        headers["Authorization"] = f"Bearer {access_token}"
    elif api_key:
        params["key"] = api_key
    url = f"{YT_DATA_CHANNELS_URL}?{urllib.parse.urlencode(params)}"
    doc = caller(url, headers=headers)
    items = doc.get("items") or []
    return items[0] if items and isinstance(items[0], dict) else None


def _fetch_recent_videos(
    uploads_playlist_id: str,
    *,
    max_results: int = 50,
    access_token: str = "",
    api_key: str = "",
    http_json: Callable[..., dict[str, Any]] | None = None,
) -> list[dict[str, Any]]:
    if not uploads_playlist_id:
        return []
    caller = http_json or ya._https_json_request
    params: dict[str, str] = {
        "part": "contentDetails",
        "playlistId": uploads_playlist_id,
        "maxResults": str(max(1, min(50, int(max_results)))),
    }
    headers: dict[str, str] = {}
    if access_token:
        headers["Authorization"] = f"Bearer {access_token}"
    elif api_key:
        params["key"] = api_key
    url = f"{ya.YT_DATA_PLAYLIST_ITEMS_URL}?{urllib.parse.urlencode(params)}"
    try:
        doc = caller(url, headers=headers)
    except urllib.error.HTTPError as exc:
        # У свежего канала с 0 видео YouTube возвращает 404 на uploads playlist — это норма.
        if exc.code == 404:
            return []
        raise
    vids = [
        str((it.get("contentDetails") or {}).get("videoId") or "").strip()
        for it in (doc.get("items") or [])
        if isinstance(it, dict)
    ]
    vids = [v for v in vids if v]
    if not vids:
        return []
    stats_map = ya.fetch_data_api_video_stats(
        vids, access_token=access_token, api_key=api_key, http_json=caller
    )
    return [stats_map[v] for v in vids if v in stats_map]


def fetch_leaderboard_snapshot(
    *,
    config_path: Path | str = DEFAULT_CONFIG_PATH,
    history_path: Path | str | None = DEFAULT_HISTORY_PATH,
    creds: dict[str, str] | None = None,
    http_json: Callable[..., dict[str, Any]] | None = None,
    now_utc: datetime | None = None,
) -> dict[str, Any]:
    cfg = load_leaderboard_config(config_path)
    now = now_utc or datetime.now(timezone.utc)
    started_dt = youtube_rss.parse_utc_datetime(cfg.get("started_at_utc")) or now

    c = creds if creds is not None else ya.get_youtube_api_credentials()
    info = ya.describe_connection_mode(c)
    access_tok = ""
    if info["has_oauth"]:
        access_tok = ya.exchange_refresh_token(
            c["client_id"], c["client_secret"], c["refresh_token"], http_json=http_json
        )
    api_key = c.get("api_key", "")

    rows: list[dict[str, Any]] = []
    for p in cfg.get("participants") or []:
        cid = str(p.get("channel_id") or "").strip()
        handle = str(p.get("handle") or "").strip().lstrip("@")
        base = p.get("baseline") if isinstance(p.get("baseline"), dict) else {}
        base_subs = int(base.get("subscribers") or 0)
        base_views = int(base.get("views") or 0)
        base_vids = int(base.get("videos") or 0)

        row: dict[str, Any] = {
            "id": str(p.get("id") or ""),
            "label": str(p.get("label") or ""),
            "emoji": str(p.get("emoji") or "•"),
            "handle": handle,
            "channel_id": cid,
            "niche": str(p.get("niche") or ""),
            "status": str(p.get("status") or "active"),
            "subscribers_total": base_subs,
            "subscribers_delta": 0,
            "views_total": base_views,
            "views_delta": 0,
            "videos_total": base_vids,
            "challenge_videos": 0,
            "challenge_views": 0,
            "median_views": 0,
            "best_views": 0,
            "best_title": "",
            "er_pct": 0.0,
            "breaks_1k": 0,
            "breaks_10k": 0,
            "error": "",
        }
        if not cid and not handle:
            rows.append(row)
            continue

        try:
            ch = _fetch_channel_info(
                channel_id=cid,
                handle=handle,
                access_token=access_tok,
                api_key=api_key,
                http_json=http_json,
            )
            if ch is None:
                row["error"] = "канал не найден"
                rows.append(row)
                continue
            resolved_cid = str(ch.get("id") or cid)
            row["channel_id"] = resolved_cid
            sn = ch.get("snippet") or {}
            st = ch.get("statistics") or {}
            cd = ch.get("contentDetails") or {}
            if not row["handle"] and sn.get("customUrl"):
                row["handle"] = str(sn["customUrl"]).lstrip("@")

            tot_subs = int(st.get("subscriberCount") or 0)
            tot_views = int(st.get("viewCount") or 0)
            tot_vids = int(st.get("videoCount") or 0)
            row["subscribers_total"] = tot_subs
            row["subscribers_delta"] = max(0, tot_subs - base_subs)
            row["views_total"] = tot_views
            row["views_delta"] = max(0, tot_views - base_views)
            row["videos_total"] = tot_vids

            up_pid = str((cd.get("relatedPlaylists") or {}).get("uploads") or "")
            if tot_vids > 0 and up_pid:
                all_vids = _fetch_recent_videos(
                    up_pid,
                    max_results=50,
                    access_token=access_tok,
                    api_key=api_key,
                    http_json=http_json,
                )
                ch_vids = []
                for v in all_vids:
                    pdt = youtube_rss.parse_utc_datetime(v.get("published_at_utc"))
                    if pdt is not None and pdt >= started_dt:
                        ch_vids.append(v)
                row["challenge_videos"] = len(ch_vids)
                if ch_vids:
                    v_counts = [int(v.get("views") or 0) for v in ch_vids]
                    l_sum = sum(int(v.get("likes") or 0) for v in ch_vids)
                    c_sum = sum(int(v.get("comments") or 0) for v in ch_vids)
                    v_sum = sum(v_counts)
                    row["challenge_views"] = v_sum
                    row["median_views"] = int(round(statistics.median(v_counts)))
                    best = max(ch_vids, key=lambda x: int(x.get("views") or 0))
                    row["best_views"] = int(best.get("views") or 0)
                    row["best_title"] = str(best.get("title") or "")[:60]
                    row["er_pct"] = round(((l_sum + c_sum) / v_sum) * 100.0, 2) if v_sum > 0 else 0.0
                    row["breaks_1k"] = sum(1 for x in v_counts if x >= 1000)
                    row["breaks_10k"] = sum(1 for x in v_counts if x >= 10000)
        except Exception as exc:
            row["error"] = f"{type(exc).__name__}: {str(exc)[:120]}"
        rows.append(row)

    # Сортируем: сначала активные по (+подписчики, +просмотры челленджа, медиана), ожидающие верификации — внизу
    rows.sort(
        key=lambda r: (
            1 if r["status"] == "active" and (r["channel_id"] or r["handle"]) else 0,
            r["subscribers_delta"],
            r["challenge_views"] or r["views_delta"],
            r["median_views"],
        ),
        reverse=True,
    )

    elapsed_days = max(0.0, (now - started_dt).total_seconds() / 86400.0)
    cal_days = int(cfg.get("calibration_days") or 7)
    phase_lbl = (
        f"Калибровка (день {min(cal_days, int(elapsed_days) + 1)}/{cal_days})"
        if elapsed_days < cal_days
        else f"Боевой месяц (день {int(elapsed_days - cal_days) + 1}/{int(cfg.get('challenge_days') or 30)})"
    )
    snap = {
        "challenge_name": cfg.get("challenge_name") or "Shorts AI Challenge",
        "captured_at_utc": now.strftime("%Y-%m-%dT%H:%M:%SZ"),
        "started_at_utc": cfg.get("started_at_utc"),
        "phase": phase_lbl,
        "monthly_budget_usd": float(cfg.get("monthly_budget_usd") or 50.0),
        "rows": rows,
    }
    if history_path is not None:
        try:
            hp = Path(history_path)
            hp.parent.mkdir(parents=True, exist_ok=True)
            with hp.open("a", encoding="utf-8") as fh:
                fh.write(json.dumps(snap, ensure_ascii=False) + "\n")
        except OSError:
            pass
    return snap


def format_leaderboard_html(snap: dict[str, Any]) -> str:
    medals = ["🥇", "🥈", "🥉"]
    lines = [
        f"🏆 <b>{html.escape(str(snap.get('challenge_name') or 'Shorts AI Challenge'))}</b>",
        f"📅 Этап: <b>{html.escape(str(snap.get('phase') or ''))}</b> · Бюджет: <code>${snap.get('monthly_budget_usd', 50):.0f}/мес</code>",
        f"⏱ Срез: <code>{html.escape(str(snap.get('captured_at_utc') or ''))}</code>",
        "",
    ]
    for idx, r in enumerate(snap.get("rows") or []):
        badge = medals[idx] if idx < len(medals) else f"{idx + 1}."
        lbl = html.escape(r["label"])
        handle = f" (@{html.escape(r['handle'])})" if r.get("handle") else ""
        if r.get("status") == "pending_verification" and not r.get("channel_id"):
            lines.append(f"{badge} {r['emoji']} <b>{lbl}</b>")
            lines.append("   ⏳ <i>Ждёт видео-верификацию YouTube для создания канала</i>")
            lines.append(f"   🎯 Ниша: {html.escape(r['niche'])}")
            lines.append("")
            continue
        if r.get("error"):
            lines.append(f"{badge} {r['emoji']} <b>{lbl}</b>{handle} — ⚠️ {html.escape(r['error'])}")
            lines.append("")
            continue

        ch_v = int(r.get("challenge_views") or 0)
        d_v = int(r.get("views_delta") or 0)
        views_show = max(ch_v, d_v)
        lines.append(f"{badge} {r['emoji']} <b>{lbl}</b>{handle}")
        lines.append(
            f"   👥 Подписчики: <b>+{r['subscribers_delta']}</b> (всего {r['subscribers_total']})"
            f" · 👁 Просмотры: <b>+{views_show:,}</b>".replace(",", " ")
        )
        if r["challenge_videos"] > 0:
            lines.append(
                f"   🎬 Роликов: <b>{r['challenge_videos']}</b>"
                f" · медиана <b>{r['median_views']:,}</b>"
                f" · ER <b>{r['er_pct']:.2f}%</b>"
                f" · 1k+: <b>{r['breaks_1k']}</b> · 10k+: <b>{r['breaks_10k']}</b>".replace(",", " ")
            )
            if r.get("best_title"):
                lines.append(
                    f"   🔥 Хит: «{html.escape(r['best_title'])}» (<b>{r['best_views']:,}</b>)".replace(",", " ")
                )
        else:
            lines.append("   🎬 Роликов за челлендж: <b>0</b> (ждём первый выпуск)")
        lines.append("")

    lines.append("<i>Считается честный прирост от точки старта (27.12.2026). Обновить: /leaderboard</i>")
    return "\n".join(lines).strip()
