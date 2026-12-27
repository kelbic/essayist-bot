#!/usr/bin/env python3
"""Outcome-based healthcheck для медиа-конвейера (`twidgest-bot` + `essayist-bot`).

Запускается по `essayist-health.timer` каждые 30 минут ($0.00, только stdlib, без LLM).
Проверяет реальные исходы (не просто «процесс запущен»):
  1. `services`: `essayist-bot.service` и `twidgest-bot.service` оба `active`.
  2. `youtube_sync`: свежесть `youtube_video_metrics.updated_at` <= 3ч (ловит 503 и отвал OAuth).
  3. `twidgest_x`: свежие собранные твиты в логе за 6ч и свежая публикация в `post_log` <= 18ч.
  4. `vpitch`: свежесть `video_pitch_batches.created_at` <= 18ч (если авто-питчер включён).
  5. `infra`: нет зависших `essvid-*` рендеров дольше 25 мин и свободно >= 15% (и >= 3 ГБ) диска `/`.

Анти-шум:
  - Молчит, когда всё ОК.
  - Шлёт алерт в Telegram админу (`@essayist_bot`) при новом сбое или не чаще 1 раза в 6ч.
  - При восстановлении всех проверок после сбоя шлёт одно сообщение «✅ Конвейер снова в норме».
"""
from __future__ import annotations

import argparse
import json
import os
import re
import shutil
import sqlite3
import subprocess
import sys
import time
import urllib.parse
import urllib.request
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Callable

DEFAULT_ESSAYIST_DB = Path("/root/essayist-bot/essayist.db")
DEFAULT_TWIDGEST_DB = Path("/root/twidgest-bot/twidgest.db")
DEFAULT_STATE_FILE = Path("/root/essayist-bot/healthcheck_state.json")
DEFAULT_ENV_FILE = Path("/root/essayist-bot/.env")

SERVICES_TO_CHECK = ("essayist-bot.service", "twidgest-bot.service")
YT_MAX_STALE_HOURS = 3.0
TW_POST_MAX_STALE_HOURS = 18.0
VPITCH_MAX_STALE_HOURS = 18.0
ESSVID_MAX_RUN_MINUTES = 25.0
MIN_DISK_FREE_PCT = 15.0
MIN_DISK_FREE_GB = 3.0
REALERT_SEC = 6 * 3600

_X_FETCH_OK_RE = re.compile(
    r"(?:Fetched [1-9][0-9]* (?:recent )?tweets for @"
    r"|Fetched & cached (?:timeline )?@[^:]+: [1-9][0-9]* tweets"
    r"|X guest(?: -> FxTwitter fallback)?: @[^ ]+ — постов: [1-9][0-9]*)"
)


@dataclass
class CheckResult:
    name: str
    ok: bool
    detail: str


def _parse_utc(raw: str | None) -> datetime | None:
    s = str(raw or "").strip()
    if not s:
        return None
    if s.endswith("Z"):
        s = s[:-1] + "+00:00"
    try:
        dt = datetime.fromisoformat(s)
    except ValueError:
        for fmt in ("%Y-%m-%d %H:%M:%S", "%Y-%m-%d %H:%M:%S.%f"):
            try:
                dt = datetime.strptime(s, fmt)
                break
            except ValueError:
                continue
        else:
            return None
    return dt.astimezone(timezone.utc) if dt.tzinfo else dt.replace(tzinfo=timezone.utc)


def _open_sqlite_ro(db_path: Path) -> sqlite3.Connection:
    conn = sqlite3.connect(f"file:{db_path}?mode=ro", uri=True, timeout=5.0)
    conn.row_factory = sqlite3.Row
    return conn


def _run_cmd(args: list[str], timeout_s: float = 10.0) -> tuple[int, str]:
    try:
        proc = subprocess.run(
            args,
            capture_output=True,
            text=True,
            timeout=timeout_s,
            check=False,
        )
        return proc.returncode, (proc.stdout or "").strip()
    except (OSError, subprocess.SubprocessError) as exc:
        return 1, str(exc)


def check_services(run_cmd: Callable[[list[str]], tuple[int, str]] = _run_cmd) -> CheckResult:
    down: list[str] = []
    for unit in SERVICES_TO_CHECK:
        rc, out = run_cmd(["systemctl", "is-active", unit])
        state = (out.splitlines()[0].strip() if out else f"rc={rc}")
        if state != "active":
            down.append(f"{unit}={state}")
    if down:
        return CheckResult("services", False, "не активны: " + ", ".join(down))
    return CheckResult("services", True, "essayist-bot + twidgest-bot active")


def check_youtube_sync(
    essayist_db: Path,
    *,
    now_utc: datetime,
    max_stale_hours: float = YT_MAX_STALE_HOURS,
) -> CheckResult:
    if not essayist_db.is_file():
        return CheckResult("youtube_sync", False, f"нет БД {essayist_db}")
    try:
        conn = _open_sqlite_ro(essayist_db)
        try:
            tables = {r[0] for r in conn.execute("SELECT name FROM sqlite_master WHERE type='table'")}
            latest_dt: datetime | None = None
            for tbl in ("youtube_video_metrics", "video_publications"):
                if tbl not in tables:
                    continue
                row = conn.execute(f"SELECT MAX(updated_at) AS mx FROM {tbl}").fetchone()
                cand = _parse_utc(row["mx"] if row else None)
                if cand is not None and (latest_dt is None or cand > latest_dt):
                    latest_dt = cand
        finally:
            conn.close()
    except sqlite3.Error as exc:
        return CheckResult("youtube_sync", False, f"ошибка SQLite: {exc}")

    if latest_dt is None:
        return CheckResult("youtube_sync", False, "в БД нет ни одного обновления метрик YouTube")
    age_h = (now_utc - latest_dt).total_seconds() / 3600.0
    if age_h > max_stale_hours:
        return CheckResult(
            "youtube_sync",
            False,
            f"статистика YouTube не обновлялась {age_h:.1f}ч (порог {max_stale_hours:.0f}ч; проверь API/OAuth)",
        )
    return CheckResult("youtube_sync", True, f"обновлена {age_h * 60:.0f} мин назад")


def check_twidgest_x(
    twidgest_db: Path,
    *,
    now_utc: datetime,
    run_cmd: Callable[[list[str]], tuple[int, str]] = _run_cmd,
    max_post_stale_hours: float = TW_POST_MAX_STALE_HOURS,
) -> CheckResult:
    problems: list[str] = []
    # 1) Проверяем, что X-коллектор за последние 6ч реально получил твиты
    rc, log_out = run_cmd(["journalctl", "-u", "twidgest-bot.service", "--since", "-6 hours", "--no-pager"])
    x_ok = bool(rc == 0 and _X_FETCH_OK_RE.search(log_out or ""))
    if not x_ok:
        # Запасной сигнал: если журнал пуст/ротировался, проверим недавнюю свежесть processed_tweets
        if twidgest_db.is_file():
            try:
                conn = _open_sqlite_ro(twidgest_db)
                try:
                    cols = {r[1] for r in conn.execute("PRAGMA table_info(processed_tweets)")}
                    ts_col = "processed_at" if "processed_at" in cols else ("created_at" if "created_at" in cols else "")
                    if ts_col:
                        row = conn.execute(f"SELECT MAX({ts_col}) AS mx FROM processed_tweets").fetchone()
                        p_dt = _parse_utc(row["mx"] if row else None)
                        if p_dt is not None and (now_utc - p_dt).total_seconds() <= 6 * 3600:
                            x_ok = True
                finally:
                    conn.close()
            except sqlite3.Error:
                pass
    if not x_ok:
        problems.append("за 6ч не видно ни одного собранного твита из X")

    # 2) Проверяем, что публикации в Telegram-канал не встали наглухо (>18ч)
    last_post_age_h: float | None = None
    if twidgest_db.is_file():
        try:
            conn = _open_sqlite_ro(twidgest_db)
            try:
                tables = {r[0] for r in conn.execute("SELECT name FROM sqlite_master WHERE type='table'")}
                if "post_log" in tables:
                    row = conn.execute("SELECT MAX(posted_at) AS mx FROM post_log").fetchone()
                    p_dt = _parse_utc(row["mx"] if row else None)
                    if p_dt is not None:
                        last_post_age_h = (now_utc - p_dt).total_seconds() / 3600.0
                        if last_post_age_h > max_post_stale_hours:
                            problems.append(f"нет постов в TG уже {last_post_age_h:.1f}ч (порог {max_post_stale_hours:.0f}ч)")
            finally:
                conn.close()
        except sqlite3.Error as exc:
            problems.append(f"ошибка twidgest.db: {exc}")

    if problems:
        return CheckResult("twidgest_x", False, "; ".join(problems))
    age_note = f", последний пост {last_post_age_h:.1f}ч назад" if last_post_age_h is not None else ""
    return CheckResult("twidgest_x", True, f"X-сбор идёт{age_note}")


def check_vpitch(
    essayist_db: Path,
    *,
    now_utc: datetime,
    max_stale_hours: float = VPITCH_MAX_STALE_HOURS,
) -> CheckResult:
    if not essayist_db.is_file():
        return CheckResult("vpitch", False, f"нет БД {essayist_db}")
    try:
        conn = _open_sqlite_ro(essayist_db)
        try:
            tables = {r[0] for r in conn.execute("SELECT name FROM sqlite_master WHERE type='table'")}
            if "settings" in tables:
                srow = conn.execute("SELECT value FROM settings WHERE key='video_pitch_enabled'").fetchone()
                if srow is not None and str(srow["value"]).strip() == "0":
                    return CheckResult("vpitch", True, "выключен в settings")
            if "video_pitch_batches" not in tables:
                return CheckResult("vpitch", False, "нет таблицы video_pitch_batches")
            row = conn.execute("SELECT MAX(created_at) AS mx FROM video_pitch_batches").fetchone()
            last_dt = _parse_utc(row["mx"] if row else None)
        finally:
            conn.close()
    except sqlite3.Error as exc:
        return CheckResult("vpitch", False, f"ошибка SQLite: {exc}")

    if last_dt is None:
        return CheckResult("vpitch", False, "ещё не было ни одного батча /vpitch")
    age_h = (now_utc - last_dt).total_seconds() / 3600.0
    if age_h > max_stale_hours:
        return CheckResult(
            "vpitch",
            False,
            f"авто-питчер /vpitch молчит {age_h:.1f}ч (порог {max_stale_hours:.0f}ч — пропущен слот 09:00/18:30 МСК)",
        )
    return CheckResult("vpitch", True, f"последний батч {age_h:.1f}ч назад")


def check_infra(
    *,
    now_utc: datetime,
    disk_path: str = "/",
    run_cmd: Callable[[list[str]], tuple[int, str]] = _run_cmd,
    disk_usage_fn: Callable[[str], Any] = shutil.disk_usage,
    min_free_pct: float = MIN_DISK_FREE_PCT,
    min_free_gb: float = MIN_DISK_FREE_GB,
    max_essvid_minutes: float = ESSVID_MAX_RUN_MINUTES,
) -> CheckResult:
    problems: list[str] = []
    # 1) Свободное место на диске
    du = disk_usage_fn(disk_path)
    total_b = max(1, int(du.total))
    free_b = int(du.free)
    free_pct = (free_b / total_b) * 100.0
    free_gb = free_b / (1024 ** 3)
    if free_pct < min_free_pct or free_gb < min_free_gb:
        problems.append(f"мало диска на {disk_path}: свободно {free_gb:.1f} ГБ ({free_pct:.1f}%)")

    # 2) Зависшие рендер-воркеры `essvid-*` > 25 мин
    rc, out = run_cmd(["systemctl", "list-units", "essvid-*", "--state=running,activating", "--no-legend", "--plain"])
    stuck: list[str] = []
    if rc == 0 and out:
        for line in out.splitlines():
            parts = line.split()
            if not parts:
                continue
            unit = parts[0]
            rc_t, ts_out = run_cmd(["systemctl", "show", unit, "-p", "ActiveEnterTimestamp", "--value"])
            if rc_t == 0 and ts_out:
                # Формат systemd: "Sun 2026-12-27 08:10:00 UTC"
                cleaned = re.sub(r"^[A-Za-z]{3}\s+", "", ts_out.strip()).replace(" UTC", "+00:00")
                started = _parse_utc(cleaned)
                if started is not None:
                    run_min = (now_utc - started).total_seconds() / 60.0
                    if run_min > max_essvid_minutes:
                        stuck.append(f"{unit} ({run_min:.0f}м)")
    if stuck:
        problems.append("зависшие рендеры: " + ", ".join(stuck))

    if problems:
        return CheckResult("infra", False, "; ".join(problems))
    return CheckResult("infra", True, f"диск {free_gb:.1f} ГБ ({free_pct:.0f}%), зависших рендеров нет")


def _load_env_file(path: Path) -> dict[str, str]:
    out: dict[str, str] = {}
    if not path.is_file():
        return out
    try:
        for raw in path.read_text("utf-8").splitlines():
            ln = raw.strip()
            if not ln or ln.startswith("#") or "=" not in ln:
                continue
            k, v = ln.split("=", 1)
            out[k.strip()] = v.strip().strip("'\"")
    except OSError:
        pass
    return out


def _send_telegram(text: str, *, env_file: Path = DEFAULT_ENV_FILE) -> bool:
    file_env = _load_env_file(env_file)
    token = (
        os.environ.get("BOT_TOKEN")
        or os.environ.get("TELEGRAM_BOT_TOKEN")
        or os.environ.get("ESSAYIST_BOT_TOKEN")
        or file_env.get("BOT_TOKEN")
        or file_env.get("TELEGRAM_BOT_TOKEN")
        or file_env.get("ESSAYIST_BOT_TOKEN")
        or ""
    ).strip()
    chat_id = (
        os.environ.get("ADMIN_ID")
        or os.environ.get("ADMIN_USER_ID")
        or os.environ.get("TELEGRAM_ADMIN_ID")
        or file_env.get("ADMIN_ID")
        or file_env.get("ADMIN_USER_ID")
        or file_env.get("TELEGRAM_ADMIN_ID")
        or "265715923"
    ).strip()
    if not token or not chat_id:
        print("healthcheck: BOT_TOKEN or ADMIN_ID not configured; skipping Telegram send", file=sys.stderr)
        return False
    url = f"https://api.telegram.org/bot{token}/sendMessage"
    data = urllib.parse.urlencode({"chat_id": chat_id, "text": text, "parse_mode": "HTML"}).encode("utf-8")
    req = urllib.request.Request(url, data=data, method="POST")
    with urllib.request.urlopen(req, timeout=12) as resp:
        return 200 <= resp.status < 300


def evaluate_and_notify(
    results: list[CheckResult],
    *,
    state_file: Path = DEFAULT_STATE_FILE,
    now_epoch: int | None = None,
    realert_sec: int = REALERT_SEC,
    dry_run: bool = False,
    send_fn: Callable[[str], bool] | None = None,
) -> dict[str, Any]:
    now_ts = int(now_epoch if now_epoch is not None else time.time())
    prev: dict[str, Any] = {"status": "ok", "last_alert_epoch": 0, "last_sig": ""}
    if state_file.is_file():
        try:
            loaded = json.loads(state_file.read_text("utf-8"))
            if isinstance(loaded, dict):
                prev.update(loaded)
        except (OSError, ValueError):
            pass

    failed = [r for r in results if not r.ok]
    action = "noop"
    message = ""
    new_state = dict(prev)

    if failed:
        sig = "|".join(sorted(r.name for r in failed))
        elapsed = now_ts - int(prev.get("last_alert_epoch") or 0)
        should_send = (prev.get("status") != "alert") or (sig != prev.get("last_sig")) or (elapsed >= realert_sec)
        if should_send:
            lines = ["🚨 <b>Конвейер: сбой healthcheck</b>", ""]
            for r in failed:
                lines.append(f"• <b>{r.name}</b>: {r.detail}")
            lines.append("")
            lines.append("<i>Повтор алерта — не чаще 1 раза в 6ч.</i>")
            message = "\n".join(lines)
            action = "alert"
            new_state = {
                "status": "alert",
                "last_alert_epoch": now_ts,
                "last_sig": sig,
                "last_problems": [f"{r.name}: {r.detail}" for r in failed],
            }
        else:
            action = "suppressed"
    else:
        if prev.get("status") == "alert":
            message = "✅ <b>Конвейер снова в норме:</b> все 5 проверок зелёные."
            action = "recovered"
        new_state = {"status": "ok", "last_alert_epoch": 0, "last_sig": "", "last_problems": []}

    sent = False
    if message:
        if dry_run:
            sent = False
        else:
            sender = send_fn or _send_telegram
            sent = bool(sender(message))

    if not dry_run:
        state_file.parent.mkdir(parents=True, exist_ok=True)
        tmp = state_file.with_suffix(".tmp")
        tmp.write_text(json.dumps(new_state, ensure_ascii=False, indent=2), encoding="utf-8")
        os.replace(tmp, state_file)

    return {
        "ok": not failed,
        "action": action,
        "sent": sent,
        "message": message,
        "checks": [{"name": r.name, "ok": r.ok, "detail": r.detail} for r in results],
    }


def run_all_checks(
    *,
    essayist_db: Path = DEFAULT_ESSAYIST_DB,
    twidgest_db: Path = DEFAULT_TWIDGEST_DB,
    now_utc: datetime | None = None,
    run_cmd: Callable[[list[str]], tuple[int, str]] = _run_cmd,
    disk_usage_fn: Callable[[str], Any] = shutil.disk_usage,
) -> list[CheckResult]:
    now = now_utc or datetime.now(timezone.utc)
    return [
        check_services(run_cmd=run_cmd),
        check_youtube_sync(essayist_db, now_utc=now),
        check_twidgest_x(twidgest_db, now_utc=now, run_cmd=run_cmd),
        check_vpitch(essayist_db, now_utc=now),
        check_infra(now_utc=now, run_cmd=run_cmd, disk_usage_fn=disk_usage_fn),
    ]


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description="Essayist + Twidgest pipeline healthcheck")
    ap.add_argument("--dry-run", action="store_true", help="Print status without sending Telegram or writing state")
    ap.add_argument("--json", action="store_true", help="Output JSON report")
    ap.add_argument("--essayist-db", type=Path, default=DEFAULT_ESSAYIST_DB)
    ap.add_argument("--twidgest-db", type=Path, default=DEFAULT_TWIDGEST_DB)
    ap.add_argument("--state-file", type=Path, default=DEFAULT_STATE_FILE)
    args = ap.parse_args(argv)

    results = run_all_checks(essayist_db=args.essayist_db, twidgest_db=args.twidgest_db)
    summary = evaluate_and_notify(results, state_file=args.state_file, dry_run=args.dry_run)
    if args.json:
        print(json.dumps(summary, ensure_ascii=False, indent=2))
    else:
        status_lbl = "OK" if summary["ok"] else "ALERT"
        parts = [f"{c['name']}={'OK' if c['ok'] else 'FAIL'}({c['detail']})" for c in summary["checks"]]
        print(f"pipeline_healthcheck [{status_lbl} action={summary['action']}]: " + " | ".join(parts))
        if args.dry_run and summary["message"]:
            print("[dry-run message]\n" + summary["message"])
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
