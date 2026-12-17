#!/usr/bin/env python3
"""Voiceover: one ElevenLabs call per sentence, stitched with chosen pauses -> voice.wav + timeline.json.

Fixes over the first prototype:
- the text goes through twidgest-bot's ru_accentuator exactly like the production worker
  (sanitize punctuation -> phonetics `Claude -> Клод`, `OpenAI -> Оупен-Эй-Ай`, % declension -> selective stress),
  and captions get the original spelling back via `restore_tts_display_words`;
- every sentence is cut at the aligned end of its last word, so a syllable of `next_text` cannot leak in;
- a sentence is re-generated (new seed) if there is speech-like energy inside a gap between two words
  that has no punctuation (stray syllables like «ам…», «на…»).

usage: tts.py WORK --voice VOICE_ID [--mock] [--twidgest /home/user/twidgest-bot]
script: WORK/script.json = [[sentence, pause_after_s], ...]
"""
from __future__ import annotations

import argparse
import base64
import json
import subprocess
import sys
import wave
from pathlib import Path

import numpy as np

SR = 48000
MODEL = "eleven_multilingual_v2"
VOICE_SETTINGS = {"stability": 0.42, "similarity_boost": 0.82, "style": 0.28, "speed": 1.06, "use_speaker_boost": True}
GAP_MAX_S = 0.26        # silence between words without punctuation longer than this is suspicious
GAP_RMS_MAX = 0.018     # ...and if it is not silent, it is a stray syllable
MAX_TRIES = 4


def prepare(text: str, ra) -> tuple[str, dict]:
    s = ra.sanitize_ru_tts_punctuation(text)
    s, rev = ra.normalize_ru_tts_phonetics(s)
    s = ra.accentuate_ru_text(s, mode="selective", use_model=False)
    return s, rev


def mp3_to_pcm(mp3: bytes) -> np.ndarray:
    out = subprocess.run(["ffmpeg", "-v", "error", "-i", "-", "-ac", "1", "-ar", str(SR), "-f", "s16le", "-"],
                         input=mp3, capture_output=True, check=True).stdout
    return np.frombuffer(out, np.int16).astype(np.float32) / 32768.0


def align_words(chars: list[str], starts: list[float], ends: list[float]) -> list[dict]:
    words, cur, t0, t1 = [], "", None, None
    for ch, s, e in zip(chars, starts, ends):
        if ch.isspace():
            if cur:
                words.append({"word": cur, "t0": t0, "t1": t1})
            cur, t0 = "", None
            continue
        if t0 is None:
            t0 = s
        cur += ch
        t1 = e
    if cur:
        words.append({"word": cur, "t0": t0, "t1": t1})
    return [w for w in words if any(c.isalnum() for c in w["word"])]


def tts_call(text: str, prev: str, nxt: str, voice: str, seed: int) -> dict:
    body = {"text": text, "model_id": MODEL, "voice_settings": VOICE_SETTINGS, "seed": seed,
            "previous_text": prev, "next_text": nxt}
    res = subprocess.run(
        ["curl", "-sS", "-m", "120", "-X", "POST",
         f"https://api.elevenlabs.io/v1/text-to-speech/{voice}/with-timestamps?output_format=mp3_44100_192",
         "-H", "xi-api-key: proxy-injected", "-H", "Content-Type: application/json",
         "-d", json.dumps(body, ensure_ascii=False)], capture_output=True, text=True, check=True)
    data = json.loads(res.stdout)
    if "audio_base64" not in data:
        raise RuntimeError(res.stdout[:400])
    return data


def stray_gaps(pcm: np.ndarray, words: list[dict]) -> list[str]:
    bad = []
    for a, b in zip(words, words[1:]):
        if a["word"][-1:] in ".,!?:;—-":
            continue
        g0, g1 = a["t1"] + 0.03, b["t0"] - 0.03
        if g1 - g0 < GAP_MAX_S:
            continue
        seg = pcm[int(g0 * SR):int(g1 * SR)]
        if len(seg) and float(np.sqrt(np.mean(seg ** 2))) > GAP_RMS_MAX:
            bad.append(f"{a['word']} … {b['word']} ({g1 - g0:.2f}s)")
    return bad


def cut(pcm: np.ndarray, words: list[dict]) -> tuple[np.ndarray, list[dict]]:
    a = max(0, int((words[0]["t0"] - 0.04) * SR))
    b = min(len(pcm), int((words[-1]["t1"] + 0.12) * SR))
    seg = pcm[a:b].copy()
    fo = min(len(seg), int(0.03 * SR))
    seg[-fo:] *= np.linspace(1.0, 0.0, fo, dtype=np.float32)   # no click at the cut
    off = a / SR
    return seg, [{**w, "t0": w["t0"] - off, "t1": w["t1"] - off} for w in words]


def live_sentence(text: str, prev: str, nxt: str, voice: str, ra, idx: int) -> tuple[np.ndarray, list[dict], dict]:
    say, rev = prepare(text, ra)
    report = {"text": text, "tts_text": say, "tries": []}
    for k in range(MAX_TRIES):
        seed = 1000 + idx * 37 + k * 101
        data = tts_call(say, prev, nxt, voice, seed)
        pcm = mp3_to_pcm(base64.b64decode(data["audio_base64"]))
        al = data.get("alignment") or data["normalized_alignment"]
        words = align_words(al["characters"], al["character_start_times_seconds"], al["character_end_times_seconds"])
        bad = stray_gaps(pcm, words)
        report["tries"].append({"seed": seed, "stray": bad})
        if not bad:
            break
    shown = ra.restore_tts_display_words(words, rev) if rev else words
    for w in shown:
        w["word"] = ra.strip_stress_marks(w["word"])
    pcm, shown = cut(pcm, shown)
    return pcm, shown, report


def apply_display_map(words: list[dict], mapping: dict[str, str]) -> list[dict]:
    """Spoken words -> on-screen form for captions (`восемь процентов` -> `8%`), keeping t0 of the first
    and t1 of the last word and the trailing punctuation of the last word. TTS text stays in words."""
    if not mapping:
        return words
    rules = sorted(((tuple(k.lower().split()), v) for k, v in mapping.items()), key=lambda kv: -len(kv[0]))
    core = lambda w: w.strip(".,!?:;—«»\"").lower().replace("ё", "е")
    out, i = [], 0
    while i < len(words):
        for seq, disp in rules:
            n = len(seq)
            if [core(w["word"]) for w in words[i:i + n]] == [x.replace("ё", "е") for x in seq]:
                last = words[i + n - 1]["word"]
                tail = last[len(last.rstrip(".,!?:;—»")):]
                out.append({**words[i], "word": disp + tail, "t1": words[i + n - 1]["t1"]})
                i += n
                break
        else:
            out.append(words[i])
            i += 1
    return out


def mock_sentence(text: str) -> tuple[np.ndarray, list[dict], dict]:
    words, t = [], 0.05
    for w in text.split():
        d = 0.06 + len(w.strip(".,—?")) / 13.5
        if any(c.isalnum() for c in w):
            words.append({"word": w, "t0": t, "t1": t + d})
        t += d + 0.04
    n = int((t + 0.05) * SR)
    tt = np.arange(n) / SR
    pcm = (0.12 * np.sin(2 * np.pi * 140 * tt) * (0.5 + 0.5 * np.sin(2 * np.pi * 4 * tt)) ** 2).astype(np.float32)
    return pcm, words, {"text": text, "mock": True}


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("work")
    ap.add_argument("--voice", default="")
    ap.add_argument("--mock", action="store_true")
    ap.add_argument("--twidgest", default="/home/user/twidgest-bot")
    a = ap.parse_args()
    work = Path(a.work)
    sys.path.insert(0, a.twidgest)
    from core import ru_accentuator as ra  # noqa: E402

    rows = json.loads((work / "script.json").read_text("utf-8"))
    script = [(r[0], r[1]) for r in rows]
    shows = [r[2] if len(r) > 2 else {} for r in rows]
    parts = [np.zeros(int(0.25 * SR), np.float32)]
    words_all, sent_t0, reports, t = [], [], [], 0.25
    for i, (text, pause) in enumerate(script):
        prev = " ".join(s for s, _ in script[:i])[-300:]
        nxt = " ".join(s for s, _ in script[i + 1:])[:300]
        pcm, words, rep = mock_sentence(text) if a.mock else live_sentence(text, prev, nxt, a.voice, ra, i)
        words = apply_display_map(words, shows[i])
        reports.append(rep)
        sent_t0.append(round(t, 3))
        for w in words:
            words_all.append({"w": w["word"], "t0": round(t + w["t0"], 3), "t1": round(t + w["t1"], 3), "sent": i})
        parts += [pcm, np.zeros(int(pause * SR), np.float32)]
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
    (work / "tts_report.json").write_text(json.dumps(reports, ensure_ascii=False, indent=1), "utf-8")
    print(f"voice {dur}s, {len(words_all)} words")
    for r in reports:
        tries = r.get("tries") or []
        if tries:
            print(f"- {r['tts_text']!r}: tries={len(tries)} stray_last={tries[-1]['stray']}")


if __name__ == "__main__":
    main()
