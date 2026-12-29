"""Тесты доски лидеров челленджа (`leaderboard.py`)."""
from __future__ import annotations

import json
from datetime import datetime, timezone
from pathlib import Path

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
        "monthly_budget_usd": 50.0,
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


def test_leaderboard_combined_rank_during_calibration(tmp_path: Path) -> None:
    cfg_path = tmp_path / "challenge.json"
    cfg_path.write_text(json.dumps(_base_cfg()), encoding="utf-8")

    def _fake_http(url: str, **_kw):
        if "oauth2.googleapis.com/token" in url:
            return {"access_token": "tok"}
        if "youtube/v3/channels" in url and "UC_HYBRID" in url:
            return {
                "items": [{
                    "id": "UC_HYBRID_111111111111",
                    "snippet": {"customUrl": "@kelbic.computer"},
                    "statistics": {"subscriberCount": "21", "viewCount": "36217", "videoCount": "23"},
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
                {"id": "VidOld00001", "snippet": {"title": "Старый", "publishedAt": "2026-12-26T05:00:00Z"}, "contentDetails": {"duration": "PT25S"}, "statistics": {"viewCount": "9999", "likeCount": "100", "commentCount": "5"}},
                {"id": "VidNew00002", "snippet": {"title": "Новый гибрид", "publishedAt": "2026-12-28T10:00:00Z"}, "contentDetails": {"duration": "PT25S"}, "statistics": {"viewCount": "2400", "likeCount": "60", "commentCount": "4"}},
            ]}
        if "youtube/v3/videos" in url and "VidCld00001" in url:
            return {"items": [
                {"id": "VidCld00001", "snippet": {"title": "Нотариус", "publishedAt": "2026-12-28T09:00:00Z"}, "contentDetails": {"duration": "PT28S"}, "statistics": {"viewCount": "7000", "likeCount": "210", "commentCount": "30"}},
                {"id": "VidCld00002", "snippet": {"title": "Сахара", "publishedAt": "2026-12-28T14:00:00Z"}, "contentDetails": {"duration": "PT26S"}, "statistics": {"viewCount": "2500", "likeCount": "50", "commentCount": "5"}},
            ]}
        raise AssertionError(url)

    snap = lb.fetch_leaderboard_snapshot(
        config_path=cfg_path,
        history_path=tmp_path / "hist.jsonl",
        creds={"client_id": "c", "client_secret": "s", "refresh_token": "r", "api_key": ""},
        http_json=_fake_http,
        now_utc=datetime(2026, 12, 29, 12, 0, 0, tzinfo=timezone.utc),
    )
    assert snap["in_challenge"] is False
    assert [r["id"] for r in snap["rows"]] == ["claude", "hybrid", "antigravity"]
    assert snap["rows"][0]["rank_subs"] == 1 and snap["rows"][0]["rank_views"] == 1
    txt = lb.format_leaderboard_html(snap)
    assert "Лидеры: 👥" in txt
    assert "03.01 в 00:00 МСК" in txt


def test_leaderboard_auto_captures_jan3_baseline_and_ranks_by_both_metrics(tmp_path: Path) -> None:
    cfg = _base_cfg()
    cfg["participants"][2].update({
        "handle": "slepoe_pyatno_lab",
        "channel_id": "UC_AG_111111111111111",
        "status": "active",
    })
    cfg_path = tmp_path / "challenge.json"
    cfg_path.write_text(json.dumps(cfg), encoding="utf-8")

    # 1) Момент старта боевого месяца: 03.01 00:05 МСК (= 2027-01-02T21:05:00Z)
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

    snap_start = lb.fetch_leaderboard_snapshot(
        config_path=cfg_path,
        history_path=None,
        creds={"client_id": "c", "client_secret": "s", "refresh_token": "r", "api_key": ""},
        http_json=_fake_http,
        now_utc=datetime(2027, 1, 2, 21, 5, 0, tzinfo=timezone.utc),
    )
    assert snap_start["in_challenge"] is True
    assert snap_start["challenge_baseline_captured_at_utc"] == "2027-01-02T21:05:00Z"
    # На старте дельты у всех ровно 0!
    assert all(r["subscribers_delta"] == 0 and r["views_delta"] == 0 for r in snap_start["rows"])

    # 2) Через 5 дней (08.01):
    #    - Claude: +10 subs (rank 1), +5 000 views (rank 2), median 2 500 -> sum=3
    #    - Antigravity: +9 subs (rank 2), +40 000 views (rank 1), median 20 000 -> sum=3 (wins tie-break on median!)
    #    - Hybrid: +4 subs (rank 3), +4 000 views (rank 3) -> sum=6
    state["UC_CLAUDE_111111111111"] = (30, 30000, 14, [
        {"id": "CldOldVid01", "snippet": {"title": "Калибровка", "publishedAt": "2026-12-30T10:00:00Z"}, "contentDetails": {"duration": "PT25S"}, "statistics": {"viewCount": "9000", "likeCount": "90", "commentCount": "5"}},
        {"id": "CldNewVid01", "snippet": {"title": "Боевой 1", "publishedAt": "2027-01-04T10:00:00Z"}, "contentDetails": {"duration": "PT25S"}, "statistics": {"viewCount": "2500", "likeCount": "50", "commentCount": "2"}},
        {"id": "CldNewVid02", "snippet": {"title": "Боевой 2", "publishedAt": "2027-01-06T10:00:00Z"}, "contentDetails": {"duration": "PT25S"}, "statistics": {"viewCount": "2500", "likeCount": "50", "commentCount": "2"}},
    ])
    state["UC_AG_111111111111111"] = (24, 58000, 10, [
        {"id": "AgNewVid001", "snippet": {"title": "Иллюзия 1", "publishedAt": "2027-01-04T10:00:00Z"}, "contentDetails": {"duration": "PT22S"}, "statistics": {"viewCount": "20000", "likeCount": "600", "commentCount": "90"}},
        {"id": "AgNewVid002", "snippet": {"title": "Иллюзия 2", "publishedAt": "2027-01-06T10:00:00Z"}, "contentDetails": {"duration": "PT22S"}, "statistics": {"viewCount": "20000", "likeCount": "500", "commentCount": "80"}},
    ])
    state["UC_HYBRID_111111111111"] = (34, 54000, 30, [
        {"id": "HybNewVid01", "snippet": {"title": "Гибрид 1", "publishedAt": "2027-01-05T10:00:00Z"}, "contentDetails": {"duration": "PT30S"}, "statistics": {"viewCount": "4000", "likeCount": "80", "commentCount": "4"}},
    ])

    snap_day5 = lb.fetch_leaderboard_snapshot(
        config_path=cfg_path,
        history_path=None,
        creds={"client_id": "c", "client_secret": "s", "refresh_token": "r", "api_key": ""},
        http_json=_fake_http,
        now_utc=datetime(2027, 1, 7, 21, 5, 0, tzinfo=timezone.utc),
    )
    # Antigravity (rank_sum=3, median 20k) обходит Claude (rank_sum=3, median 2.5k), несмотря на 9 vs 10 подписчиков!
    assert [r["id"] for r in snap_day5["rows"]] == ["antigravity", "claude", "hybrid"]
    ag_r, cl_r, _ = snap_day5["rows"]
    assert ag_r["subscribers_delta"] == 9 and ag_r["challenge_views"] == 40000
    # Старый калибровочный ролик C_OLD от 30.12 НЕ попал в 30-дневный зачёт Claude!
    assert cl_r["challenge_videos"] == 2 and cl_r["challenge_views"] == 5000
    assert cl_r["subscribers_since_dec27"] == 30
    txt = lb.format_leaderboard_html(snap_day5)
    assert "Боевой зачёт 30 дней с 03.01 00:00 МСК" in txt
    assert "За всё время с 27.12" in txt


def test_leaderboard_paginates_over_50_videos_and_freezes_on_feb2(tmp_path: Path) -> None:
    cfg = _base_cfg()
    cfg["participants"] = [cfg["participants"][1]]  # 1 активный канал для чистоты теста пагинации + заморозки
    cfg["challenge_baseline_captured_at_utc"] = "2027-01-02T21:00:00Z"
    cfg["participants"][0]["challenge_baseline"] = {"subscribers": 10, "views": 1000, "videos": 5}
    cfg_path = tmp_path / "challenge.json"
    cfg_path.write_text(json.dumps(cfg), encoding="utf-8")

    # 55 роликов в боевом окне (страница 1 = 50 шт, страница 2 = 5 шт + 1 старый до 03.01)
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
                        {
                            "contentDetails": {
                                "videoId": v,
                                "videoPublishedAt": all_vid_objs[v]["snippet"]["publishedAt"],
                            }
                        }
                        for v in page2_vids
                    ],
                    "nextPageToken": "PAGE3_SHOULD_NOT_BE_CALLED",
                }
            return {
                "items": [
                    {
                        "contentDetails": {
                            "videoId": v,
                            "videoPublishedAt": all_vid_objs[v]["snippet"]["publishedAt"],
                        }
                    }
                    for v in page1_vids
                ],
                "nextPageToken": "PAGE2",
            }
        if "youtube/v3/videos" in url:
            return {"items": [obj for vid, obj in all_vid_objs.items() if vid in url]}
        raise AssertionError(url)

    # 1) Вызов ровно в 02.02 00:05 МСК (2027-02-01T21:05:00Z): должен собрать ВСЕ 55 роликов и заморозить итог!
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
    assert r["subscribers_delta"] == 75
    assert "🏁 Итоги 30-дневного зачёта заморожены" in lb.format_leaderboard_html(snap_end)

    # 2) Вызов через 3 дня (05.02): должен вернуть замороженный срез БЕЗ единого нового запроса к API!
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
    assert snap_after["rows"][0]["subscribers_delta"] == 75
    assert snap_after["rows"][0]["challenge_videos"] == 55

