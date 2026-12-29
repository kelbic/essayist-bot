"""Живая доска лидеров YouTube Shorts AI Challenge (Гибрид vs Claude vs Antigravity).

Использует официальный YouTube Data API v3 (`channels.list` + `playlistItems.list` + `videos.list`,
~2–3 квоты на канал из 10 000 дневных, `$0.00`).
- В фазе калибровки (`now < challenge_start_utc`) считает прирост с `started_at_utc` (27.12).
- При наступлении `challenge_start_utc` (`03.01 00:00 МСК` = `2027-01-02T21:00:00Z`) автоматически
  фиксирует чистый 30-дневный срез `challenge_baseline` для всех участников и далее считает
  основной зачёт строго за окно `[challenge_start_utc, challenge_end_utc]`, сохраняя общий счёт с 27.12 справочно.
- Расстановка мест: честный комбинированный ранг по обеим главным метрикам (прирост подписчиков + просмотры;
  тай-брейкер — медиана ролика, затем суммарные просмотры), плюс явная строка лидеров по каждой метрике.
"""
from __future__ import annotations

import html
import json
import statistics
import urllib.error
import urllib.parse
from datetime import datetime, timedelta, timezone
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
    since_utc: datetime | None = None,
    max_pages: int = 8,
    access_token: str = "",
    api_key: str = "",
    http_json: Callable[..., dict[str, Any]] | None = None,
) -> list[dict[str, Any]]:
    """Листает uploads-плейлист по `nextPageToken` до `since_utc` (поддерживает >50 роликов за челлендж)."""
    if not uploads_playlist_id:
        return []
    caller = http_json or ya._https_json_request
    headers: dict[str, str] = {}
    if access_token:
        headers["Authorization"] = f"Bearer {access_token}"

    vids: list[str] = []
    seen: set[str] = set()
    page_token = ""
    for _page in range(max(1, int(max_pages))):
        params: dict[str, str] = {
            "part": "contentDetails",
            "playlistId": uploads_playlist_id,
            "maxResults": "50",
        }
        if page_token:
            params["pageToken"] = page_token
        if not access_token and api_key:
            params["key"] = api_key
        url = f"{ya.YT_DATA_PLAYLIST_ITEMS_URL}?{urllib.parse.urlencode(params)}"
        try:
            doc = caller(url, headers=headers)
        except urllib.error.HTTPError as exc:
            if exc.code == 404:
                break
            raise

        items = doc.get("items") or []
        reached_before_since = False
        for it in items:
            if not isinstance(it, dict):
                continue
            cd = it.get("contentDetails") or {}
            vid = str(cd.get("videoId") or "").strip()
            pub_raw = cd.get("videoPublishedAt")
            if since_utc is not None and pub_raw:
                pdt = youtube_rss.parse_utc_datetime(pub_raw)
                if pdt is not None and pdt < since_utc:
                    reached_before_since = True
                    continue
            if vid and vid not in seen:
                seen.add(vid)
                vids.append(vid)

        page_token = str(doc.get("nextPageToken") or "").strip()
        if not page_token or reached_before_since:
            break

    if not vids:
        return []
    stats_map = ya.fetch_data_api_video_stats(
        vids, access_token=access_token, api_key=api_key, http_json=caller
    )
    return [stats_map[v] for v in vids if v in stats_map]


def _dense_ranks(values: list[int]) -> list[int]:
    """Возвращает 1-based олимпийские ранги (при равенстве — одинаковый ранг, например [1, 1, 3])."""
    sorted_desc = sorted(values, reverse=True)
    return [sorted_desc.index(v) + 1 for v in values]


def _rank_rows(rows: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Сортирует активных участников по комбинированному рангу (подписчики + просмотры), тай-брейкер — медиана."""
    active = [r for r in rows if r["status"] == "active" and (r["channel_id"] or r["handle"]) and not r.get("error")]
    inactive = [r for r in rows if r not in active]

    if active:
        subs_vals = [int(r["subscribers_delta"]) for r in active]
        views_vals = [int(r["effective_views_delta"]) for r in active]
        r_subs = _dense_ranks(subs_vals)
        r_views = _dense_ranks(views_vals)
        for r, rs, rv in zip(active, r_subs, r_views):
            r["rank_subs"] = rs
            r["rank_views"] = rv
            r["rank_sum"] = rs + rv
        active.sort(
            key=lambda r: (
                -r["rank_sum"],
                int(r["median_views"]),
                int(r["effective_views_delta"]),
                int(r["subscribers_delta"]),
            ),
            reverse=True,
        )
    return active + inactive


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
    cal_days = int(cfg.get("calibration_days") or 7)
    chg_days = int(cfg.get("challenge_days") or 30)

    chg_start_dt = youtube_rss.parse_utc_datetime(cfg.get("challenge_start_utc")) or (
        started_dt + timedelta(days=cal_days)
    )
    chg_end_dt = youtube_rss.parse_utc_datetime(cfg.get("challenge_end_utc")) or (
        chg_start_dt + timedelta(days=chg_days)
    )
    in_challenge = now >= chg_start_dt
    is_finished = now >= chg_end_dt

    # Если зачёт завершён (>= 02.02 00:00 МСК) и финальный срез уже заморожен — отдаём его без дрейфа цифр!
    frozen_final = cfg.get("final_snapshot")
    if is_finished and isinstance(frozen_final, dict) and frozen_final.get("rows"):
        return dict(frozen_final)

    c = creds if creds is not None else ya.get_youtube_api_credentials()
    info = ya.describe_connection_mode(c)
    access_tok = ""
    if info["has_oauth"]:
        access_tok = ya.exchange_refresh_token(
            c["client_id"], c["client_secret"], c["refresh_token"], http_json=http_json
        )
    api_key = c.get("api_key", "")

    # Сначала собираем свежие данные по каждому каналу
    fetched_channels: dict[str, dict[str, Any]] = {}
    fetch_errors: dict[str, str] = {}
    for p in cfg.get("participants") or []:
        pid = str(p.get("id") or "")
        cid = str(p.get("channel_id") or "").strip()
        handle = str(p.get("handle") or "").strip().lstrip("@")
        if not cid and not handle:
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
                fetch_errors[pid] = "канал не найден"
            else:
                fetched_channels[pid] = ch
        except Exception as exc:
            fetch_errors[pid] = f"{type(exc).__name__}: {str(exc)[:120]}"

    # Авто-фиксация среза старта боевого 30-дневного зачёта ровно при наступлении challenge_start_utc (03.01 00:00 МСК)
    need_capture_chg_baseline = in_challenge and not str(cfg.get("challenge_baseline_captured_at_utc") or "").strip()
    if need_capture_chg_baseline:
        all_active_fetched = True
        for p in cfg.get("participants") or []:
            pid = str(p.get("id") or "")
            if p.get("status") == "active" and (p.get("channel_id") or p.get("handle")) and pid not in fetched_channels:
                all_active_fetched = False
                break
        if all_active_fetched:
            cap_iso = now.strftime("%Y-%m-%dT%H:%M:%SZ")
            for p in cfg.get("participants") or []:
                pid = str(p.get("id") or "")
                ch = fetched_channels.get(pid)
                if ch is not None:
                    st = ch.get("statistics") or {}
                    p["challenge_baseline"] = {
                        "subscribers": int(st.get("subscriberCount") or 0),
                        "views": int(st.get("viewCount") or 0),
                        "videos": int(st.get("videoCount") or 0),
                        "recorded_at_utc": cap_iso,
                    }
            cfg["challenge_baseline_captured_at_utc"] = cap_iso
            try:
                save_leaderboard_config(cfg, config_path)
            except OSError:
                pass

    window_start = chg_start_dt if in_challenge else started_dt
    window_end = chg_end_dt if in_challenge else None

    rows: list[dict[str, Any]] = []
    for p in cfg.get("participants") or []:
        pid = str(p.get("id") or "")
        cid = str(p.get("channel_id") or "").strip()
        handle = str(p.get("handle") or "").strip().lstrip("@")
        orig_base = p.get("baseline") if isinstance(p.get("baseline"), dict) else {}
        chg_base = p.get("challenge_baseline") if isinstance(p.get("challenge_baseline"), dict) else None
        active_base = chg_base if (in_challenge and chg_base is not None) else orig_base

        base_subs = int(active_base.get("subscribers") or 0)
        base_views = int(active_base.get("views") or 0)
        base_vids = int(active_base.get("videos") or 0)
        orig_subs = int(orig_base.get("subscribers") or 0)
        orig_views = int(orig_base.get("views") or 0)

        row: dict[str, Any] = {
            "id": pid,
            "label": str(p.get("label") or ""),
            "emoji": str(p.get("emoji") or "•"),
            "handle": handle,
            "channel_id": cid,
            "niche": str(p.get("niche") or ""),
            "status": str(p.get("status") or "active"),
            "subscribers_total": base_subs,
            "subscribers_delta": 0,
            "subscribers_since_dec27": 0,
            "views_total": base_views,
            "views_delta": 0,
            "views_since_dec27": 0,
            "effective_views_delta": 0,
            "videos_total": base_vids,
            "challenge_videos": 0,
            "challenge_views": 0,
            "median_views": 0,
            "best_views": 0,
            "best_title": "",
            "er_pct": 0.0,
            "breaks_1k": 0,
            "breaks_10k": 0,
            "rank_subs": 0,
            "rank_views": 0,
            "rank_sum": 0,
            "error": fetch_errors.get(pid, ""),
        }
        if not cid and not handle:
            rows.append(row)
            continue
        ch = fetched_channels.get(pid)
        if ch is None:
            rows.append(row)
            continue

        try:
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
            row["subscribers_since_dec27"] = max(0, tot_subs - orig_subs)
            row["views_total"] = tot_views
            row["views_delta"] = max(0, tot_views - base_views)
            row["views_since_dec27"] = max(0, tot_views - orig_views)
            row["videos_total"] = tot_vids

            up_pid = str((cd.get("relatedPlaylists") or {}).get("uploads") or "")
            if tot_vids > 0 and up_pid:
                all_vids = _fetch_recent_videos(
                    up_pid,
                    since_utc=window_start,
                    max_pages=8,
                    access_token=access_tok,
                    api_key=api_key,
                    http_json=http_json,
                )
                ch_vids = []
                for v in all_vids:
                    pdt = youtube_rss.parse_utc_datetime(v.get("published_at_utc"))
                    if pdt is None or pdt < window_start:
                        continue
                    if window_end is not None and pdt > window_end:
                        continue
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
            row["effective_views_delta"] = max(int(row["challenge_views"]), int(row["views_delta"]))
        except Exception as exc:
            row["error"] = f"{type(exc).__name__}: {str(exc)[:120]}"
        rows.append(row)

    rows = _rank_rows(rows)

    if not in_challenge:
        elapsed_cal = max(0.0, (now - started_dt).total_seconds() / 86400.0)
        phase_lbl = f"Калибровка (день {min(cal_days, int(elapsed_cal) + 1)}/{cal_days}, боевой срез 03.01 00:00 МСК)"
    elif now <= chg_end_dt:
        elapsed_chg = max(0.0, (now - chg_start_dt).total_seconds() / 86400.0)
        phase_lbl = f"Боевой месяц (день {min(chg_days, int(elapsed_chg) + 1)}/{chg_days}, срез 03.01)"
    else:
        phase_lbl = f"Финал 30-дневного зачёта (03.01 – 02.02)"

    snap = {
        "challenge_name": cfg.get("challenge_name") or "Shorts AI Challenge",
        "captured_at_utc": now.strftime("%Y-%m-%dT%H:%M:%SZ"),
        "started_at_utc": cfg.get("started_at_utc"),
        "challenge_start_utc": chg_start_dt.strftime("%Y-%m-%dT%H:%M:%SZ"),
        "challenge_end_utc": chg_end_dt.strftime("%Y-%m-%dT%H:%M:%SZ"),
        "challenge_baseline_captured_at_utc": str(cfg.get("challenge_baseline_captured_at_utc") or ""),
        "challenge_final_captured_at_utc": str(cfg.get("challenge_final_captured_at_utc") or ""),
        "in_challenge": in_challenge,
        "frozen": False,
        "phase": phase_lbl,
        "monthly_budget_usd": float(cfg.get("monthly_budget_usd") or 50.0),
        "rows": rows,
    }

    # Авто-заморозка финального среза при достижении challenge_end_utc (02.02 00:00 МСК)
    if is_finished and not str(cfg.get("challenge_final_captured_at_utc") or "").strip():
        active_no_errors = all(
            not r.get("error")
            for r in rows
            if r.get("status") == "active" and (r.get("channel_id") or r.get("handle"))
        )
        if active_no_errors:
            fin_iso = now.strftime("%Y-%m-%dT%H:%M:%SZ")
            snap["frozen"] = True
            snap["challenge_final_captured_at_utc"] = fin_iso
            snap["phase"] = f"Финал 30-дневного зачёта (заморожено {fin_iso})"
            cfg["challenge_final_captured_at_utc"] = fin_iso
            cfg["final_snapshot"] = snap
            try:
                save_leaderboard_config(cfg, config_path)
            except OSError:
                pass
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
    in_chg = bool(snap.get("in_challenge"))
    rows = list(snap.get("rows") or [])
    active_rows = [r for r in rows if r.get("status") == "active" and (r.get("channel_id") or r.get("handle")) and not r.get("error")]

    lines = [
        f"🏆 <b>{html.escape(str(snap.get('challenge_name') or 'Shorts AI Challenge'))}</b>",
        f"📅 Этап: <b>{html.escape(str(snap.get('phase') or ''))}</b> · Бюджет: <code>${snap.get('monthly_budget_usd', 50):.0f}/мес</code>",
        f"⏱ Срез: <code>{html.escape(str(snap.get('captured_at_utc') or ''))}</code>",
    ]

    if active_rows:
        top_subs = max(active_rows, key=lambda r: (int(r.get("subscribers_delta") or 0), int(r.get("effective_views_delta") or 0)))
        top_views = max(active_rows, key=lambda r: (int(r.get("effective_views_delta") or 0), int(r.get("median_views") or 0)))
        lines.append(
            f"📌 Лидеры: 👥 {top_subs['emoji']} <b>{html.escape(top_subs['label'])}</b> (+{top_subs['subscribers_delta']})"
            f" · 👁 {top_views['emoji']} <b>{html.escape(top_views['label'])}</b> (+{int(top_views.get('effective_views_delta') or 0):,})".replace(",", " ")
        )
    lines.append("")

    for idx, r in enumerate(rows):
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

        views_show = int(r.get("effective_views_delta") or max(int(r.get("challenge_views") or 0), int(r.get("views_delta") or 0)))
        rank_tag = f" <i>[ранг: 👥#{r.get('rank_subs', '?')} + 👁#{r.get('rank_views', '?')}]</i>" if r.get("rank_subs") else ""
        lines.append(f"{badge} {r['emoji']} <b>{lbl}</b>{handle}{rank_tag}")
        lines.append(
            f"   👥 Подписчики: <b>+{r['subscribers_delta']}</b> (всего {r['subscribers_total']})"
            f" · 👁 Просмотры: <b>+{views_show:,}</b>".replace(",", " ")
        )
        if in_chg:
            lines.append(
                f"   📊 За всё время с 27.12: +{r.get('subscribers_since_dec27', 0)} подп. · +{int(r.get('views_since_dec27') or 0):,} просм.".replace(",", " ")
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
            lines.append("   🎬 Роликов за период: <b>0</b> (ждём первый выпуск)")
        lines.append("")

    if snap.get("frozen"):
        cap_start = snap.get("challenge_baseline_captured_at_utc") or snap.get("challenge_start_utc")
        cap_end = snap.get("challenge_final_captured_at_utc") or snap.get("challenge_end_utc")
        lines.append(
            f"<i>🏁 Итоги 30-дневного зачёта заморожены ({html.escape(str(cap_start))} → {html.escape(str(cap_end))}). "
            "Места: сумма рангов (👥 + 👁), тай-брейкер — медиана.</i>"
        )
    elif in_chg:
        cap = snap.get("challenge_baseline_captured_at_utc") or snap.get("challenge_start_utc")
        lines.append(
            f"<i>Боевой зачёт 30 дней с 03.01 00:00 МСК (срез: {html.escape(str(cap))}; заморозка 02.02 00:00 МСК). "
            "Места: сумма рангов (👥 + 👁), тай-брейкер — медиана. Обновить: /leaderboard</i>"
        )
    else:
        lines.append(
            "<i>Калибровка с 27.12.2026; 03.01 в 00:00 МСК срез боевого 30-дневного зачёта зафиксируется автоматически. "
            "Места: сумма рангов (👥 + 👁), тай-брейкер — медиана. Обновить: /leaderboard</i>"
        )
    return "\n".join(lines).strip()
