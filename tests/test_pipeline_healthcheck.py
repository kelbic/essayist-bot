"""Тесты outcome-healthcheck конвейера (`scripts/pipeline_healthcheck.py`)."""
from __future__ import annotations

import sqlite3
from datetime import datetime, timedelta, timezone
from pathlib import Path
from types import SimpleNamespace

import scripts.pipeline_healthcheck as hc


def _seed_dbs(tmp_path: Path, *, yt_age_h: float = 0.5, pitch_age_h: float = 4.0, post_age_h: float = 2.0) -> tuple[Path, Path, datetime]:
    tmp_path.mkdir(parents=True, exist_ok=True)
    now = datetime(2026, 12, 27, 9, 0, 0, tzinfo=timezone.utc)
    es_db = tmp_path / "essayist.db"
    tw_db = tmp_path / "twidgest.db"

    with sqlite3.connect(es_db) as c:
        c.execute("CREATE TABLE youtube_video_metrics (video_id TEXT, updated_at TEXT)")
        c.execute("CREATE TABLE video_publications (id INTEGER, updated_at TEXT)")
        c.execute("CREATE TABLE video_pitch_batches (id INTEGER, created_at TEXT)")
        c.execute("CREATE TABLE settings (key TEXT PRIMARY KEY, value TEXT)")
        yt_ts = (now - timedelta(hours=yt_age_h)).strftime("%Y-%m-%dT%H:%M:%SZ")
        p_ts = (now - timedelta(hours=pitch_age_h)).isoformat()
        c.execute("INSERT INTO youtube_video_metrics VALUES ('abc12345678', ?)", (yt_ts,))
        c.execute("INSERT INTO video_pitch_batches VALUES (1, ?)", (p_ts,))
        c.execute("INSERT INTO settings VALUES ('video_pitch_enabled', '1')")

    with sqlite3.connect(tw_db) as c:
        c.execute("CREATE TABLE post_log (id INTEGER, posted_at TEXT)")
        c.execute("CREATE TABLE processed_tweets (id INTEGER, processed_at TEXT)")
        post_ts = (now - timedelta(hours=post_age_h)).strftime("%Y-%m-%d %H:%M:%S")
        c.execute("INSERT INTO post_log VALUES (1, ?)", (post_ts,))
        c.execute("INSERT INTO processed_tweets VALUES (1, ?)", (post_ts,))

    return es_db, tw_db, now


def _ok_cmd(args: list[str]) -> tuple[int, str]:
    if args[:2] == ["systemctl", "is-active"]:
        return 0, "active"
    if args[:2] == ["journalctl", "-u"]:
        return 0, "2026-12-27 08:37:00 | INFO | core.x_guest_client | X guest: @levelsio — постов: 5"
    if args[:2] == ["systemctl", "list-units"]:
        return 0, ""
    return 0, ""


def _ok_disk(_path: str):
    return SimpleNamespace(total=60 * 1024**3, free=30 * 1024**3)


def test_healthcheck_all_green_is_silent(tmp_path: Path) -> None:
    es_db, tw_db, now = _seed_dbs(tmp_path)
    results = hc.run_all_checks(essayist_db=es_db, twidgest_db=tw_db, now_utc=now, run_cmd=_ok_cmd, disk_usage_fn=_ok_disk)
    assert all(r.ok for r in results), results

    sent_msgs: list[str] = []
    out = hc.evaluate_and_notify(
        results,
        state_file=tmp_path / "state.json",
        now_epoch=1_700_000_000,
        send_fn=lambda m: (sent_msgs.append(m), True)[1],
    )
    assert out["ok"] is True and out["action"] == "noop" and not sent_msgs


def test_healthcheck_alerts_on_stale_youtube_dedups_and_recovers(tmp_path: Path) -> None:
    es_db, tw_db, now = _seed_dbs(tmp_path, yt_age_h=6.5)
    state_file = tmp_path / "state.json"
    sent_msgs: list[str] = []
    sender = lambda m: (sent_msgs.append(m), True)[1]

    # 1) Сбой YouTube > 3ч -> отправляется алерт
    bad = hc.run_all_checks(essayist_db=es_db, twidgest_db=tw_db, now_utc=now, run_cmd=_ok_cmd, disk_usage_fn=_ok_disk)
    assert not any(r.ok for r in bad if r.name == "youtube_sync")
    r1 = hc.evaluate_and_notify(bad, state_file=state_file, now_epoch=10_000, send_fn=sender)
    assert r1["action"] == "alert" and len(sent_msgs) == 1 and "youtube_sync" in sent_msgs[0]

    # 2) Через 30 мин та же ошибка -> подавляется (анти-спам 6ч)
    r2 = hc.evaluate_and_notify(bad, state_file=state_file, now_epoch=11_800, send_fn=sender)
    assert r2["action"] == "suppressed" and len(sent_msgs) == 1

    # 3) Через 6ч+ -> повторный алерт
    r3 = hc.evaluate_and_notify(bad, state_file=state_file, now_epoch=32_000, send_fn=sender)
    assert r3["action"] == "alert" and len(sent_msgs) == 2

    # 4) Восстановление -> ровно одно сообщение «снова в норме»
    es_ok, tw_ok, now2 = _seed_dbs(tmp_path / "ok", yt_age_h=0.2)
    good = hc.run_all_checks(essayist_db=es_ok, twidgest_db=tw_ok, now_utc=now2, run_cmd=_ok_cmd, disk_usage_fn=_ok_disk)
    r4 = hc.evaluate_and_notify(good, state_file=state_file, now_epoch=33_000, send_fn=sender)
    assert r4["action"] == "recovered" and len(sent_msgs) == 3 and "в норме" in sent_msgs[-1]


def test_healthcheck_catches_missed_vpitch_low_disk_and_stuck_essvid(tmp_path: Path) -> None:
    es_db, tw_db, now = _seed_dbs(tmp_path, pitch_age_h=22.0)

    def _stuck_cmd(args: list[str]) -> tuple[int, str]:
        if args[:2] == ["systemctl", "list-units"]:
            return 0, "essvid-199-render-1.service loaded active running render"
        if args[:2] == ["systemctl", "show"]:
            return 0, "Sun 2026-12-27 08:20:00 UTC"
        return _ok_cmd(args)

    low_disk = lambda _p: SimpleNamespace(total=60 * 1024**3, free=2 * 1024**3)
    res = hc.run_all_checks(essayist_db=es_db, twidgest_db=tw_db, now_utc=now, run_cmd=_stuck_cmd, disk_usage_fn=low_disk)
    by_name = {r.name: r for r in res}
    assert by_name["vpitch"].ok is False
    assert by_name["infra"].ok is False and "мало диска" in by_name["infra"].detail and "essvid-199" in by_name["infra"].detail
