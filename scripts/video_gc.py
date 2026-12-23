#!/usr/bin/env python3
"""Безопасный мусоросборщик (GC) видеоартефактов для essayist-bot.

4-ступенчатая политика (никогда не трогает активные/редактируемые задачи из essayist.db,
свежие задачи, саму SQLite БД, код и фикстуры тестов):

1. Промежутки (scratch): для завершённых/отменённых задач старше `--scratch-hours` (2 ч)
   удаляет одноразовые промежуточные WAV (`pad_48k.wav`, `sfx_48k.wav`), staging-каталоги
   (`_stage_*`, `cartoon_overlays/`, `*.tmp.mp4`, `*.part`) и дубликат `en/final_en.mp4`
   (только если в корне джобы уже лежит непустой `final_en.mp4`).
   Для `cancelled` / `routed_essay` старше `--cancelled-hours` (24 ч) сразу чистит
   тяжёлые бинарники (`*.mp4`, `*.wav`, `*.mp3`, `veo_clips/`, `cartoon_cache/`, `keyframes/`).

2. Медиа-TTL (`--media-ttl-days`, по умолчанию 7 дней): для неактивных задач старше TTL
   (кроме последних `--keep-recent` свежих завершённых задач) удаляет тяжёлые медиафайлы
   (`*.mp4`, `*.wav`, `*.mp3`, `veo_clips/`, `cartoon_cache/`, `keyframes/`, `frames/`),
   сохраняя лёгкий архив метаданных (`script.json`, `story_data.json`, `world.js`,
   `contact_sheet_12.jpg` — `< 0.5 MB` на ролик).

3. Полная очистка (`--purge-days`, по умолчанию 30 дней): удаляет старые папки `job_*`
   целиком (строка в `essayist.db` со статистикой и расходами сохраняется).

4. Жёсткая квота (`--max-jobs-mb`, по умолчанию 1024 МБ): если `video_jobs/` всё ещё
   превышает лимит, постепенно чистит тяжёлые медиа от самых старых завершённых задач к
   новым (не трогая активные, редактируемые и последние `--keep-recent` свежих задач).
"""

from __future__ import annotations

import argparse
import filecmp
import json
import os
import shutil
import sqlite3
import sys
import time
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

# Синхронизировано с /root/essayist-bot/store.py
# Белый список состояний, которые разрешено чистить (всё остальное — включая новые/неизвестные
# статусы, `choose_format` и `orphan` — по умолчанию защищено от удаления!).
CLEANABLE_STATES = frozenset({"done", "failed", "cancelled", "routed_essay"})
CANCELLED_STATES = frozenset({"cancelled", "routed_essay"})

SCRATCH_FILES = ("pad_48k.wav", "sfx_48k.wav")
SCRATCH_GLOBS = ("*.tmp.mp4", "*.part")
SCRATCH_DIR_PREFIXES = ("_stage_",)
SCRATCH_DIRS = ("cartoon_overlays",)

HEAVY_MEDIA_EXTS = frozenset({".mp4", ".wav", ".mp3", ".mov", ".mkv", ".webm", ".avi"})
HEAVY_MEDIA_DIRS = (
    "veo_clips",
    "cartoon_cache",
    "cinema_cache",
    "truecrime_cache",
    "toon35_cache",
    "apocalypse_cache",
    "cartoon_overlays",
    "kenburns_clips",
    "keyframes",
    "cinema_stills",
    "truecrime_stills",
    "toon35_stills",
    "apocalypse_stills",
    "source_cards",
    "frames",
)
# Скачанное видео источника: при необходимости воркер загрузит его заново по ссылке
HEAVY_MEDIA_FILES = ("assets/evidence_video.mp4",)


@dataclass
class GCConfig:
    video_jobs_dir: Path = Path("/root/essayist-bot/video_jobs")
    db_path: Path = Path("/root/essayist-bot/essayist.db")
    scratch_hours: float = 2.0
    cancelled_hours: float = 24.0
    media_ttl_days: float = 7.0
    purge_days: float = 30.0
    max_jobs_mb: float = 1024.0
    keep_recent: int = 5
    clean_tmp: bool = True
    tmp_dir: Path = Path("/tmp")
    tmp_ttl_days: float = 3.0
    warn_free_gb: float = 5.0
    dry_run: bool = False


@dataclass
class GCStats:
    dry_run: bool
    jobs_scanned: int = 0
    jobs_skipped_active: int = 0
    scratch_bytes_freed: int = 0
    cancelled_bytes_freed: int = 0
    ttl_media_bytes_freed: int = 0
    purge_bytes_freed: int = 0
    quota_bytes_freed: int = 0
    tmp_bytes_freed: int = 0
    files_removed: int = 0
    dirs_removed: int = 0
    jobs_dir_before_mb: float = 0.0
    jobs_dir_after_mb: float = 0.0
    disk_free_gb: float = 0.0
    disk_used_pct: float = 0.0
    low_disk_warning: bool = False
    actions: list[str] = field(default_factory=list)
    _removed_paths: set[Path] = field(default_factory=set, repr=False)

    @property
    def total_bytes_freed(self) -> int:
        return (
            self.scratch_bytes_freed
            + self.cancelled_bytes_freed
            + self.ttl_media_bytes_freed
            + self.purge_bytes_freed
            + self.quota_bytes_freed
            + self.tmp_bytes_freed
        )

    def to_dict(self) -> dict[str, Any]:
        return {
            "dry_run": self.dry_run,
            "jobs_scanned": self.jobs_scanned,
            "jobs_skipped_active": self.jobs_skipped_active,
            "total_freed_mb": round(self.total_bytes_freed / (1024 * 1024), 2),
            "breakdown_mb": {
                "scratch": round(self.scratch_bytes_freed / (1024 * 1024), 2),
                "cancelled": round(self.cancelled_bytes_freed / (1024 * 1024), 2),
                "ttl_media": round(self.ttl_media_bytes_freed / (1024 * 1024), 2),
                "purge": round(self.purge_bytes_freed / (1024 * 1024), 2),
                "quota": round(self.quota_bytes_freed / (1024 * 1024), 2),
                "tmp": round(self.tmp_bytes_freed / (1024 * 1024), 2),
            },
            "files_removed": self.files_removed,
            "dirs_removed": self.dirs_removed,
            "jobs_dir_before_mb": round(self.jobs_dir_before_mb, 2),
            "jobs_dir_after_mb": round(self.jobs_dir_after_mb, 2),
            "disk_free_gb": round(self.disk_free_gb, 2),
            "disk_used_pct": round(self.disk_used_pct, 1),
            "low_disk_warning": self.low_disk_warning,
            "actions_count": len(self.actions),
        }


def _safe_within(path: Path, root: Path) -> bool:
    try:
        if path.is_symlink():
            return False
        rp = path.resolve()
        rr = root.resolve()
        return rp != rr and rp.is_relative_to(rr)
    except OSError:
        return False


def _path_size_bytes(path: Path) -> int:
    try:
        if path.is_symlink():
            return 0
        if path.is_file():
            return path.stat().st_size
        total = 0
        for dirpath, _dirnames, filenames in os.walk(path, followlinks=False):
            for fn in filenames:
                fp = Path(dirpath) / fn
                try:
                    if not fp.is_symlink():
                        total += fp.stat().st_size
                except OSError:
                    pass
        return total
    except OSError:
        return 0


def _latest_mtime(path: Path) -> float:
    latest = 0.0
    try:
        latest = max(latest, path.stat().st_mtime)
        if path.is_dir():
            for dirpath, _dirnames, filenames in os.walk(path, followlinks=False):
                try:
                    latest = max(latest, Path(dirpath).stat().st_mtime)
                except OSError:
                    pass
                for fn in filenames:
                    try:
                        latest = max(latest, (Path(dirpath) / fn).stat().st_mtime)
                    except OSError:
                        pass
    except OSError:
        pass
    return latest


def _parse_iso_ts(val: str | None) -> float | None:
    if not val:
        return None
    try:
        dt = datetime.fromisoformat(str(val).replace("Z", "+00:00"))
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=timezone.utc)
        return dt.timestamp()
    except ValueError:
        return None


def _load_db_jobs(db_path: Path) -> dict[int, dict[str, Any]]:
    """Читает `video_jobs` в строго read-only режиме (fail-safe при отсутствии или ошибке БД)."""
    if not db_path.is_file():
        return {-1: {"db_error": True, "reason": "missing_db"}}
    out: dict[int, dict[str, Any]] = {}
    try:
        conn = sqlite3.connect(f"file:{db_path}?mode=ro", uri=True, timeout=5.0)
        try:
            cur = conn.execute("SELECT id, state, updated_at, work_dir FROM video_jobs")
            for row in cur.fetchall():
                out[int(row[0])] = {
                    "id": int(row[0]),
                    "state": str(row[1] or ""),
                    "updated_ts": _parse_iso_ts(row[2]),
                    "work_dir": str(row[3] or ""),
                }
        finally:
            conn.close()
    except sqlite3.Error:
        return {-1: {"db_error": True, "reason": "sqlite_error"}}
    return out


def _recheck_job_cleanable(db_path: Path, job_id: int, allowed_states: frozenset[str]) -> bool:
    """Перепроверяет актуальный статус задачи в БД прямо перед удалением (защита от гонки с ботом)."""
    if not db_path.is_file():
        return False
    try:
        conn = sqlite3.connect(f"file:{db_path}?mode=ro", uri=True, timeout=3.0)
        try:
            row = conn.execute("SELECT state FROM video_jobs WHERE id=?", (int(job_id),)).fetchone()
            return bool(row and str(row[0] or "") in allowed_states)
        finally:
            conn.close()
    except sqlite3.Error:
        return False


def _job_id_from_dirname(name: str) -> int | None:
    if not name.startswith("job_"):
        return None
    tail = name[4:]
    return int(tail) if tail.isdigit() else None


def _already_removed(path: Path, removed: set[Path]) -> bool:
    if path in removed:
        return True
    for p in removed:
        try:
            if path.is_relative_to(p):
                return True
        except ValueError:
            pass
    return False


def _remove_file(path: Path, root: Path, cfg: GCConfig, stats: GCStats, tag: str) -> int:
    if not path.is_file() or not _safe_within(path, root):
        return 0
    if cfg.dry_run and _already_removed(path, stats._removed_paths):
        return 0
    sz = _path_size_bytes(path)
    if not cfg.dry_run:
        try:
            path.unlink()
        except OSError:
            return 0
    else:
        stats._removed_paths.add(path)
    stats.files_removed += 1
    stats.actions.append(f"[{tag}] rm file {path} ({sz / 1048576:.2f} MB)")
    return sz


def _remove_dir(path: Path, root: Path, cfg: GCConfig, stats: GCStats, tag: str) -> int:
    if not path.is_dir() or not _safe_within(path, root):
        return 0
    if cfg.dry_run and _already_removed(path, stats._removed_paths):
        return 0
    sz = 0
    for dirpath, _dirnames, filenames in os.walk(path, followlinks=False):
        for fn in filenames:
            fp = Path(dirpath) / fn
            if not fp.is_symlink() and (not cfg.dry_run or not _already_removed(fp, stats._removed_paths)):
                try:
                    sz += fp.stat().st_size
                except OSError:
                    pass
    if not cfg.dry_run:
        try:
            shutil.rmtree(path)
        except OSError:
            # Пересчитываем реально освобождённое при частичной ошибке
            rem = _path_size_bytes(path) if path.exists() else 0
            return max(0, sz - rem)
    else:
        stats._removed_paths.add(path)
    stats.dirs_removed += 1
    stats.actions.append(f"[{tag}] rm dir {path} ({sz / 1048576:.2f} MB)")
    return sz


def _clean_scratch_in_job(job_dir: Path, root: Path, cfg: GCConfig, stats: GCStats) -> int:
    freed = 0
    # 1. В корне джобы и в en/
    for sub in (job_dir, job_dir / "en"):
        if not sub.is_dir() or sub.is_symlink():
            continue
        for fn in SCRATCH_FILES:
            freed += _remove_file(sub / fn, root, cfg, stats, "scratch")
        for pattern in SCRATCH_GLOBS:
            for p in sub.glob(pattern):
                freed += _remove_file(p, root, cfg, stats, "scratch")
        for dname in SCRATCH_DIRS:
            freed += _remove_dir(sub / dname, root, cfg, stats, "scratch")
        for child in list(sub.iterdir()):
            if child.is_dir() and any(child.name.startswith(pref) for pref in SCRATCH_DIR_PREFIXES):
                freed += _remove_dir(child, root, cfg, stats, "scratch")

    # 2. Дубликат en/final_en.mp4 (только при точном байтовом совпадении с корневым final_en.mp4)
    root_en = job_dir / "final_en.mp4"
    nested_en = job_dir / "en" / "final_en.mp4"
    if (
        root_en.is_file()
        and nested_en.is_file()
        and _path_size_bytes(root_en) > 0
        and filecmp.cmp(str(root_en), str(nested_en), shallow=False)
    ):
        freed += _remove_file(nested_en, root, cfg, stats, "scratch-dedup")
    return freed


def _clean_heavy_media_in_job(job_dir: Path, root: Path, cfg: GCConfig, stats: GCStats, tag: str) -> int:
    freed = 0
    for sub in (job_dir, job_dir / "en"):
        if not sub.is_dir() or sub.is_symlink():
            continue
        for dname in HEAVY_MEDIA_DIRS:
            freed += _remove_dir(sub / dname, root, cfg, stats, tag)
        for fname in HEAVY_MEDIA_FILES:
            freed += _remove_file(sub / fname, root, cfg, stats, tag)
        for child in list(sub.iterdir()):
            if child.is_dir() and any(child.name.startswith(pref) for pref in SCRATCH_DIR_PREFIXES):
                freed += _remove_dir(child, root, cfg, stats, tag)
            elif child.is_file() and child.suffix.lower() in HEAVY_MEDIA_EXTS:
                freed += _remove_file(child, root, cfg, stats, tag)
    return freed


def _clean_stale_tmp(cfg: GCConfig, stats: GCStats, now_ts: float) -> int:
    freed = 0
    if not cfg.clean_tmp or not cfg.tmp_dir.is_dir():
        return 0
    cutoff = now_ts - cfg.tmp_ttl_days * 86400.0
    prefixes = ("pytest-of-", "term-test-")
    for entry in list(cfg.tmp_dir.iterdir()):
        if not entry.is_dir() or entry.is_symlink():
            continue
        if not any(entry.name.startswith(p) for p in prefixes):
            continue
        if _latest_mtime(entry) < cutoff:
            freed += _remove_dir(entry, cfg.tmp_dir, cfg, stats, "tmp")
    return freed


def run_gc(cfg: GCConfig, now_ts: float | None = None) -> GCStats:
    now = float(time.time() if now_ts is None else now_ts)
    stats = GCStats(dry_run=cfg.dry_run)

    root = cfg.video_jobs_dir
    if not root.is_dir():
        return stats

    db_jobs = _load_db_jobs(cfg.db_path)
    if -1 in db_jobs:
        raise RuntimeError(f"Fail-safe abort: cannot read SQLite DB {cfg.db_path}")

    stats.jobs_dir_before_mb = _path_size_bytes(root) / (1024 * 1024)

    # Собираем все директории job_* с их статусом, временем и размером
    job_dirs = [
        entry for entry in sorted(root.iterdir(), key=lambda p: p.name)
        if entry.is_dir() and not entry.is_symlink() and _job_id_from_dirname(entry.name) is not None
    ]
    if job_dirs and not db_jobs:
        raise RuntimeError(f"Fail-safe abort: DB {cfg.db_path} has 0 video_jobs while {len(job_dirs)} job dirs exist")

    candidates: list[dict[str, Any]] = []
    for entry in job_dirs:
        jid = _job_id_from_dirname(entry.name)
        assert jid is not None
        stats.jobs_scanned += 1
        meta = db_jobs.get(jid)
        if not meta:
            # Сирота без записи в БД — по умолчанию не трогаем (fail-safe!)
            stats.jobs_skipped_active += 1
            continue
        state = str(meta["state"])
        fs_mtime = _latest_mtime(entry)
        db_ts = meta["updated_ts"] if meta.get("updated_ts") else 0.0
        eff_ts = max(fs_mtime, float(db_ts))
        age_s = max(0.0, now - eff_ts)

        if state not in CLEANABLE_STATES:
            stats.jobs_skipped_active += 1
            continue

        candidates.append({
            "id": jid,
            "path": entry,
            "state": state,
            "eff_ts": eff_ts,
            "age_s": age_s,
            "size_b": _path_size_bytes(entry),
            "purged": False,
        })

    # Последние N свежих завершённых/неотменённых задач защищены от Ступеней 2–4 (но не от Ступени 1!)
    non_cancelled_sorted = sorted(
        [c for c in candidates if c["state"] not in CANCELLED_STATES],
        key=lambda c: (c["eff_ts"], c["id"]),
        reverse=True,
    )
    keep_recent_ids = {c["id"] for c in non_cancelled_sorted[: max(0, cfg.keep_recent)]}

    # --- Ступень 1: промежутки (scratch) и отменённые задачи ---
    for c in candidates:
        if c["age_s"] >= cfg.scratch_hours * 3600.0:
            if not cfg.dry_run and not _recheck_job_cleanable(cfg.db_path, c["id"], CLEANABLE_STATES):
                stats.jobs_skipped_active += 1
                continue
            freed = _clean_scratch_in_job(c["path"], root, cfg, stats)
            stats.scratch_bytes_freed += freed
            c["size_b"] = max(0, c["size_b"] - freed)

        if c["state"] in CANCELLED_STATES and c["age_s"] >= cfg.cancelled_hours * 3600.0:
            if not cfg.dry_run and not _recheck_job_cleanable(cfg.db_path, c["id"], CANCELLED_STATES):
                stats.jobs_skipped_active += 1
                continue
            freed = _clean_heavy_media_in_job(c["path"], root, cfg, stats, "cancelled")
            stats.cancelled_bytes_freed += freed
            c["size_b"] = max(0, c["size_b"] - freed)

    # --- Ступень 2 & 3: TTL медиа (7 дней) и полная зачистка (30 дней) ---
    for c in candidates:
        if c["id"] in keep_recent_ids:
            continue
        if c["age_s"] >= cfg.purge_days * 86400.0:
            if not cfg.dry_run and not _recheck_job_cleanable(cfg.db_path, c["id"], CLEANABLE_STATES):
                continue
            freed = _remove_dir(c["path"], root, cfg, stats, "purge")
            stats.purge_bytes_freed += freed
            c["size_b"] = max(0, c["size_b"] - freed)
            c["purged"] = True
        elif c["age_s"] >= cfg.media_ttl_days * 86400.0:
            if not cfg.dry_run and not _recheck_job_cleanable(cfg.db_path, c["id"], CLEANABLE_STATES):
                continue
            freed = _clean_heavy_media_in_job(c["path"], root, cfg, stats, "ttl-media")
            stats.ttl_media_bytes_freed += freed
            c["size_b"] = max(0, c["size_b"] - freed)

    # --- Ступень 4: Жёсткая квота (max_jobs_mb) от старых к новым ---
    current_total_b = max(
        0,
        int(stats.jobs_dir_before_mb * 1024 * 1024)
        - (
            stats.scratch_bytes_freed
            + stats.cancelled_bytes_freed
            + stats.ttl_media_bytes_freed
            + stats.purge_bytes_freed
        ),
    )
    cap_b = int(cfg.max_jobs_mb * 1024 * 1024)
    if cap_b > 0 and current_total_b > cap_b:
        oldest_first = sorted(
            [c for c in candidates if not c["purged"] and c["id"] not in keep_recent_ids],
            key=lambda c: (c["eff_ts"], c["id"]),
        )
        # Проход 4A: чистим тяжёлые медиа, сохраняя JSON и contact_sheet_12.jpg
        for c in oldest_first:
            if current_total_b <= cap_b:
                break
            if c["age_s"] < cfg.scratch_hours * 3600.0:
                continue
            if not cfg.dry_run and not _recheck_job_cleanable(cfg.db_path, c["id"], CLEANABLE_STATES):
                continue
            freed = _clean_heavy_media_in_job(c["path"], root, cfg, stats, "quota-media")
            stats.quota_bytes_freed += freed
            c["size_b"] = max(0, c["size_b"] - freed)
            current_total_b = max(0, current_total_b - freed)

        # Проход 4B: если даже без тяжёлых медиа всё ещё выше квоты — удаляем самые старые папки целиком
        for c in oldest_first:
            if current_total_b <= cap_b:
                break
            if c["age_s"] < cfg.cancelled_hours * 3600.0:
                continue
            if not cfg.dry_run and not _recheck_job_cleanable(cfg.db_path, c["id"], CLEANABLE_STATES):
                continue
            freed = _remove_dir(c["path"], root, cfg, stats, "quota-purge")
            stats.quota_bytes_freed += freed
            c["size_b"] = max(0, c["size_b"] - freed)
            c["purged"] = True
            current_total_b = max(0, current_total_b - freed)

    # --- Бонус: протухший временный мусор в /tmp ---
    stats.tmp_bytes_freed = _clean_stale_tmp(cfg, stats, now)

    if cfg.dry_run:
        freed_jobs_mb = (
            stats.scratch_bytes_freed
            + stats.cancelled_bytes_freed
            + stats.ttl_media_bytes_freed
            + stats.purge_bytes_freed
            + stats.quota_bytes_freed
        ) / (1024 * 1024)
        stats.jobs_dir_after_mb = max(0.0, stats.jobs_dir_before_mb - freed_jobs_mb)
    else:
        stats.jobs_dir_after_mb = _path_size_bytes(root) / (1024 * 1024)

    du = shutil.disk_usage(root)
    stats.disk_free_gb = du.free / (1024 ** 3)
    stats.disk_used_pct = (du.used / max(1, du.total)) * 100.0
    stats.low_disk_warning = stats.disk_free_gb < cfg.warn_free_gb
    return stats


def _notify_low_disk_telegram(stats: GCStats, env_path: Path) -> bool:
    """Отправляет 1 короткий алерт админу в Telegram, только если свободного места < порога."""
    if not env_path.is_file():
        return False
    env: dict[str, str] = {}
    for ln in env_path.read_text("utf-8", errors="ignore").splitlines():
        ln = ln.strip()
        if ln and not ln.startswith("#") and "=" in ln:
            k, v = ln.split("=", 1)
            env[k.strip()] = v.strip().strip('"').strip("'")
    token = env.get("TELEGRAM_BOT_TOKEN", "")
    chat_id = env.get("ADMIN_USER_ID", "")
    if not token or not chat_id:
        return False
    import urllib.parse
    import urllib.request

    msg = (
        f"⚠️ Мало места на диске VPS!\n"
        f"• Свободно: {stats.disk_free_gb:.2f} ГБ (занято {stats.disk_used_pct:.1f}%)\n"
        f"• video_jobs после GC: {stats.jobs_dir_after_mb:.1f} МБ "
        f"(освобождено {stats.total_bytes_freed / 1048576:.1f} МБ)"
    )
    data = urllib.parse.urlencode({"chat_id": chat_id, "text": msg}).encode("utf-8")
    req = urllib.request.Request(
        f"https://api.telegram.org/bot{token}/sendMessage",
        data=data,
        method="POST",
    )
    try:
        with urllib.request.urlopen(req, timeout=15) as resp:
            return resp.status == 200
    except Exception:
        return False


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description="Safe garbage collector for essayist-bot video_jobs.")
    ap.add_argument("--video-jobs-dir", type=Path, default=Path("/root/essayist-bot/video_jobs"))
    ap.add_argument("--db-path", type=Path, default=Path("/root/essayist-bot/essayist.db"))
    ap.add_argument("--scratch-hours", type=float, default=2.0)
    ap.add_argument("--cancelled-hours", type=float, default=24.0)
    ap.add_argument("--media-ttl-days", type=float, default=7.0)
    ap.add_argument("--purge-days", type=float, default=30.0)
    ap.add_argument("--max-jobs-mb", type=float, default=1024.0)
    ap.add_argument("--keep-recent", type=int, default=5)
    ap.add_argument("--no-clean-tmp", action="store_true")
    ap.add_argument("--tmp-ttl-days", type=float, default=3.0)
    ap.add_argument("--warn-free-gb", type=float, default=5.0)
    ap.add_argument("--notify-low-disk", action="store_true")
    ap.add_argument("--env-path", type=Path, default=Path("/root/essayist-bot/.env"))
    ap.add_argument("--dry-run", action="store_true")
    ap.add_argument("--verbose", action="store_true")
    args = ap.parse_args(argv)

    cfg = GCConfig(
        video_jobs_dir=args.video_jobs_dir,
        db_path=args.db_path,
        scratch_hours=args.scratch_hours,
        cancelled_hours=args.cancelled_hours,
        media_ttl_days=args.media_ttl_days,
        purge_days=args.purge_days,
        max_jobs_mb=args.max_jobs_mb,
        keep_recent=args.keep_recent,
        clean_tmp=not args.no_clean_tmp,
        tmp_ttl_days=args.tmp_ttl_days,
        warn_free_gb=args.warn_free_gb,
        dry_run=args.dry_run,
    )
    stats = run_gc(cfg)
    payload = stats.to_dict()
    if args.verbose:
        payload["actions"] = stats.actions
    print(json.dumps(payload, ensure_ascii=False))
    if stats.low_disk_warning:
        print(
            f"WARN: low disk space ({stats.disk_free_gb:.2f} GB free, {stats.disk_used_pct:.1f}% used)",
            file=sys.stderr,
        )
        if args.notify_low_disk and not cfg.dry_run:
            _notify_low_disk_telegram(stats, args.env_path)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
