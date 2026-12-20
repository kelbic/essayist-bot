#!/usr/bin/env python3
"""Voice each line separately (for placing at absolute times) with the shared tts.py checks."""
import json, sys, wave
from pathlib import Path
import numpy as np
sys.path.insert(0, str(Path(__file__).parent))
sys.path.insert(0, str(Path(__file__).parent.parent / "astra"))
import tts

tts.VOICE_SETTINGS = {"stability": 0.55, "similarity_boost": 0.80, "style": 0.22, "speed": 0.94, "use_speaker_boost": True}
work, voice = Path(sys.argv[1]), sys.argv[2]
sys.path.insert(0, "/home/user/twidgest-bot")
from core import ru_accentuator as ra
lines = json.loads((work / "lines.json").read_text("utf-8"))
texts = [l["text"] for l in lines]
out = []
for i, l in enumerate(lines):
    prev = " ".join(texts[:i]); nxt = " ".join(texts[i + 1:])
    pcm, words, rep = tts.live_sentence(l["text"], prev, nxt, voice, ra, i)
    p = work / "vo" / f"line{i}.wav"
    with wave.open(str(p), "wb") as wf:
        wf.setnchannels(1); wf.setsampwidth(2); wf.setframerate(tts.SR)
        wf.writeframes((np.clip(pcm, -1, 1) * 32767).astype(np.int16).tobytes())
    out.append({"text": l["text"], "file": str(p), "dur": round(len(pcm) / tts.SR, 3),
                "words": words, "tries": rep["tries"], "tts_text": rep["tts_text"]})
    print(f"{l['text']!r}: {len(pcm)/tts.SR:.2f}s tries={len(rep['tries'])} stray={rep['tries'][-1]['stray']}")
(work / "vo" / "lines_out.json").write_text(json.dumps(out, ensure_ascii=False, indent=1), "utf-8")
