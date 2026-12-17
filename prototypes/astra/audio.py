#!/usr/bin/env python3
"""Music + SFX via ElevenLabs and the final mix.

usage: audio.py WORK gen   # WORK/audio_plan.json -> music.mp3 + sfx/*.mp3 (skips files that exist)
       audio.py WORK mix   # voice.wav + music (ducked under speech) + WORK/sfx_events.json -> mix.wav at -14 LUFS
audio_plan.json: {"music_prompt": str, "music_ms": int, "music_gain": float,
                  "sfx": {name: [prompt, seconds]}, "music_dips": [[t0, t1], ...]}
sfx_events.json: [[name, t_seconds, gain_db], ...]
"""
from __future__ import annotations

import json
import subprocess
import sys
from pathlib import Path

WORK = Path(sys.argv[1]).resolve()
MODE = sys.argv[2]
PLAN = json.loads((WORK / "audio_plan.json").read_text("utf-8"))
SFX_DIR = WORK / "sfx"


def eleven(path: str, body: dict, out: Path, query: str = "") -> None:
    res = subprocess.run(
        ["curl", "-sS", "-m", "300", "-X", "POST", f"https://api.elevenlabs.io{path}{query}",
         "-H", "xi-api-key: proxy-injected", "-H", "Content-Type: application/json",
         "-d", json.dumps(body, ensure_ascii=False), "-o", str(out), "-w", "%{http_code}"],
        capture_output=True, text=True, check=True)
    if res.stdout.strip() != "200":
        msg = out.read_text("utf-8", "ignore")[:300]
        out.unlink(missing_ok=True)
        raise RuntimeError(f"{path} HTTP {res.stdout}: {msg}")


def gen() -> None:
    SFX_DIR.mkdir(exist_ok=True)
    if not (WORK / "music.mp3").is_file():
        eleven("/v1/music", {"prompt": PLAN["music_prompt"], "music_length_ms": PLAN.get("music_ms", 36000)},
               WORK / "music.mp3", "?output_format=mp3_44100_192")
    for name, (text, dur) in PLAN["sfx"].items():
        dst = SFX_DIR / f"{name}.mp3"
        if not dst.is_file():
            eleven("/v1/sound-generation", {"text": text, "duration_seconds": dur, "prompt_influence": 0.6}, dst)
    print("generated music + sfx")


def mix() -> None:
    tl = json.loads((WORK / "timeline.json").read_text("utf-8"))
    dur = tl["duration"]
    events = json.loads((WORK / "sfx_events.json").read_text("utf-8"))
    gain = PLAN.get("music_gain", 0.15)
    dips = "+".join(f"between(t,{a:.2f},{b:.2f})" for a, b in PLAN.get("music_dips", [])) or "0"
    body = PLAN.get("music_body_s", 31.0)
    ext = WORK / "music_ext.wav"
    # extend the bed past the track's own fade: body + a crossfaded second pass from the top
    subprocess.run(["ffmpeg", "-v", "error", "-y", "-i", str(WORK / "music.mp3"), "-i", str(WORK / "music.mp3"),
                    "-filter_complex", f"[0:a]atrim=0:{body:.2f}[a];[1:a]atrim=0:15[b];[a][b]acrossfade=d=0.6[o]",
                    "-map", "[o]", "-ar", "48000", str(ext)], check=True)
    inputs = ["-i", str(WORK / "voice.wav"), "-i", str(ext)]
    for name, _, _ in events:
        inputs += ["-i", str(SFX_DIR / f"{name}.mp3")]
    fc = [
        "[0:a]aresample=48000,pan=stereo|c0=c0|c1=c0,asplit=2[v][vsc]",
        f"[1:a]aresample=48000,atrim=0:{dur:.2f},volume={gain},volume='if({dips},0.15,1)':eval=frame,"
        f"afade=t=out:st={max(0.0, dur - 1.0):.2f}:d=1.0[mus]",
        "[mus][vsc]sidechaincompress=threshold=0.04:ratio=4:attack=20:release=250[mduck]",
    ]
    labels = []
    for i, (name, t, db) in enumerate(events):
        ms = int(max(0.0, t) * 1000)
        fc.append(f"[{i + 2}:a]aresample=48000,volume={db}dB,adelay={ms}|{ms}[s{i}]")
        labels.append(f"[s{i}]")
    fc.append(f"[v][mduck]{''.join(labels)}amix=inputs={2 + len(labels)}:normalize=0:duration=first,"
              f"loudnorm=I=-14:TP=-1.5:LRA=9[out]")
    subprocess.run(["ffmpeg", "-v", "error", "-y", *inputs, "-filter_complex", ";".join(fc), "-map", "[out]",
                    "-ar", "48000", "-ac", "2", str(WORK / "mix.wav")], check=True)
    print("mixed", WORK / "mix.wav")


if __name__ == "__main__":
    {"gen": gen, "mix": mix}[MODE]()
