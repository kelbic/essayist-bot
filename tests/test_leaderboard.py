"""Тесты доски лидеров челленджа (`leaderboard.py`)."""
from __future__ import annotations

import json
import sqlite3
from datetime import datetime, timezone
from pathlib import Path

import pytest

import leaderboard as lb


def _base_cfg() -> dict:
    return {
        "challenge_name": "Test Challenge",
        "started_at_utc": "2026-12-27T08:54:00Z",
        "challenge_start_utc": "2027-01-02T21:00:00Z",
        "challenge_end_utc": "2027-02-01T21:00:00Z",
        "challenge_baseline_captured_at_utc": "",
        "calibration_days": 7,
        "challenge_days": 30,
        "monthly_budget_usd": 150.0,
        "elevenlabs_usd_per_1k_chars": 0.1818,
        "participants": [
            {
                "id": "hybrid",
                "label": "Гибрид",
                "emoji": "⚡",
                "handle": "kelbic.computer",
                "channel_id": "UC_HYBRID_111111111111",
                "niche": "AI",
                "status": "active",
                "baseline": {"subscribers": 16, "views": 32217, "videos": 21},
            },
            {
                "id": "claude",
                "label": "Claude",
                "emoji": "🟠",
                "handle": "pravda_slepili",
                "channel_id": "UC_CLAUDE_111111111111",
                "niche": "Quiz",
                "status": "active",
                "baseline": {"subscribers": 0, "views": 0, "videos": 0},
            },
            {
                "id": "antigravity",
                "label": "Antigravity",
                "emoji": "🔴",
                "handle": "",
                "channel_id": "",
                "niche": "Brain",
                "status": "pending_verification",
                "baseline": {"subscribers": 0, "views": 0, "videos": 0},
            },
        ],
    }


def test_subscriber_ranks_tolerance_under_10() -> None:
    def _mk(deltas: list[int], views: list[int] | None = None) -> list[int]:
        vs = views or [1000] * len(deltas)
        rows = [{"subscribers_delta": d, "challenge_views": v, "median_views": 0} for d, v in zip(deltas, vs)]
        return lb._subscriber_ranks_tol10(rows, tolerance=10)

    # Разница < 10 -> одинаковое место
    assert _mk([9, 4, 0]) == [1, 1, 1]
    assert _mk([30, 25, 5]) == [1, 1, 3]
    assert _mk([30, 15, 12]) == [1, 2, 2]
    # Разница ровно 10 — уже следующее место ("меньше 10 человек = одинаковое место")
    assert _mk([20, 10, 0]) == [1, 2, 3]
    # Защита от транзитивной цепочки: 25 vs 19 (<10 -> #1), но 25 vs 13 (12 >= 10 -> #3)
    assert _mk([25, 19, 13]) == [1, 1, 3]


def test_leaderboard_calibration_uses_challenge_views_only_and_48h_median(tmp_path: Path) -> None:
    cfg_path = tmp_path / "challenge.json"
    cfg_path.write_text(json.dumps(_base_cfg()), encoding="utf-8")

    def _fake_http(url: str, **_kw):
        if "oauth2.googleapis.com/token" in url:
            return {"access_token": "tok"}
        if "youtube/v3/channels" in url and "UC_HYBRID" in url:
            # viewCount вырос на +50 000 на старых декабрьских роликах, но новый ролик набрал только 2 400!
            return {
                "items": [{
                    "id": "UC_HYBRID_111111111111",
                    "snippet": {"customUrl": "@kelbic.computer"},
                    "statistics": {"subscriberCount": "21", "viewCount": "82217", "videoCount": "23"},
                    "contentDetails": {"relatedPlaylists": {"uploads": "UU_HYBRID"}},
                }]
            }
        if "youtube/v3/channels" in url and "UC_CLAUDE" in url:
            return {
                "items": [{
                    "id": "UC_CLAUDE_111111111111",
                    "snippet": {"customUrl": "@pravda_slepili"},
                    "statistics": {"subscriberCount": "12", "viewCount": "9500", "videoCount": "2"},
                    "contentDetails": {"relatedPlaylists": {"uploads": "UU_CLAUDE"}},
                }]
            }
        if "playlistItems" in url and "UU_HYBRID" in url:
            return {"items": [{"contentDetails": {"videoId": "VidOld00001"}}, {"contentDetails": {"videoId": "VidNew00002"}}]}
        if "playlistItems" in url and "UU_CLAUDE" in url:
            return {"items": [{"contentDetails": {"videoId": "VidCld00001"}}, {"contentDetails": {"videoId": "VidCld00002"}}]}
        if "youtube/v3/videos" in url and "VidNew00002" in url:
            return {"items": [
                {"id": "VidOld00001", "snippet": {"title": "Старый", "publishedAt": "2026-12-26T05:00:00Z"}, "contentDetails": {"duration": "PT25S"}, "statistics": {"viewCount": "47600", "likeCount": "100", "commentCount": "5"}},
                # Старше 48ч к моменту 30.12 12:00Z (вышел 28.12 10:00Z -> 50ч)
                {"id": "VidNew00002", "snippet": {"title": "Новый гибрид", "publishedAt": "2026-12-28T10:00:00Z"}, "contentDetails": {"duration": "PT25S"}, "statistics": {"viewCount": "2400", "likeCount": "60", "commentCount": "4"}},
            ]}
        if "youtube/v3/videos" in url and "VidCld00001" in url:
            return {"items": [
                # Старше 48ч (51ч)
                {"id": "VidCld00001", "snippet": {"title": "Нотариус", "publishedAt": "2026-12-28T09:00:00Z"}, "contentDetails": {"duration": "PT28S"}, "statistics": {"viewCount": "7000", "likeCount": "210", "commentCount": "30"}},
                # Младше 48ч (вышел 29.12 20:00Z -> всего 16ч к 30.12 12:00Z): в просмотры идёт, в медиану 48ч+ НЕ идёт!
                {"id": "VidCld00002", "snippet": {"title": "Сахара", "publishedAt": "2026-12-29T20:00:00Z"}, "contentDetails": {"duration": "PT26S"}, "statistics": {"viewCount": "2500", "likeCount": "50", "commentCount": "5"}},
            ]}
        raise AssertionError(url)

    snap = lb.fetch_leaderboard_snapshot(
        config_path=cfg_path,
        history_path=tmp_path / "hist.jsonl",
        creds={"client_id": "c", "client_secret": "s", "refresh_token": "r", "api_key": ""},
        http_json=_fake_http,
        now_utc=datetime(2026, 12, 30, 12, 0, 0, tzinfo=timezone.utc),
    )
    assert snap["in_challenge"] is False
    assert snap["monthly_budget_usd"] == 150.0
    assert [r["id"] for r in snap["rows"]] == ["claude", "hybrid", "antigravity"]

    cld, hyb, _ = snap["rows"]
    # Пункт 6: у Гибрида views_delta=50000, но challenge_views=2400 -> строго 2400!
    assert hyb["views_delta"] == 50000
    assert hyb["challenge_views"] == 2400
    assert hyb["effective_views_delta"] == 2400
    # Пункт 7: у Claude 2 ролика (7000 и 2500), но старше 48ч только первый (7000) -> медиана 7000!
    assert cld["challenge_views"] == 9500
    assert cld["median_videos_48h"] == 1
    assert cld["median_views"] == 7000
    # Подписчики: +12 vs +5 (разница 7 < 10 -> у обоих rank_subs == 1!)
    assert cld["rank_subs"] == 1 and hyb["rank_subs"] == 1

    txt = lb.format_leaderboard_html(snap)
    assert "$150" in txt
    assert "Медиана 48ч+" in txt
    assert "10k+:" in txt


def test_leaderboard_three_rank_sum_views_tiebreaker_and_jan3_baseline(tmp_path: Path) -> None:
    cfg = _base_cfg()
    cfg["participants"][2].update({
        "handle": "slepoe_pyatno_lab",
        "channel_id": "UC_AG_111111111111111",
        "status": "active",
    })
    cfg_path = tmp_path / "challenge.json"
    cfg_path.write_text(json.dumps(cfg), encoding="utf-8")

    state = {
        "UC_HYBRID_111111111111": (30, 50000, 28, []),
        "UC_CLAUDE_111111111111": (20, 25000, 12, []),
        "UC_AG_111111111111111": (15, 18000, 8, []),
    }

    def _fake_http(url: str, **_kw):
        if "oauth2.googleapis.com/token" in url:
            return {"access_token": "tok"}
        if "youtube/v3/channels" in url:
            for cid, (s, v, vc, _) in state.items():
                if cid in url:
                    return {"items": [{
                        "id": cid,
                        "snippet": {"customUrl": f"@{cid}"},
                        "statistics": {"subscriberCount": str(s), "viewCount": str(v), "videoCount": str(vc)},
                        "contentDetails": {"relatedPlaylists": {"uploads": f"UU_{cid}"}},
                    }]}
        if "playlistItems" in url:
            for cid, (_, _, _, vids) in state.items():
                if f"UU_{cid}" in url:
                    return {"items": [{"contentDetails": {"videoId": x["id"]}} for x in vids]}
        if "youtube/v3/videos" in url:
            out = []
            for _, _, _, vids in state.values():
                for x in vids:
                    if x["id"] in url:
                        out.append(x)
            return {"items": out}
        raise AssertionError(url)

    # 1) Срез старта зачёта 03.01 00:05 МСК (2027-01-02T21:05:00Z)
    snap_start = lb.fetch_leaderboard_snapshot(
        config_path=cfg_path,
        history_path=None,
        creds={"client_id": "c", "client_secret": "s", "refresh_token": "r", "api_key": ""},
        http_json=_fake_http,
        now_utc=datetime(2027, 1, 2, 21, 5, 0, tzinfo=timezone.utc),
    )
    assert snap_start["in_challenge"] is True
    assert snap_start["challenge_baseline_captured_at_utc"] == "2027-01-02T21:05:00Z"

    # 2) Проверка равенства суммы 3 мест (тай-брейкер — ПРОСМОТРЫ, а не медиана или подписчики!):
    # К моменту 2027-01-08T21:00:00Z все ролики от 04.01 и 05.01 старше 48ч:
    # - Antigravity: views=30 000 (#1), median=6 000 (#2), subs=+10 (#2, т.к. 25-10=15>=10) -> сумма = 1+2+2 = 5
    # - Claude:      views=22 000 (#2), median=11 000 (#1), subs=+25 (#1)                   -> сумма = 2+1+1 = 4 -> 1-е место
    # А теперь сделаем равную сумму = 5 у Antigravity и Claude:
    # - Antigravity: views=30 000 (#1), median=5 000 (#2), subs=+5 (#2, 25-5=20>=10) -> сумма = 1+2+2 = 5
    # - Claude:      views=22 000 (#2), median=4 000 (#3), subs=+25 (#1)             -> сумма = 2+3+1 = 6
    # Лучше чистая симметрия суммы = 5:
    # - Antigravity: views=30 000 (#1), median=5 000 (#3), subs=+22 (#1, 25-22=3<10) -> 1 + 3 + 1 = 5
    # - Claude:      views=24 000 (#2), median=8 000 (#2), subs=+25 (#1)             -> 2 + 2 + 1 = 5
    # - Hybrid:      views=12 000 (#3), median=12 000 (#1), subs=+4 (#3, 25-4=21>=10)-> 3 + 1 + 3 = 7
    # У Antigravity и Claude одинаковая сумма = 5, при этом у Claude выше медиана (8k vs 5k) и подписчики (+25 vs +22),
    # НО у Antigravity больше просмотров (30k vs 24k) -> по п.5 побеждает Antigravity!
    state["UC_AG_111111111111111"] = (37, 48000, 11, [
        {"id": "AgVid000001", "snippet": {"title": "А1", "publishedAt": "2027-01-04T10:00:00Z"}, "contentDetails": {"duration": "PT22S"}, "statistics": {"viewCount": "20000", "likeCount": "600", "commentCount": "90"}},
        {"id": "AgVid000002", "snippet": {"title": "А2", "publishedAt": "2027-01-05T10:00:00Z"}, "contentDetails": {"duration": "PT22S"}, "statistics": {"viewCount": "5000", "likeCount": "100", "commentCount": "10"}},
        {"id": "AgVid000003", "snippet": {"title": "А3", "publishedAt": "2027-01-05T18:00:00Z"}, "contentDetails": {"duration": "PT22S"}, "statistics": {"viewCount": "5000", "likeCount": "100", "commentCount": "10"}},
    ])
    state["UC_CLAUDE_111111111111"] = (45, 49000, 15, [
        {"id": "CldOldCal01", "snippet": {"title": "Калибровка", "publishedAt": "2026-12-30T10:00:00Z"}, "contentDetails": {"duration": "PT25S"}, "statistics": {"viewCount": "99000", "likeCount": "900", "commentCount": "50"}},
        {"id": "CldVid00001", "snippet": {"title": "К1", "publishedAt": "2027-01-04T10:00:00Z"}, "contentDetails": {"duration": "PT25S"}, "statistics": {"viewCount": "8000", "likeCount": "200", "commentCount": "20"}},
        {"id": "CldVid00002", "snippet": {"title": "К2", "publishedAt": "2027-01-05T10:00:00Z"}, "contentDetails": {"duration": "PT25S"}, "statistics": {"viewCount": "8000", "likeCount": "200", "commentCount": "20"}},
        {"id": "CldVid00003", "snippet": {"title": "К3", "publishedAt": "2027-01-05T18:00:00Z"}, "contentDetails": {"duration": "PT25S"}, "statistics": {"viewCount": "8000", "likeCount": "200", "commentCount": "20"}},
    ])
    state["UC_HYBRID_111111111111"] = (34, 95000, 29, [
        {"id": "HybVid00001", "snippet": {"title": "Г1", "publishedAt": "2027-01-04T12:00:00Z"}, "contentDetails": {"duration": "PT28S"}, "statistics": {"viewCount": "12000", "likeCount": "900", "commentCount": "100"}},
    ])

    snap = lb.fetch_leaderboard_snapshot(
        config_path=cfg_path,
        history_path=None,
        creds={"client_id": "c", "client_secret": "s", "refresh_token": "r", "api_key": ""},
        http_json=_fake_http,
        now_utc=datetime(2027, 1, 8, 21, 0, 0, tzinfo=timezone.utc),
    )
    assert [r["id"] for r in snap["rows"]] == ["antigravity", "claude", "hybrid"]
    ag_r, cl_r, hy_r = snap["rows"]
    assert ag_r["rank_sum"] == 5 and cl_r["rank_sum"] == 5 and hy_r["rank_sum"] == 7
    assert ag_r["rank_subs"] == 1 and cl_r["rank_subs"] == 1 and hy_r["rank_subs"] == 3
    assert ag_r["breaks_10k"] == 1 and hy_r["breaks_10k"] == 1


def test_spend_tracking_unified_tts_and_over_budget_video_cutoff(tmp_path: Path) -> None:
    # 1. Создаём тестовые SQLite БД для всех 3 каналов
    essayist_db = tmp_path / "essayist.db"
    with sqlite3.connect(essayist_db) as conn:
        conn.execute(
            "CREATE TABLE essay_costs (id INTEGER PRIMARY KEY, created_at TEXT, kind TEXT, cost_usd REAL, chars INTEGER)"
        )
        # До 03.01 (калибровка — не входит в $150 зачёта)
        conn.execute("INSERT INTO essay_costs VALUES (1, '2026-12-30T10:00:00+00:00', 'video_veo', 10.0, 0)")
        # Не-видео расход 'essay' — игнорируется (нужен только kind LIKE 'video%')
        conn.execute("INSERT INTO essay_costs VALUES (2, '2027-01-03T08:00:00+00:00', 'essay', 9.99, 0)")
        # Зачётный TTS 1000 знаков со старой цифрой $0.11 -> должен посчитаться по единой цене $0.1818!
        conn.execute("INSERT INTO essay_costs VALUES (3, '2027-01-03T09:00:00+00:00', 'video_tts', 0.11, 1000)")
        # Крупные траты Veo/черновики, которые ровно в 2027-01-10T12:00:00Z доводят расход до >= $150.00
        conn.execute("INSERT INTO essay_costs VALUES (4, '2027-01-05T10:00:00+00:00', 'video_veo', 80.0, 0)")
        conn.execute("INSERT INTO essay_costs VALUES (5, '2027-01-10T12:00:00+00:00', 'video_veo', 70.0, 0)")

    blindspot_db = tmp_path / "blindspot.db"
    with sqlite3.connect(blindspot_db) as conn:
        conn.execute(
            "CREATE TABLE spend_ledger (id INTEGER PRIMARY KEY, ts_utc TEXT, phase TEXT, provider TEXT, units REAL, cost_usd REAL)"
        )
        conn.execute("INSERT INTO spend_ledger VALUES (1, '2026-12-30T10:00:00Z', 'calibration', 'fal', 1, 2.0)")
        conn.execute("INSERT INTO spend_ledger VALUES (2, '2027-01-03T10:00:00Z', 'challenge', 'elevenlabs', 1000, 0.165)")
        conn.execute("INSERT INTO spend_ledger VALUES (3, '2027-01-03T10:05:00Z', 'challenge', 'fal', 2, 0.08)")

    lane_db = tmp_path / "lane.db"
    voice_py = tmp_path / "voice.py"
    voice_py.write_text("USD_PER_1000 = 0.30\n", encoding="utf-8")
    with sqlite3.connect(lane_db) as conn:
        conn.execute("CREATE TABLE spend (id INTEGER PRIMARY KEY, at REAL, what TEXT, usd REAL, note TEXT)")
        # До 1798923600 (калибровка)
        conn.execute("INSERT INTO spend VALUES (1, 1798800000, 'озвучка', 3.00, 'old')")
        # В зачёте (>= 1798923600): 1000 знаков записаны в nelepi как $0.30 -> нормируется в $0.1818!
        conn.execute("INSERT INTO spend VALUES (2, 1798930000, 'озвучка', 0.30, 'bearcloset')")
        # Подписка ($0) и платный Polza fallback ($0.50)
        conn.execute("INSERT INTO spend VALUES (3, 1798930100, 'слух', 0.0, 'подписка gemini')")
        conn.execute("INSERT INTO spend VALUES (4, 1798930200, 'сверка фактов', 0.50, 'perplexity/sonar')")

    cfg = _base_cfg()
    cfg["challenge_baseline_captured_at_utc"] = "2027-01-02T21:00:00Z"
    cfg["participants"][0]["challenge_baseline"] = {"subscribers": 20, "views": 40000, "videos": 25}
    cfg["participants"][0]["spend_source"] = {"kind": "essayist_db", "db_path": str(essayist_db)}
    cfg["participants"][1]["challenge_baseline"] = {"subscribers": 10, "views": 10000, "videos": 8}
    cfg["participants"][1]["spend_source"] = {
        "kind": "nelepi_db",
        "db_path": str(lane_db),
        "voice_py_path": str(voice_py),
    }
    cfg["participants"][2].update({
        "handle": "slepoe_pyatno_lab",
        "channel_id": "UC_AG_111111111111111",
        "status": "active",
        "challenge_baseline": {"subscribers": 5, "views": 5000, "videos": 5},
        "spend_source": {"kind": "blindspot_db", "db_path": str(blindspot_db)},
    })
    cfg_path = tmp_path / "challenge.json"
    cfg_path.write_text(json.dumps(cfg), encoding="utf-8")

    def _fake_http(url: str, **_kw):
        if "oauth2.googleapis.com/token" in url:
            return {"access_token": "tok"}
        if "youtube/v3/channels" in url:
            if "UC_HYBRID" in url:
                return {"items": [{"id": "UC_HYBRID_111111111111", "snippet": {}, "statistics": {"subscriberCount": "35", "viewCount": "99000", "videoCount": "27"}, "contentDetails": {"relatedPlaylists": {"uploads": "UU_HYB"}}}]}
            if "UC_CLAUDE" in url:
                return {"items": [{"id": "UC_CLAUDE_111111111111", "snippet": {}, "statistics": {"subscriberCount": "22", "viewCount": "20000", "videoCount": "9"}, "contentDetails": {"relatedPlaylists": {"uploads": "UU_CLD"}}}]}
            if "UC_AG" in url:
                return {"items": [{"id": "UC_AG_111111111111111", "snippet": {}, "statistics": {"subscriberCount": "18", "viewCount": "15000", "videoCount": "6"}, "contentDetails": {"relatedPlaylists": {"uploads": "UU_AG"}}}]}
        if "playlistItems" in url:
            if "UU_HYB" in url:
                return {"items": [{"contentDetails": {"videoId": "HybBefore75"}}, {"contentDetails": {"videoId": "HybAfter075"}}]}
            if "UU_CLD" in url:
                return {"items": [{"contentDetails": {"videoId": "CldInBudg01"}}]}
            if "UU_AG" in url:
                return {"items": [{"contentDetails": {"videoId": "AgInBudgt01"}}]}
        if "youtube/v3/videos" in url:
            vids = {
                # Вышел ДО исчерпания $75 (06.01 < 10.01 12:00Z) — ИДЁТ в зачёт!
                "HybBefore75": {"id": "HybBefore75", "snippet": {"title": "В бюджете", "publishedAt": "2027-01-06T10:00:00Z"}, "contentDetails": {"duration": "PT25S"}, "statistics": {"viewCount": "5000", "likeCount": "100", "commentCount": "10"}},
                # Вышел ПОСЛЕ исчерпания $75 (10.01 15:00Z > 10.01 12:00Z) — НЕ ИДЁТ в зачёт (п. 4)!
                "HybAfter075": {"id": "HybAfter075", "snippet": {"title": "Сверх бюджета", "publishedAt": "2027-01-10T15:00:00Z"}, "contentDetails": {"duration": "PT25S"}, "statistics": {"viewCount": "50000", "likeCount": "999", "commentCount": "99"}},
                "CldInBudg01": {"id": "CldInBudg01", "snippet": {"title": "Медведь", "publishedAt": "2027-01-04T12:00:00Z"}, "contentDetails": {"duration": "PT35S"}, "statistics": {"viewCount": "10000", "likeCount": "300", "commentCount": "30"}},
                "AgInBudgt01": {"id": "AgInBudgt01", "snippet": {"title": "Трокслер", "publishedAt": "2027-01-04T09:30:00Z"}, "contentDetails": {"duration": "PT24S"}, "statistics": {"viewCount": "8000", "likeCount": "240", "commentCount": "40"}},
            }
            return {"items": [obj for k, obj in vids.items() if k in url]}
        raise AssertionError(url)

    snap = lb.fetch_leaderboard_snapshot(
        config_path=cfg_path,
        history_path=None,
        creds={"client_id": "c", "client_secret": "s", "refresh_token": "r", "api_key": ""},
        http_json=_fake_http,
        now_utc=datetime(2027, 1, 15, 12, 0, 0, tzinfo=timezone.utc),
    )
    by_id = {r["id"]: r for r in snap["rows"]}

    # Пункт 3: все три канала получили ровно $0.1818 за 1000 знаков озвучки!
    assert by_id["hybrid"]["spend_usd"] == pytest.approx(150.1818, abs=1e-4)
    assert by_id["antigravity"]["spend_usd"] == pytest.approx(0.1818 + 0.08, abs=1e-4)
    assert by_id["claude"]["spend_usd"] == pytest.approx(0.1818 + 0.50, abs=1e-4)

    # Пункт 4: ролик HybAfter075 (50 000 просмотров) после исчерпания бюджета исключён из зачёта!
    assert by_id["hybrid"]["challenge_videos"] == 1
    assert by_id["hybrid"]["over_budget_videos"] == 1
    assert by_id["hybrid"]["challenge_views"] == 5000
    assert by_id["hybrid"]["median_views"] == 5000

    # Пункт 2: цена ролика и цена 1000 просмотров
    assert by_id["claude"]["cost_per_video_usd"] == pytest.approx(0.68, abs=0.01)
    assert by_id["claude"]["cpm_usd"] == pytest.approx(0.07, abs=0.01)

    html_card = lb.format_leaderboard_html(snap)
    assert "Потрачено:" in html_card
    assert "/ $150" in html_card
    assert "ролик:" in html_card
    assert "1k просм.:" in html_card
    assert "сверх бюджета: <b>1</b> рол." in html_card


def test_leaderboard_paginates_over_50_videos_and_freezes_on_feb2(tmp_path: Path) -> None:
    cfg = _base_cfg()
    cfg["participants"] = [cfg["participants"][1]]
    cfg["challenge_baseline_captured_at_utc"] = "2027-01-02T21:00:00Z"
    cfg["participants"][0]["challenge_baseline"] = {"subscribers": 10, "views": 1000, "videos": 5}
    cfg_path = tmp_path / "challenge.json"
    cfg_path.write_text(json.dumps(cfg), encoding="utf-8")

    page1_vids = [f"VidChg000{i:02d}" for i in range(50)]
    page2_vids = [f"VidChg000{i:02d}" for i in range(50, 55)] + ["VidCalOld01"]
    all_vid_objs = {}
    for i, vid in enumerate(page1_vids + page2_vids[:-1]):
        all_vid_objs[vid] = {
            "id": vid,
            "snippet": {"title": f"Short {i}", "publishedAt": "2027-01-15T10:00:00Z"},
            "contentDetails": {"duration": "PT24S"},
            "statistics": {"viewCount": "2000", "likeCount": "40", "commentCount": "2"},
        }
    all_vid_objs["VidCalOld01"] = {
        "id": "VidCalOld01",
        "snippet": {"title": "Old Cal", "publishedAt": "2026-12-30T10:00:00Z"},
        "contentDetails": {"duration": "PT24S"},
        "statistics": {"viewCount": "99999", "likeCount": "999", "commentCount": "99"},
    }

    api_calls = 0

    def _fake_http(url: str, **_kw):
        nonlocal api_calls
        api_calls += 1
        if "oauth2.googleapis.com/token" in url:
            return {"access_token": "tok"}
        if "youtube/v3/channels" in url:
            return {"items": [{
                "id": "UC_CLAUDE_111111111111",
                "snippet": {"customUrl": "@pravda_slepili"},
                "statistics": {"subscriberCount": "85", "viewCount": "111000", "videoCount": "61"},
                "contentDetails": {"relatedPlaylists": {"uploads": "UU_CLAUDE"}},
            }]}
        if "playlistItems" in url:
            if "pageToken=PAGE2" in url:
                return {
                    "items": [
                        {"contentDetails": {"videoId": v, "videoPublishedAt": all_vid_objs[v]["snippet"]["publishedAt"]}}
                        for v in page2_vids
                    ],
                    "nextPageToken": "PAGE3_SHOULD_NOT_BE_CALLED",
                }
            return {
                "items": [
                    {"contentDetails": {"videoId": v, "videoPublishedAt": all_vid_objs[v]["snippet"]["publishedAt"]}}
                    for v in page1_vids
                ],
                "nextPageToken": "PAGE2",
            }
        if "youtube/v3/videos" in url:
            return {"items": [obj for vid, obj in all_vid_objs.items() if vid in url]}
        raise AssertionError(url)

    snap_end = lb.fetch_leaderboard_snapshot(
        config_path=cfg_path,
        history_path=None,
        creds={"client_id": "c", "client_secret": "s", "refresh_token": "r", "api_key": ""},
        http_json=_fake_http,
        now_utc=datetime(2027, 2, 1, 21, 5, 0, tzinfo=timezone.utc),
    )
    assert snap_end["frozen"] is True
    assert snap_end["challenge_final_captured_at_utc"] == "2027-02-01T21:05:00Z"
    r = snap_end["rows"][0]
    assert r["challenge_videos"] == 55
    assert r["challenge_views"] == 55 * 2000
    assert r["median_views"] == 2000
    assert r["subscribers_delta"] == 75
    assert "🏁 Итоги 30-дневного зачёта заморожены" in lb.format_leaderboard_html(snap_end)

    calls_before = api_calls
    snap_after = lb.fetch_leaderboard_snapshot(
        config_path=cfg_path,
        history_path=None,
        creds={"client_id": "c", "client_secret": "s", "refresh_token": "r", "api_key": ""},
        http_json=_fake_http,
        now_utc=datetime(2027, 2, 5, 12, 0, 0, tzinfo=timezone.utc),
    )
    assert api_calls == calls_before
    assert snap_after["frozen"] is True
    assert snap_after["rows"][0]["challenge_videos"] == 55


def test_unreadable_spend_is_shown_and_blocks_the_final_freeze(tmp_path: Path) -> None:
    cfg = _base_cfg()
    cfg["participants"] = [cfg["participants"][1]]
    cfg["challenge_baseline_captured_at_utc"] = "2027-01-02T21:00:00Z"
    spend_db = tmp_path / "lane.db"
    cfg["participants"][0]["spend_source"] = {"kind": "nelepi_db", "db_path": str(spend_db), "recorded_tts_usd_per_1k": 0.30}
    cfg_path = tmp_path / "challenge.json"
    cfg_path.write_text(json.dumps(cfg), encoding="utf-8")

    def http(url: str, **_kw):
        if "oauth2.googleapis.com/token" in url:
            return {"access_token": "tok"}
        return {"items": [{
            "id": "UC_CLAUDE_111111111111",
            "snippet": {"customUrl": "@pravda_slepili"},
            "statistics": {"subscriberCount": "85", "viewCount": "0", "videoCount": "0"},
            "contentDetails": {"relatedPlaylists": {"uploads": "UU_CLAUDE"}},
        }]}

    def snapshot() -> tuple[dict, str]:
        snap = lb.fetch_leaderboard_snapshot(
            config_path=cfg_path,
            history_path=None,
            creds={"client_id": "c", "client_secret": "s", "refresh_token": "r", "api_key": ""},
            http_json=http,
            now_utc=datetime(2027, 2, 1, 21, 5, 0, tzinfo=timezone.utc),
        )
        return snap, lb.format_leaderboard_html(snap)

    for broken in (None, b"not a database, just text" * 50):  # файла нет, файл повреждён
        if broken:
            spend_db.write_bytes(broken)
        snap, text = snapshot()
        assert snap["frozen"] is False and "Расходы не прочитаны" in text and "$0.00 /" not in text
        assert not lb.load_leaderboard_config(cfg_path).get("final_snapshot")

    spend_db.unlink()
    with sqlite3.connect(spend_db) as con:
        con.execute("CREATE TABLE spend (id INTEGER PRIMARY KEY, at REAL, what TEXT, usd REAL, note TEXT)")
        paid_at = datetime(2027, 1, 10, tzinfo=timezone.utc).timestamp()
        con.execute("INSERT INTO spend (at, what, usd, note) VALUES (?, 'озвучка', 3.0, 'ролик')", (paid_at,))
    snap, text = snapshot()
    assert snap["frozen"] is True and "Расходы не прочитаны" not in text
    assert snap["rows"][0]["spend_usd"] == pytest.approx(3.0 * 0.1818 / 0.30, abs=1e-4)
