#!/usr/bin/env python3
"""Voiceover for remake 75: one ElevenLabs call per sentence (with previous/next text for prosody),
stitched with chosen pauses. Writes voice.wav + timeline.json with word timings.

usage: tts.py WORK_DIR --mock | --voice VOICE_ID [--model eleven_multilingual_v2]
"""
from __future__ import annotations

import argparse
import base64
import json
import subprocess
import wave
from pathlib import Path

import numpy as np

SR = 48000
# (sentence, pause after, seconds)
SCRIPT = [
    ("Сотрудник Anthropic готовится к концу света.", 0.30),
    ("Это компания, которая делает нейросеть Claude.", 0.30),
    ("Еда. Вода. Лекарства. Солнечные панели.", 0.30),
    ("Обычный набор выживальщика.", 0.30),
    ("Кроме одной вещи —", 0.40),
    ("языковой модели, которая работает без интернета.", 0.35),
    ("Даже если рухнет всё, ИИ останется у него под рукой.", 0.45),
    ("Зачем — он не объяснил. Об этом написало издание The Information.", 0.50),
    ("А вы бы взяли ИИ с собой в бункер?", 0.70),
]
VOICE_SETTINGS = {"stability": 0.42, "similarity_boost": 0.82, "style": 0.28, "speed": 1.06, "use_speaker_boost": True}


def mp3_to_pcm(mp3: bytes) -> np.ndarray:
    out = subprocess.run(["ffmpeg", "-v", "error", "-i", "-", "-ac", "1", "-ar", str(SR), "-f", "s16le", "-"],
                         input=mp3, capture_output=True, check=True).stdout
    return np.frombuffer(out, np.int16).astype(np.float32) / 32768.0


def words_from_alignment(text: str, chars: list[str], starts: list[float], ends: list[float]) -> list[dict]:
    words, cur, t0, t1 = [], "", None, None
    for ch, s, e in zip(chars, starts, ends):
        if ch.isspace():
            if cur:
                words.append({"w": cur, "t0": t0, "t1": t1})
            cur, t0 = "", None
            continue
        if t0 is None:
            t0 = s
        cur += ch
        t1 = e
    if cur:
        words.append({"w": cur, "t0": t0, "t1": t1})
    return [w for w in words if any(c.isalnum() for c in w["w"])]


def mock_sentence(text: str) -> tuple[np.ndarray, list[dict]]:
    words, t = [], 0.05
    for w in text.split():
        d = 0.06 + len(w.strip(".,—?")) / 13.5
        if w != "—":
            words.append({"w": w, "t0": round(t, 3), "t1": round(t + d, 3)})
        t += d + 0.04
    n = int((t + 0.05) * SR)
    tt = np.arange(n) / SR
    pcm = (0.12 * np.sin(2 * np.pi * 140 * tt) * (0.5 + 0.5 * np.sin(2 * np.pi * 4 * tt)) ** 2).astype(np.float32)
    return pcm, words


def live_sentence(text: str, prev: str, nxt: str, voice: str, model: str) -> tuple[np.ndarray, list[dict]]:
    body = {"text": text, "model_id": model, "voice_settings": VOICE_SETTINGS,
            "previous_text": prev, "next_text": nxt}
    res = subprocess.run(
        ["curl", "-sS", "-m", "120", "-X", "POST",
         f"https://api.elevenlabs.io/v1/text-to-speech/{voice}/with-timestamps?output_format=mp3_44100_192",
         "-H", "xi-api-key: proxy-injected", "-H", "Content-Type: application/json",
         "-d", json.dumps(body, ensure_ascii=False)], capture_output=True, text=True, check=True)
    data = json.loads(res.stdout)
    if "audio_base64" not in data:
        raise RuntimeError(res.stdout[:400])
    pcm = mp3_to_pcm(base64.b64decode(data["audio_base64"]))
    al = data.get("normalized_alignment") or data["alignment"]
    words = words_from_alignment(text, al["characters"], al["character_start_times_seconds"],
                                 al["character_end_times_seconds"])
    return pcm, words


def trim(pcm: np.ndarray, words: list[dict]) -> tuple[np.ndarray, list[dict]]:
    """Cut leading/trailing silence so that our own pauses are exact."""
    thr = 0.01
    idx = np.where(np.abs(pcm) > thr)[0]
    if len(idx) == 0:
        return pcm, words
    a = max(0, idx[0] - int(0.03 * SR))
    b = min(len(pcm), idx[-1] + int(0.08 * SR))
    off = a / SR
    return pcm[a:b], [{**w, "t0": max(0.0, w["t0"] - off), "t1": max(0.0, w["t1"] - off)} for w in words]


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("work")
    ap.add_argument("--mock", action="store_true")
    ap.add_argument("--voice", default="")
    ap.add_argument("--model", default="eleven_multilingual_v2")
    a = ap.parse_args()
    work = Path(a.work)
    parts, words_all, sent_t0, t = [], [], [], 0.25  # small lead-in so frame 0 is not mid-syllable
    parts.append(np.zeros(int(0.25 * SR), np.float32))
    for i, (text, pause) in enumerate(SCRIPT):
        prev = " ".join(s for s, _ in SCRIPT[:i])[-300:]
        nxt = " ".join(s for s, _ in SCRIPT[i + 1:])[:300]
        pcm, words = mock_sentence(text) if a.mock else live_sentence(text, prev, nxt, a.voice, a.model)
        pcm, words = trim(pcm, words)
        sent_t0.append(round(t, 3))
        for w in words:
            words_all.append({"w": w["w"], "t0": round(t + w["t0"], 3), "t1": round(t + w["t1"], 3), "sent": i})
        parts.append(pcm)
        parts.append(np.zeros(int(pause * SR), np.float32))
        t += len(pcm) / SR + pause
    pcm = np.concatenate(parts)
    with wave.open(str(work / "voice.wav"), "wb") as wf:
        wf.setnchannels(1)
        wf.setsampwidth(2)
        wf.setframerate(SR)
        wf.writeframes((np.clip(pcm, -1, 1) * 32767).astype(np.int16).tobytes())
    dur = round(len(pcm) / SR, 3)
    (work / "timeline.json").write_text(json.dumps({"words": words_all, "sent_t0": sent_t0, "duration": dur},
                                                   ensure_ascii=False, indent=1), "utf-8")
    print("voice", dur, "s,", len(words_all), "words, mock" if a.mock else "live")


if __name__ == "__main__":
    main()
