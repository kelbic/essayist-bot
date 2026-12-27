"""Тесты доски лидеров челленджа (`leaderboard.py`)."""
from __future__ import annotations

import json
from datetime import datetime, timezone
from pathlib import Path

import leaderboard as lb


def test_leaderboard_ranks_by_delta_and_handles_pending_and_zero_videos(tmp_path: Path) -> None:
    cfg_path = tmp_path / "challenge.json"
    cfg = {
        "challenge_name": "Test Challenge",
        "started_at_utc": "2026-12-27T08:54:00Z",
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
    cfg_path.write_text(json.dumps(cfg), encoding="utf-8")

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
            return {"items": [
                {"contentDetails": {"videoId": "VidOld00001"}},
                {"contentDetails": {"videoId": "VidNew00002"}},
            ]}
        if "playlistItems" in url and "UU_CLAUDE" in url:
            return {"items": [
                {"contentDetails": {"videoId": "VidCld00001"}},
                {"contentDetails": {"videoId": "VidCld00002"}},
            ]}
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
    # Claude (+12 subs) должен обогнать Гибрид (+5 subs, старый ролик от 26.12 не засчитан!), Antigravity — в ожидании
    assert [r["id"] for r in snap["rows"]] == ["claude", "hybrid", "antigravity"]
    claude_r, hyb_r, ag_r = snap["rows"]
    assert claude_r["subscribers_delta"] == 12 and claude_r["challenge_videos"] == 2 and claude_r["breaks_1k"] == 2
    assert hyb_r["subscribers_delta"] == 5 and hyb_r["challenge_videos"] == 1 and hyb_r["challenge_views"] == 2400
    assert ag_r["status"] == "pending_verification"

    txt = lb.format_leaderboard_html(snap)
    assert "🥇 🟠 <b>Claude</b>" in txt
    assert "Ждёт видео-верификацию YouTube" in txt
    assert (tmp_path / "hist.jsonl").is_file()
