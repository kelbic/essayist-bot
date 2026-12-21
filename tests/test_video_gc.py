"""Unit-тесты безопасного мусоросборщика видеоартефактов (`scripts/video_gc.py`)."""

from __future__ import annotations

import os
import sqlite3
import sys
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest

sys.path.insert(0, "/root/essayist-bot")
from scripts import video_gc as gc


def _init_db(db_path: Path, rows: list[tuple[int, str, float, Path]]) -> None:
    conn = sqlite3.connect(str(db_path))
    conn.execute(
        """
        CREATE TABLE video_jobs (
            id INTEGER PRIMARY KEY,
            state TEXT NOT NULL,
            updated_at TEXT NOT NULL,
            work_dir TEXT NOT NULL
        )
        """
    )
    for jid, state, ts, wd in rows:
        iso = datetime.fromtimestamp(ts, tz=timezone.utc).isoformat()
        conn.execute(
            "INSERT INTO video_jobs(id, state, updated_at, work_dir) VALUES (?, ?, ?, ?)",
            (jid, state, iso, str(wd)),
        )
    conn.commit()
    conn.close()


def _write_sized(path: Path, size_kb: int, mtime: float) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(b"x" * (size_kb * 1024))
    os.utime(path, (mtime, mtime))
    return path


def _set_tree_mtime(root: Path, mtime: float) -> None:
    for dirpath, _dirnames, filenames in os.walk(root, topdown=False):
        for fn in filenames:
            os.utime(Path(dirpath) / fn, (mtime, mtime))
        os.utime(dirpath, (mtime, mtime))


def _make_standard_job(jobs_dir: Path, jid: int, mtime: float, with_en: bool = False) -> Path:
    jd = jobs_dir / f"job_{jid}"
    jd.mkdir(parents=True, exist_ok=True)
    _write_sized(jd / "pad_48k.wav", 400, mtime)
    _write_sized(jd / "sfx_48k.wav", 400, mtime)
    _write_sized(jd / "voice_clean_48k.wav", 500, mtime)
    _write_sized(jd / "master_48k.wav", 500, mtime)
    _write_sized(jd / f"essayist_video_{jid}.mp4", 1000, mtime)
    _write_sized(jd / "script.json", 8, mtime)
    _write_sized(jd / "world.js", 12, mtime)
    _write_sized(jd / "contact_sheet_12.jpg", 60, mtime)
    _write_sized(jd / "_stage_preview" / "tmp.wav", 200, mtime)
    if with_en:
        _write_sized(jd / "final_en.mp4", 900, mtime)
        _write_sized(jd / "en" / "final_en.mp4", 900, mtime)
        _write_sized(jd / "en" / "pad_48k.wav", 300, mtime)
        _write_sized(jd / "en" / "sfx_48k.wav", 300, mtime)
        _write_sized(jd / "en" / "master_48k.wav", 400, mtime)
    _set_tree_mtime(jd, mtime)
    return jd


def test_protects_active_and_fresh_jobs_and_cleans_scratch(tmp_path: Path) -> None:
    now = 1_800_000_000.0
    jobs_dir = tmp_path / "video_jobs"
    db_path = tmp_path / "essayist.db"

    j_active = _make_standard_job(jobs_dir, 1, now - 48 * 3600)   # rendering -> NEVER touch
    j_edit = _make_standard_job(jobs_dir, 2, now - 48 * 3600)     # preview_ready -> NEVER touch
    j_fresh = _make_standard_job(jobs_dir, 3, now - 1800)         # done 30 min ago -> < scratch_hours
    j_done = _make_standard_job(jobs_dir, 4, now - 4 * 3600, with_en=True)  # done 4h ago -> scratch only

    _init_db(
        db_path,
        [
            (1, "rendering", now - 48 * 3600, j_active),
            (2, "preview_ready", now - 48 * 3600, j_edit),
            (3, "done", now - 1800, j_fresh),
            (4, "done", now - 4 * 3600, j_done),
        ],
    )

    cfg = gc.GCConfig(
        video_jobs_dir=jobs_dir,
        db_path=db_path,
        scratch_hours=2.0,
        cancelled_hours=24.0,
        media_ttl_days=7.0,
        purge_days=30.0,
        max_jobs_mb=1024.0,
        keep_recent=5,
        clean_tmp=False,
        dry_run=False,
    )
    stats = gc.run_gc(cfg, now_ts=now)

    assert stats.jobs_skipped_active == 2
    # Активная, редактируемая и свежая джобы полностью нетронуты
    assert (j_active / "pad_48k.wav").is_file()
    assert (j_edit / "pad_48k.wav").is_file()
    assert (j_fresh / "pad_48k.wav").is_file()

    # В done 4h удалены ТОЛЬКО промежутки и дубль en/final_en.mp4; голос и финальные MP4 на месте!
    assert not (j_done / "pad_48k.wav").exists()
    assert not (j_done / "sfx_48k.wav").exists()
    assert not (j_done / "_stage_preview").exists()
    assert not (j_done / "en" / "pad_48k.wav").exists()
    assert not (j_done / "en" / "final_en.mp4").exists()
    assert (j_done / "final_en.mp4").is_file()
    assert (j_done / "essayist_video_4.mp4").is_file()
    assert (j_done / "voice_clean_48k.wav").is_file()
    assert (j_done / "master_48k.wav").is_file()
    assert (j_done / "script.json").is_file()


def test_ttl_media_purge_and_cancelled_cleanup(tmp_path: Path) -> None:
    now = 1_800_000_000.0
    jobs_dir = tmp_path / "video_jobs"
    db_path = tmp_path / "essayist.db"

    j_cancel = _make_standard_job(jobs_dir, 10, now - 30 * 3600)        # cancelled 30h -> heavy stripped
    j_old_media = _make_standard_job(jobs_dir, 11, now - 10 * 86400)    # done 10d -> media stripped, meta kept
    j_ancient = _make_standard_job(jobs_dir, 12, now - 35 * 86400)      # done 35d -> purged completely
    j_recent = _make_standard_job(jobs_dir, 13, now - 12 * 86400)       # keep_recent=1 -> preserved!

    _init_db(
        db_path,
        [
            (10, "cancelled", now - 30 * 3600, j_cancel),
            (11, "done", now - 10 * 86400, j_old_media),
            (12, "done", now - 35 * 86400, j_ancient),
            (13, "done", now - 8 * 86400, j_recent),  # самый свежий из done -> защищён keep_recent=1
        ],
    )
    _set_tree_mtime(j_recent, now - 8 * 86400)

    # Сначала dry-run не должен ничего удалять, но должен вернуть ту же сумму байт
    cfg_dry = gc.GCConfig(
        video_jobs_dir=jobs_dir,
        db_path=db_path,
        keep_recent=1,
        clean_tmp=False,
        dry_run=True,
    )
    dry_stats = gc.run_gc(cfg_dry, now_ts=now)
    assert (j_ancient / "essayist_video_12.mp4").is_file()
    assert (j_old_media / "essayist_video_11.mp4").is_file()

    cfg_real = gc.GCConfig(
        video_jobs_dir=jobs_dir,
        db_path=db_path,
        keep_recent=1,
        clean_tmp=False,
        dry_run=False,
    )
    real_stats = gc.run_gc(cfg_real, now_ts=now)
    assert dry_stats.total_bytes_freed == real_stats.total_bytes_freed

    # cancelled 30h: медиа удалены, JSON остался
    assert not (j_cancel / "essayist_video_10.mp4").exists()
    assert not (j_cancel / "voice_clean_48k.wav").exists()
    assert (j_cancel / "script.json").is_file()

    # done 10d: медиа удалены, архив (script.json + contact_sheet_12.jpg + world.js) остался
    assert not (j_old_media / "essayist_video_11.mp4").exists()
    assert not (j_old_media / "master_48k.wav").exists()
    assert (j_old_media / "script.json").is_file()
    assert (j_old_media / "contact_sheet_12.jpg").is_file()

    # done 35d: папка удалена целиком
    assert not j_ancient.exists()

    # keep_recent=1 защитил самую свежую done (j_recent), удалив только её scratch!
    assert (j_recent / "essayist_video_13.mp4").is_file()
    assert not (j_recent / "pad_48k.wav").exists()


def test_quota_cap_trims_oldest_jobs_preserving_keep_recent(tmp_path: Path) -> None:
    now = 1_800_000_000.0
    jobs_dir = tmp_path / "video_jobs"
    db_path = tmp_path / "essayist.db"

    rows = []
    # 4 свежих done-джобов (1 день назад), по ~2 МБ без scratch -> итого ~8 МБ; ставим квоту 5 МБ и keep_recent=2
    for idx in range(1, 5):
        ts = now - (5 - idx) * 3600 * 6
        jd = _make_standard_job(jobs_dir, idx, ts)
        rows.append((idx, "done", ts, jd))
    _init_db(db_path, rows)

    cfg = gc.GCConfig(
        video_jobs_dir=jobs_dir,
        db_path=db_path,
        max_jobs_mb=5.0,
        keep_recent=2,
        clean_tmp=False,
        dry_run=False,
    )
    stats = gc.run_gc(cfg, now_ts=now)

    assert stats.quota_bytes_freed > 0
    assert stats.jobs_dir_after_mb <= 5.0
    # Самая старая (job_1) потеряла тяжёлый mp4, а 2 самые свежие (job_3, job_4) полностью целы!
    assert not (jobs_dir / "job_1" / "essayist_video_1.mp4").exists()
    assert (jobs_dir / "job_1" / "contact_sheet_12.jpg").is_file()
    assert (jobs_dir / "job_3" / "essayist_video_3.mp4").is_file()
    assert (jobs_dir / "job_4" / "essayist_video_4.mp4").is_file()


def test_stale_tmp_cleanup_and_corrupt_db_failsafe(tmp_path: Path) -> None:
    now = 1_800_000_000.0
    jobs_dir = tmp_path / "video_jobs"
    jobs_dir.mkdir()
    fake_tmp = tmp_path / "tmp_root"
    old_pytest = _write_sized(fake_tmp / "pytest-of-root" / "a.bin", 128, now - 5 * 86400).parent
    _set_tree_mtime(old_pytest, now - 5 * 86400)
    fresh_pytest = _write_sized(fake_tmp / "pytest-of-live" / "b.bin", 128, now - 3600).parent
    _set_tree_mtime(fresh_pytest, now - 3600)
    unrelated = _write_sized(fake_tmp / "keep-me" / "c.bin", 128, now - 10 * 86400).parent
    _set_tree_mtime(unrelated, now - 10 * 86400)

    db_path = tmp_path / "essayist.db"
    _init_db(db_path, [])

    stats = gc.run_gc(
        gc.GCConfig(
            video_jobs_dir=jobs_dir,
            db_path=db_path,
            clean_tmp=True,
            tmp_dir=fake_tmp,
            tmp_ttl_days=3.0,
        ),
        now_ts=now,
    )
    assert stats.tmp_bytes_freed > 0
    assert not old_pytest.exists()
    assert fresh_pytest.is_dir()
    assert unrelated.is_dir()

    # Битая БД -> fail-safe прерывание без удаления файлов
    bad_db = tmp_path / "corrupt.db"
    bad_db.write_text("not sqlite")
    with pytest.raises(RuntimeError, match="Fail-safe abort"):
        gc.run_gc(gc.GCConfig(video_jobs_dir=jobs_dir, db_path=bad_db, clean_tmp=False), now_ts=now)

    # Отсутствующая БД -> fail-safe прерывание
    with pytest.raises(RuntimeError, match="Fail-safe abort"):
        gc.run_gc(gc.GCConfig(video_jobs_dir=jobs_dir, db_path=tmp_path / "missing.db", clean_tmp=False), now_ts=now)

    # Неизвестное (будущее) состояние в БД и сироты без записи защищены по белому списку!
    j_unk = _make_standard_job(jobs_dir, 91, now - 40 * 86400)
    j_orph = _make_standard_job(jobs_dir, 92, now - 40 * 86400)
    db2 = tmp_path / "essayist_allowlist.db"
    _init_db(db2, [(91, "future_new_state", now - 40 * 86400, j_unk)])
    st2 = gc.run_gc(gc.GCConfig(video_jobs_dir=jobs_dir, db_path=db2, clean_tmp=False), now_ts=now)
    assert st2.jobs_skipped_active == 2
    assert (j_unk / "essayist_video_91.mp4").is_file()
    assert (j_orph / "essayist_video_92.mp4").is_file()


def test_six_scene_story_media_cleanup_01_to_06(tmp_path: Path) -> None:
    """Проверяет полную очистку кадров и клипов `01..06` для 6-сценного режима `📖 История ~40с`."""
    now = 1_800_000_000.0
    jobs_dir = tmp_path / "video_jobs"
    db_path = tmp_path / "essayist.db"
    jd = _make_standard_job(jobs_dir, 60, now - 10 * 86400)
    for idx in range(1, 7):
        _write_sized(jd / "keyframes" / f"kf_{idx:02d}.jpg", 96, now - 10 * 86400)
        _write_sized(jd / "cinema_stills" / f"cinema_{idx:02d}.jpg", 96, now - 10 * 86400)
        _write_sized(jd / "truecrime_stills" / f"truecrime_{idx:02d}.jpg", 96, now - 10 * 86400)
        _write_sized(jd / "veo_clips" / f"veo_{idx:02d}.mp4", 512, now - 10 * 86400)
        _write_sized(jd / "kenburns_clips" / f"kb_{idx:02d}.mp4", 256, now - 10 * 86400)
        _write_sized(jd / "truecrime_cache" / f"hash_{idx:02d}.jpg", 96, now - 10 * 86400)
    _set_tree_mtime(jd, now - 10 * 86400)
    _init_db(db_path, [(60, "done", now - 10 * 86400, jd)])

    stats = gc.run_gc(
        gc.GCConfig(
            video_jobs_dir=jobs_dir,
            db_path=db_path,
            media_ttl_days=7.0,
            purge_days=30.0,
            keep_recent=0,
            clean_tmp=False,
        ),
        now_ts=now,
    )
    assert stats.ttl_media_bytes_freed > 0
    for sub in ("keyframes", "cinema_stills", "truecrime_stills", "veo_clips", "kenburns_clips", "truecrime_cache"):
        assert not (jd / sub).exists()
    assert (jd / "script.json").is_file()
    assert (jd / "contact_sheet_12.jpg").is_file()
