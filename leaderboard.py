"""Живая доска лидеров YouTube Shorts AI Challenge (Гибрид vs Claude vs Antigravity).

Использует официальный YouTube Data API v3 (`channels.list` + `playlistItems.list` + `videos.list`,
~2–3 квоты на канал из 10 000 дневных, `$0.00`) и read-only SQLite-счётчики расходов трёх каналов.

Правила зачёта (03.01 00:00 МСК – 02.02 00:00 МСК):
1. Бюджет: `$150` на канал на весь 30-дневный зачёт (`monthly_budget_usd = 150.0`), подписки = `$0`.
2. Единая цена озвучки ElevenLabs Creator (`$22 / 121 000` кредитов = `$0.1818` за 1000 знаков) для всех трёх каналов.
3. Ролики, вышедшие после того, как канал исчерпал бюджет `$150`, в зачёт не идут.
4. Просмотры считаются строго по зачётным роликам окна (`challenge_views`), без `max(challenge_views, views_delta)`.
5. Медиана считается только по зачётным роликам старше 48 часов (`age >= 48ч`).
6. Место = сумма трёх мест: `просмотры` + `медиана (48ч+)` + `прирост подписчиков`
   (разница в подписчиках `< 10` человек от лидера места = одинаковое место).
   При равенстве суммы мест решают просмотры (`challenge_views`).
7. `10k+`, `ER%` и `цена 1000 просмотров` отображаются справочно и в расчёт мест не входят.
"""
from __future__ import annotations

import html
import json
import re
import sqlite3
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

DEFAULT_MONTHLY_BUDGET_USD = 150.0
DEFAULT_ELEVENLABS_USD_PER_1K_CHARS = 0.1818  # ElevenLabs Creator: $22 / 121 000 кредитов (1 знак = 1 кредит)
DEFAULT_NELEPI_LEGACY_TTS_USD_PER_1K = 0.30
SPEND_SOURCE_KINDS = ("essayist_db", "blindspot_db", "nelepi_db")
SUBSCRIBER_TIE_TOLERANCE = 10
MEDIAN_MIN_AGE = timedelta(hours=48)

_VOICE_RATE_RE = re.compile(r"^USD_PER_1000\s*=\s*([0-9]+(?:\.[0-9]+)?)", re.M)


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


def _connect_ro_sqlite(db_path: Path) -> sqlite3.Connection:
    uri = f"file:{db_path.resolve()}?mode=ro"
    conn = sqlite3.connect(uri, uri=True, timeout=10.0)
    conn.row_factory = sqlite3.Row
    return conn


def _detect_nelepi_voice_rate(spend_source: dict[str, Any]) -> tuple[float, float | None]:
    """Читает текущий USD_PER_1000 из nelepi/lane/voice.py (только чтение) для честной единой цены озвучки."""
    explicit = spend_source.get("recorded_tts_usd_per_1k")
    if explicit is not None:
        try:
            val = float(explicit)
            if val > 0:
                return val, None
        except (TypeError, ValueError):
            pass

    vp_raw = str(spend_source.get("voice_py_path") or "").strip()
    if vp_raw:
        vp = Path(vp_raw)
        try:
            if vp.is_file():
                m = _VOICE_RATE_RE.search(vp.read_text("utf-8", errors="ignore"))
                if m:
                    val = float(m.group(1))
                    if val > 0:
                        return val, vp.stat().st_mtime
        except OSError:
            pass
    return DEFAULT_NELEPI_LEGACY_TTS_USD_PER_1K, None


def _read_spend_events(
    spend_source: dict[str, Any] | None,
    *,
    challenge_start_dt: datetime,
    challenge_end_dt: datetime,
    calibration_start_dt: datetime,
    unified_tts_usd_per_1k: float,
    budget_cap_usd: float,
) -> dict[str, Any]:
    """Читает расходы канала в read-only режиме, приводит озвучку к единому тарифу ElevenLabs
    и определяет момент исчерпания зачётного бюджета ($150).
    """
    out: dict[str, Any] = {
        "spend_usd": 0.0,
        "calibration_spend_usd": 0.0,
        "budget_exhausted_at_utc": None,
        "spend_error": "",
    }
    if not isinstance(spend_source, dict):
        return out
    kind = str(spend_source.get("kind") or "").strip()
    db_raw = str(spend_source.get("db_path") or "").strip()
    if kind not in SPEND_SOURCE_KINDS or not db_raw:
        out["spend_error"] = f"неизвестный журнал расходов «{kind}»"
        return out
    db_path = Path(db_raw)
    if not db_path.is_file():
        out["spend_error"] = f"нет файла {db_path.name}"
        return out

    chg_events: list[tuple[datetime, float]] = []
    cal_sum = 0.0

    try:
        conn = _connect_ro_sqlite(db_path)
        try:
            if kind == "essayist_db":
                # Kelbic: essay_costs, SUM(cost_usd), kind LIKE 'video%'
                rows = conn.execute(
                    """
                    SELECT id, created_at, kind, COALESCE(cost_usd, 0.0) AS cost_usd, COALESCE(chars, 0) AS chars
                    FROM essay_costs
                    WHERE kind LIKE 'video%'
                    ORDER BY created_at ASC, id ASC
                    """
                ).fetchall()
                for r in rows:
                    dt = youtube_rss.parse_utc_datetime(r["created_at"])
                    if dt is None:
                        continue
                    raw_cost = float(r["cost_usd"] or 0.0)
                    chars = int(r["chars"] or 0)
                    rk = str(r["kind"] or "")
                    if rk in ("video_tts", "video_tts_en") and raw_cost > 0.0 and chars > 0:
                        eff_cost = (chars / 1000.0) * unified_tts_usd_per_1k
                    else:
                        eff_cost = max(0.0, raw_cost)
                    if chg_start_le_dt(dt, challenge_start_dt, challenge_end_dt):
                        chg_events.append((dt, eff_cost))
                    elif calibration_start_dt <= dt < challenge_start_dt:
                        cal_sum += eff_cost

            elif kind == "blindspot_db":
                # Слепое пятно: spend_ledger, phase='challenge' (плюс phase='calibration' справочно до 03.01)
                rows = conn.execute(
                    """
                    SELECT id, ts_utc, phase, provider, COALESCE(units, 0.0) AS units, COALESCE(cost_usd, 0.0) AS cost_usd
                    FROM spend_ledger
                    WHERE phase IN ('challenge', 'calibration')
                    ORDER BY ts_utc ASC, id ASC
                    """
                ).fetchall()
                for r in rows:
                    ph = str(r["phase"] or "")
                    dt = youtube_rss.parse_utc_datetime(r["ts_utc"]) or (
                        challenge_start_dt if ph == "challenge" else calibration_start_dt
                    )
                    raw_cost = float(r["cost_usd"] or 0.0)
                    units = float(r["units"] or 0.0)
                    prov = str(r["provider"] or "").lower()
                    if prov == "elevenlabs" and raw_cost > 0.0 and units > 0.0:
                        eff_cost = (units / 1000.0) * unified_tts_usd_per_1k
                    else:
                        eff_cost = max(0.0, raw_cost)
                    if ph == "challenge" and dt <= challenge_end_dt:
                        chg_events.append((dt, eff_cost))
                    elif ph == "calibration":
                        cal_sum += eff_cost

            elif kind == "nelepi_db":
                # Правда или слепили: /home/claude-agent/nelepi/data/lane.db (mode=ro), at >= 1798923600
                rec_rate, voice_mtime = _detect_nelepi_voice_rate(spend_source)
                chg_start_ts = challenge_start_dt.timestamp()
                chg_end_ts = challenge_end_dt.timestamp()
                cal_start_ts = calibration_start_dt.timestamp()
                rows = conn.execute(
                    """
                    SELECT id, at, what, COALESCE(usd, 0.0) AS usd, COALESCE(note, '') AS note
                    FROM spend
                    WHERE at >= ? AND at <= ?
                    ORDER BY at ASC, id ASC
                    """,
                    (min(cal_start_ts, chg_start_ts), chg_end_ts),
                ).fetchall()
                for r in rows:
                    at_ts = float(r["at"] or 0.0)
                    dt = datetime.fromtimestamp(at_ts, tz=timezone.utc)
                    raw_usd = float(r["usd"] or 0.0)
                    note = str(r["note"] or "")
                    what = str(r["what"] or "")
                    if "подписка" in note.lower() or raw_usd <= 0.0:
                        eff_cost = 0.0
                    elif what == "озвучка":
                        row_rate = (
                            DEFAULT_NELEPI_LEGACY_TTS_USD_PER_1K
                            if (
                                voice_mtime is not None
                                and at_ts < voice_mtime
                                and abs(rec_rate - DEFAULT_NELEPI_LEGACY_TTS_USD_PER_1K) > 1e-6
                            )
                            else rec_rate
                        )
                        eff_cost = raw_usd * (unified_tts_usd_per_1k / row_rate) if row_rate > 0 else raw_usd
                    else:
                        eff_cost = raw_usd

                    if chg_start_ts <= at_ts <= chg_end_ts:
                        chg_events.append((dt, eff_cost))
                    elif cal_start_ts <= at_ts < chg_start_ts:
                        cal_sum += eff_cost
        finally:
            conn.close()
    except Exception as exc:
        out["spend_error"] = f"{type(exc).__name__}: {str(exc)[:100]}"
        return out

    chg_events.sort(key=lambda item: item[0])
    running = 0.0
    exhausted_dt: datetime | None = None
    for ev_dt, ev_usd in chg_events:
        if ev_usd <= 0.0:
            continue
        running += ev_usd
        if exhausted_dt is None and budget_cap_usd > 0 and running >= budget_cap_usd - 1e-9:
            exhausted_dt = ev_dt

    out["spend_usd"] = round(running, 4)
    out["calibration_spend_usd"] = round(cal_sum, 4)
    out["budget_exhausted_at_utc"] = exhausted_dt
    return out


def chg_start_le_dt(dt: datetime, start_dt: datetime, end_dt: datetime) -> bool:
    return start_dt <= dt <= end_dt


def _dense_ranks(values: list[int]) -> list[int]:
    """Возвращает 1-based олимпийские ранги (при равенстве — одинаковый ранг, например [1, 1, 3])."""
    sorted_desc = sorted(values, reverse=True)
    return [sorted_desc.index(v) + 1 for v in values]


def _subscriber_ranks_tol10(active: list[dict[str, Any]], tolerance: int = SUBSCRIBER_TIE_TOLERANCE) -> list[int]:
    """1-based олимпийские ранги по приросту подписчиков: разница < 10 человек от лидера группы = одно место."""
    if not active:
        return []
    order = sorted(
        range(len(active)),
        key=lambda i: (
            int(active[i].get("subscribers_delta") or 0),
            int(active[i].get("challenge_views") or 0),
            int(active[i].get("median_views") or 0),
        ),
        reverse=True,
    )
    ranks = [0] * len(active)
    anchor_val = int(active[order[0]].get("subscribers_delta") or 0)
    anchor_rank = 1
    ranks[order[0]] = 1
    for pos in range(1, len(order)):
        idx = order[pos]
        val = int(active[idx].get("subscribers_delta") or 0)
        if anchor_val - val < tolerance:
            ranks[idx] = anchor_rank
        else:
            anchor_rank = pos + 1
            anchor_val = val
            ranks[idx] = anchor_rank
    return ranks


def _rank_rows(rows: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Расставляет места по сумме 3 рангов (просмотры + медиана 48ч+ + подписчики с допуском <10).
    При равенстве суммы мест решают просмотры (challenge_views).
    """
    active = [r for r in rows if r["status"] == "active" and (r["channel_id"] or r["handle"]) and not r.get("error")]
    inactive = [r for r in rows if r not in active]

    if active:
        views_vals = [int(r.get("challenge_views") or 0) for r in active]
        median_vals = [int(r.get("median_views") or 0) for r in active]
        r_views = _dense_ranks(views_vals)
        r_median = _dense_ranks(median_vals)
        r_subs = _subscriber_ranks_tol10(active, tolerance=SUBSCRIBER_TIE_TOLERANCE)
        for r, rv, rm, rs in zip(active, r_views, r_median, r_subs):
            r["rank_views"] = rv
            r["rank_median"] = rm
            r["rank_subs"] = rs
            r["rank_sum"] = rv + rm + rs
        active.sort(
            key=lambda r: (
                -int(r["rank_sum"]),
                int(r.get("challenge_views") or 0),
                int(r.get("median_views") or 0),
                int(r.get("subscribers_delta") or 0),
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
    budget_cap_usd = float(cfg.get("monthly_budget_usd") or DEFAULT_MONTHLY_BUDGET_USD)
    tts_rate = float(cfg.get("elevenlabs_usd_per_1k_chars") or DEFAULT_ELEVENLABS_USD_PER_1K_CHARS)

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

        cal_base_dt = youtube_rss.parse_utc_datetime(orig_base.get("recorded_at_utc")) or started_dt
        spend_info = _read_spend_events(
            p.get("spend_source") if isinstance(p.get("spend_source"), dict) else None,
            challenge_start_dt=chg_start_dt,
            challenge_end_dt=chg_end_dt,
            calibration_start_dt=min(started_dt, cal_base_dt),
            unified_tts_usd_per_1k=tts_rate,
            budget_cap_usd=budget_cap_usd,
        )
        exhausted_dt: datetime | None = spend_info["budget_exhausted_at_utc"] if in_challenge else None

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
            "over_budget_videos": 0,
            "challenge_views": 0,
            "median_views": 0,
            "median_videos_48h": 0,
            "best_views": 0,
            "best_title": "",
            "er_pct": 0.0,
            "breaks_1k": 0,
            "breaks_10k": 0,
            "spend_usd": spend_info["spend_usd"],
            "calibration_spend_usd": spend_info["calibration_spend_usd"],
            "spend_error": spend_info["spend_error"],
            "budget_usd": budget_cap_usd,
            "budget_exhausted_at_utc": exhausted_dt.strftime("%Y-%m-%dT%H:%M:%SZ") if exhausted_dt else "",
            "cost_per_video_usd": None,
            "cpm_usd": None,
            "rank_subs": 0,
            "rank_views": 0,
            "rank_median": 0,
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
                ch_vids: list[tuple[dict[str, Any], datetime]] = []
                over_budget_cnt = 0
                for v in all_vids:
                    pdt = youtube_rss.parse_utc_datetime(v.get("published_at_utc"))
                    if pdt is None or pdt < window_start:
                        continue
                    if window_end is not None and pdt > window_end:
                        continue
                    if exhausted_dt is not None and pdt > exhausted_dt:
                        over_budget_cnt += 1
                        continue
                    ch_vids.append((v, pdt))

                row["over_budget_videos"] = over_budget_cnt
                row["challenge_videos"] = len(ch_vids)
                if ch_vids:
                    v_counts = [int(v.get("views") or 0) for v, _ in ch_vids]
                    mature_counts = [
                        int(v.get("views") or 0)
                        for v, pdt in ch_vids
                        if (now - pdt) >= MEDIAN_MIN_AGE
                    ]
                    l_sum = sum(int(v.get("likes") or 0) for v, _ in ch_vids)
                    c_sum = sum(int(v.get("comments") or 0) for v, _ in ch_vids)
                    v_sum = sum(v_counts)
                    row["challenge_views"] = v_sum
                    row["median_videos_48h"] = len(mature_counts)
                    row["median_views"] = int(round(statistics.median(mature_counts))) if mature_counts else 0
                    best_v, _ = max(ch_vids, key=lambda item: int(item[0].get("views") or 0))
                    row["best_views"] = int(best_v.get("views") or 0)
                    row["best_title"] = str(best_v.get("title") or "")[:60]
                    row["er_pct"] = round(((l_sum + c_sum) / v_sum) * 100.0, 2) if v_sum > 0 else 0.0
                    row["breaks_1k"] = sum(1 for x in v_counts if x >= 1000)
                    row["breaks_10k"] = sum(1 for x in v_counts if x >= 10000)

            # Пункт 6: строго challenge_views (без max(challenge_views, views_delta))
            row["effective_views_delta"] = int(row["challenge_views"])

            if in_challenge:
                if row["challenge_videos"] > 0:
                    row["cost_per_video_usd"] = round(float(row["spend_usd"]) / row["challenge_videos"], 2)
                if row["challenge_views"] > 0:
                    row["cpm_usd"] = round((float(row["spend_usd"]) / row["challenge_views"]) * 1000.0, 2)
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
        phase_lbl = "Финал 30-дневного зачёта (03.01 – 02.02)"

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
        "monthly_budget_usd": budget_cap_usd,
        "elevenlabs_usd_per_1k_chars": tts_rate,
        "rows": rows,
    }

    # Авто-заморозка финального среза при достижении challenge_end_utc (02.02 00:00 МСК)
    if is_finished and not str(cfg.get("challenge_final_captured_at_utc") or "").strip():
        # Без расходов не видно, какие ролики вышли сверх бюджета, поэтому такой срез ещё не итог
        active_no_errors = all(
            not r.get("error") and not r.get("spend_error")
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


def _fmt_usd_opt(val: float | None) -> str:
    if val is None:
        return "—"
    return f"${val:.2f}"


def format_leaderboard_html(snap: dict[str, Any]) -> str:
    medals = ["🥇", "🥈", "🥉"]
    in_chg = bool(snap.get("in_challenge"))
    budget_cap = float(snap.get("monthly_budget_usd") or DEFAULT_MONTHLY_BUDGET_USD)
    tts_rate = float(snap.get("elevenlabs_usd_per_1k_chars") or DEFAULT_ELEVENLABS_USD_PER_1K_CHARS)
    rows = list(snap.get("rows") or [])
    active_rows = [
        r for r in rows
        if r.get("status") == "active" and (r.get("channel_id") or r.get("handle")) and not r.get("error")
    ]

    lines = [
        f"🏆 <b>{html.escape(str(snap.get('challenge_name') or 'Shorts AI Challenge'))}</b>",
        f"📅 Этап: <b>{html.escape(str(snap.get('phase') or ''))}</b> · Бюджет зачёта: <code>${budget_cap:.0f}</code>",
        f"⏱ Срез: <code>{html.escape(str(snap.get('captured_at_utc') or ''))}</code>",
    ]

    if active_rows:
        top_views = max(active_rows, key=lambda r: (int(r.get("challenge_views") or 0), int(r.get("median_views") or 0)))
        top_med = max(active_rows, key=lambda r: (int(r.get("median_views") or 0), int(r.get("challenge_views") or 0)))
        top_subs = max(active_rows, key=lambda r: (int(r.get("subscribers_delta") or 0), int(r.get("challenge_views") or 0)))
        lines.append(
            (
                f"📌 Лидеры: 👁 {top_views['emoji']} <b>{html.escape(top_views['label'])}</b> (+{int(top_views.get('challenge_views') or 0):,})"
                f" · 📈 {top_med['emoji']} <b>{html.escape(top_med['label'])}</b> ({int(top_med.get('median_views') or 0):,})"
                f" · 👥 {top_subs['emoji']} <b>{html.escape(top_subs['label'])}</b> (+{int(top_subs.get('subscribers_delta') or 0)})"
            ).replace(",", " ")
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

        views_show = int(r.get("challenge_views") or 0)
        med_show = int(r.get("median_views") or 0)
        med_cnt = int(r.get("median_videos_48h") or 0)
        rank_tag = (
            f" <i>[сумма: {r['rank_sum']} = 👁#{r.get('rank_views', '?')} + 📈#{r.get('rank_median', '?')} + 👥#{r.get('rank_subs', '?')}]</i>"
            if r.get("rank_sum")
            else ""
        )
        lines.append(f"{badge} {r['emoji']} <b>{lbl}</b>{handle}{rank_tag}")

        if r.get("challenge_videos", 0) > 0 and med_cnt == 0:
            med_str = "<b>0</b> <i>(ждём 48ч)</i>"
        elif med_cnt > 0:
            med_str = f"<b>{med_show:,}</b> ({med_cnt} рол.)".replace(",", " ")
        else:
            med_str = "<b>0</b>"

        lines.append(
            (
                f"   👁 Просмотры: <b>+{views_show:,}</b>"
                f" · 📈 Медиана 48ч+: {med_str}"
                f" · 👥 Подп.: <b>+{r['subscribers_delta']}</b> (всего {r['subscribers_total']})"
            ).replace(",", " ")
        )

        spend_usd = float(r.get("spend_usd") or 0.0)
        row_cap = float(r.get("budget_usd") or budget_cap)
        cpv_str = _fmt_usd_opt(r.get("cost_per_video_usd"))
        cpm_str = _fmt_usd_opt(r.get("cpm_usd"))
        over_cnt = int(r.get("over_budget_videos") or 0)
        over_note = f" · ⛔ сверх бюджета: <b>{over_cnt}</b> рол." if over_cnt > 0 else ""

        if r.get("spend_error"):
            lines.append(
                f"   💰 ⚠️ <b>Расходы не прочитаны</b> ({html.escape(str(r['spend_error']))}): лимит бюджета не проверен, место предварительное"
            )
        elif in_chg:
            lines.append(
                f"   💰 Потрачено: <b>${spend_usd:.2f} / ${row_cap:.0f}</b>"
                f" · ролик: <b>{cpv_str}</b>"
                f" · 1k просм.: <b>{cpm_str}</b>{over_note}"
            )
        else:
            cal_spend = float(r.get("calibration_spend_usd") or 0.0)
            if cal_spend > 0:
                cal_parts = [f"${cal_spend:.2f}"]
                if r.get("challenge_videos", 0) > 0:
                    cal_parts.append(f"${cal_spend / int(r['challenge_videos']):.2f}/рол.")
                if views_show > 0:
                    cal_parts.append(f"${(cal_spend / views_show) * 1000.0:.2f}/1k")
                cal_note = f" <i>(калибровка: {' · '.join(cal_parts)})</i>"
            else:
                cal_note = ""
            lines.append(
                f"   💰 Зачёт с 03.01: <b>${spend_usd:.2f} / ${row_cap:.0f}</b>"
                f" · ролик: <b>{cpv_str}</b>"
                f" · 1k просм.: <b>{cpm_str}</b>{cal_note}"
            )

        if in_chg:
            lines.append(
                f"   📊 За всё время с 27.12: +{r.get('subscribers_since_dec27', 0)} подп. · +{int(r.get('views_since_dec27') or 0):,} просм.".replace(",", " ")
            )
        if r["challenge_videos"] > 0:
            lines.append(
                f"   🎬 Роликов: <b>{r['challenge_videos']}</b>"
                f" · ER <b>{r['er_pct']:.2f}%</b>"
                f" · 1k+: <b>{r['breaks_1k']}</b> · 10k+: <b>{r['breaks_10k']}</b>"
            )
            if r.get("best_title"):
                lines.append(
                    f"   🔥 Хит: «{html.escape(r['best_title'])}» (<b>{r['best_views']:,}</b>)".replace(",", " ")
                )
        else:
            lines.append("   🎬 Роликов за период: <b>0</b> (ждём первый выпуск)")
        lines.append("")

    rules_tail = (
        f"Места: сумма 3 рангов (👁 просм. + 📈 медиана 48ч+ + 👥 подп., шаг &lt;10 = одно место); "
        f"тай-брейкер — просмотры. Озвучка: ${tts_rate:.4f}/1k зн."
    )
    if snap.get("frozen"):
        cap_start = snap.get("challenge_baseline_captured_at_utc") or snap.get("challenge_start_utc")
        cap_end = snap.get("challenge_final_captured_at_utc") or snap.get("challenge_end_utc")
        lines.append(
            f"<i>🏁 Итоги 30-дневного зачёта заморожены ({html.escape(str(cap_start))} → {html.escape(str(cap_end))}). "
            f"{rules_tail}</i>"
        )
    elif in_chg:
        cap = snap.get("challenge_baseline_captured_at_utc") or snap.get("challenge_start_utc")
        lines.append(
            f"<i>Боевой зачёт 30 дней с 03.01 00:00 МСК (срез: {html.escape(str(cap))}; заморозка 02.02 00:00 МСК). "
            f"{rules_tail} Обновить: /leaderboard</i>"
        )
    else:
        lines.append(
            f"<i>Калибровка с 27.12.2026; 03.01 в 00:00 МСК срез боевого 30-дневного зачёта зафиксируется автоматически. "
            f"{rules_tail} Обновить: /leaderboard</i>"
        )
    return "\n".join(lines).strip()
