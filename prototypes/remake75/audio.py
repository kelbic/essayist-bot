#!/usr/bin/env python3
"""Music + SFX for remake 75 (ElevenLabs), then the final mix.

usage: audio.py WORK gen      # generate music.mp3 and sfx/*.mp3 once
       audio.py WORK mix      # voice.wav + music + sfx -> mix.wav (-14 LUFS)
"""
from __future__ import annotations

import json
import subprocess
import sys
from pathlib import Path

WORK = Path(sys.argv[1]).resolve()
MODE = sys.argv[2]
SFX_DIR = WORK / "sfx"

MUSIC_PROMPT = (
    "Instrumental dark electronic news beat, 100 BPM, continuous and steady from the very first second to the end: "
    "constant muted four-on-the-floor kick, pulsing sixteenth-note analog synth bass, ticking closed hi-hats, "
    "tense cinematic atmosphere. No breaks, no silence, no intro build-up, no drops, no vocals."
)
SFX = {
    "boom": ("Deep cinematic sub boom impact, short tail, clean", 1.5),
    "whoosh": ("Fast airy whoosh transition, short and punchy, clean", 0.8),
    "thud": ("Heavy metal crate thud hit, punchy, very short", 0.5),
    "hit": ("Dramatic low impact hit with short reverb tail, trailer style", 1.6),
    "offline": ("Short digital disconnect glitch beep, electronic power cut blip", 0.8),
    "powerdown": ("City-wide electrical power down, large transformer hum winding down and cutting out", 2.5),
    "riser": ("Short tense reverse riser swelling into silence", 1.6),
}


def eleven(path: str, body: dict, out: Path, query: str = "") -> None:
    res = subprocess.run(
        ["curl", "-sS", "-m", "300", "-X", "POST", f"https://api.elevenlabs.io{path}{query}",
         "-H", "xi-api-key: proxy-injected", "-H", "Content-Type: application/json",
         "-d", json.dumps(body, ensure_ascii=False), "-o", str(out), "-w", "%{http_code}"],
        capture_output=True, text=True, check=True)
    if res.stdout.strip() != "200":
        raise RuntimeError(f"{path} HTTP {res.stdout}: {out.read_text('utf-8', 'ignore')[:300]}")


def gen() -> None:
    SFX_DIR.mkdir(exist_ok=True)
    if not (WORK / "music.mp3").is_file():
        eleven("/v1/music", {"prompt": MUSIC_PROMPT, "music_length_ms": 34000}, WORK / "music.mp3",
               "?output_format=mp3_44100_192")
    for name, (text, dur) in SFX.items():
        dst = SFX_DIR / f"{name}.mp3"
        if not dst.is_file():
            eleven("/v1/sound-generation", {"text": text, "duration_seconds": dur, "prompt_influence": 0.6}, dst)
    print("generated music + sfx")


def mix() -> None:
    tl = json.loads((WORK / "timeline.json").read_text("utf-8"))
    st, words, dur = tl["sent_t0"], tl["words"], tl["duration"]

    def wt(word: str, after: float = 0.0) -> float:
        return next(w["t0"] for w in words if w["w"].strip(".,:—?!").lower() == word.lower() and w["t0"] >= after)

    t_food = wt("Еда")
    events = [
        ("boom", 0.0, -6),
        ("whoosh", st[1] - 0.25, -10),
        ("thud", t_food, -8), ("thud", wt("Вода", t_food), -8),
        ("thud", wt("Лекарства", t_food), -8), ("thud", wt("Солнечные", t_food), -8),
        ("whoosh", st[3] - 0.25, -12),
        ("hit", wt("Кроме") - 0.05, -5),
        ("offline", st[5] + 0.35, -10),
        ("powerdown", st[6] + 0.2, -9),
        ("whoosh", wt("Об", st[7]) - 0.25, -12),
        ("riser", max(0.0, st[8] - 1.4), -10),
    ]
    t_krome = wt("Кроме")
    inputs = ["-i", str(WORK / "voice.wav"), "-i", str(WORK / "music.mp3")]
    for name, _, _ in events:
        inputs += ["-i", str(SFX_DIR / f"{name}.mp3")]
    fc = [
        "[0:a]aresample=48000,pan=stereo|c0=c0|c1=c0,asplit=2[v][vsc]",
        # music: -20 dB bed, dips out right before "Кроме" for a beat of silence, fades at the end
        f"[1:a]aresample=48000,atrim=0:{dur:.2f},volume=0.15,"
        f"volume='if(between(t,{t_krome - 0.45:.2f},{t_krome + 0.05:.2f}),0.15,1)':eval=frame,"
        f"afade=t=out:st={dur - 1.2:.2f}:d=1.2[mus]",
        "[mus][vsc]sidechaincompress=threshold=0.04:ratio=4:attack=20:release=250[mduck]",
    ]
    labels = []
    for i, (name, t, db) in enumerate(events):
        ms = int(max(0.0, t) * 1000)
        fc.append(f"[{i + 2}:a]aresample=48000,volume={db}dB,adelay={ms}|{ms}[s{i}]")
        labels.append(f"[s{i}]")
    fc.append(f"[v][mduck]{''.join(labels)}amix=inputs={2 + len(labels)}:normalize=0:duration=first,"
              f"loudnorm=I=-14:TP=-1.5:LRA=9[out]")
    cmd = ["ffmpeg", "-v", "error", "-y", *inputs, "-filter_complex", ";".join(fc), "-map", "[out]",
           "-ar", "48000", "-ac", "2", str(WORK / "mix.wav")]
    subprocess.run(cmd, check=True)
    print("mixed", WORK / "mix.wav")


if __name__ == "__main__":
    {"gen": gen, "mix": mix}[MODE]()
