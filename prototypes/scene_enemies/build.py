#!/usr/bin/env python3
"""Finish the 6 s scene «защищается от врагов»: clean cut instead of the AI morph, 1080p, hold at the end,
voice lines at fixed times, sound design and mix.  usage: build.py WORK OUT.mp4"""
from __future__ import annotations

import json
import subprocess
import sys
from pathlib import Path

import numpy as np
from PIL import Image, ImageFilter

WORK = Path(sys.argv[1]).resolve()
OUT = Path(sys.argv[2])
SRC = WORK / "src" / "in.mp4"
FPS, SW, SH, W, H = 24, 1280, 720, 1920, 1080
A_END, B_START, LAST = 57, 61, 143          # keep frames 0..57, skip the morph 58..60, continue from 61
T_CUT = (A_END + 1) / FPS                     # 2.4167 s in the output
T_B_END = T_CUT + (LAST - B_START + 1) / FPS  # 5.875 s
LINES = json.loads((WORK / "vo" / "lines_out.json").read_text("utf-8"))
VO_AT = [0.65, 2.95, 5.35]                    # line starts: over the gunfight, walking out, looking into the lens
DUR = round(VO_AT[2] + LINES[2]["dur"] + 0.45, 3)
HOLD = DUR - T_B_END
FADE = 0.25


def ease(x: float) -> float:
    x = min(max(x, 0.0), 1.0)
    return 0.5 - 0.5 * np.cos(np.pi * x)


def frames() -> np.ndarray:
    raw = subprocess.run(["ffmpeg", "-v", "error", "-i", str(SRC), "-f", "rawvideo", "-pix_fmt", "rgb24", "-"],
                         capture_output=True, check=True).stdout
    return np.frombuffer(raw, np.uint8).reshape(-1, SH, SW, 3)


def up(img: Image.Image, z: float = 1.0) -> Image.Image:
    if z > 1.0:
        cw, ch = SW / z, SH / z
        box = ((SW - cw) / 2, (SH - ch) * 0.42, (SW + cw) / 2, (SH - ch) * 0.42 + ch)  # push in towards the face
        img = img.resize((W, H), Image.LANCZOS, box=box)
    else:
        img = img.resize((W, H), Image.LANCZOS)
    return img.filter(ImageFilter.UnsharpMask(radius=1.4, percent=55, threshold=2))


def video(tmp: Path) -> None:
    f = frames()
    seq: list[Image.Image] = [up(Image.fromarray(f[i])) for i in range(A_END + 1)]
    for k, i in enumerate(range(B_START, LAST + 1)):
        im = up(Image.fromarray(f[i]))
        if k < 3:  # short flash hides the cut like a muzzle flash
            a = (0.55, 0.25, 0.08)[k]
            im = Image.blend(im, Image.new("RGB", (W, H), (255, 255, 255)), a)
        seq.append(im)
    n_hold = int(round(HOLD * FPS))
    for k in range(n_hold):
        seq.append(up(Image.fromarray(f[LAST]), 1.0 + 0.05 * ease((k + 1) / n_hold)))
    n_fade = int(round(FADE * FPS))
    for k in range(n_fade):
        j = len(seq) - n_fade + k
        seq[j] = Image.blend(seq[j], Image.new("RGB", (W, H)), (k + 1) / n_fade)
    p = subprocess.Popen(["ffmpeg", "-v", "error", "-y", "-f", "rawvideo", "-pix_fmt", "rgb24", "-s", f"{W}x{H}",
                          "-r", str(FPS), "-i", "-", "-c:v", "libx264", "-preset", "slow", "-crf", "17",
                          "-pix_fmt", "yuv420p", str(tmp)], stdin=subprocess.PIPE)
    for im in seq:
        p.stdin.write(im.tobytes())
    p.stdin.close()
    p.wait()
    print(f"video {len(seq)} frames = {len(seq) / FPS:.2f}s (hold {n_hold} frames)")


def audio(tmp: Path) -> None:
    b0 = B_START / FPS
    ins = ["-i", str(SRC), "-i", str(WORK / "music.mp3")]
    sfx = [("gunhall", 0.45, -9), ("gunhall", 1.52, -10), ("cut", T_CUT - 0.28, -5),
           ("sting", VO_AT[2] + LINES[2]["dur"] - 0.05, -6)]
    for name, _, _ in sfx:
        ins += ["-i", str(WORK / "sfx" / f"{name}.mp3")]
    ins += ["-i", str(WORK / "sfx" / "rain.mp3")]
    for ln in LINES:
        ins += ["-i", ln["file"]]
    n_sfx = len(sfx)
    i_rain = 2 + n_sfx
    i_vo0 = i_rain + 1
    fc = [
        # original scene sound with the morph frames cut out (10 ms crossfade), trimmed to the picture
        f"[0:a]aresample=48000,atrim=0:{T_CUT:.4f},asetpts=PTS-STARTPTS[o1]",
        f"[0:a]aresample=48000,atrim={b0:.4f},asetpts=PTS-STARTPTS[o2]",
        f"[o1][o2]acrossfade=d=0.01,atrim=0:{T_B_END:.3f},afade=t=out:st={T_B_END - 0.4:.3f}:d=0.4,volume=1.0[orig]",
        f"[1:a]aresample=48000,atrim=0:{DUR:.3f},volume=-14dB,afade=t=in:d=0.3[mus]",
        f"[{i_rain}:a]aresample=48000,volume=+7dB,afade=t=in:d=0.35,adelay={int(T_CUT * 1000)}|{int(T_CUT * 1000)}[rain]",
    ]
    lab = ["[orig]", "[mus]", "[rain]"]
    for k, (name, t, db) in enumerate(sfx):
        ms = int(t * 1000)
        fc.append(f"[{2 + k}:a]aresample=48000,volume={db}dB,adelay={ms}|{ms}[s{k}]")
        lab.append(f"[s{k}]")
    vo = []
    for k, t in enumerate(VO_AT):
        ms = int(t * 1000)
        fc.append(f"[{i_vo0 + k}:a]aresample=48000,highpass=f=80,acompressor=threshold=0.12:ratio=3:attack=8:release=120,volume=+9dB,"
                  f"pan=stereo|c0=c0|c1=c0,adelay={ms}|{ms}[v{k}]")
        vo.append(f"[v{k}]")
    fc.append(f"{''.join(vo)}amix=inputs={len(vo)}:normalize=0,apad[vo]")
    fc.append("[vo]asplit=2[vo1][vosc]")
    fc.append(f"{''.join(lab)}amix=inputs={len(lab)}:normalize=0[bed]")
    fc.append("[bed][vosc]sidechaincompress=threshold=0.015:ratio=8:attack=8:release=300[bedd]")
    fc.append(f"[vo1][bedd]amix=inputs=2:normalize=0,atrim=0:{DUR:.3f},afade=t=out:st={DUR - FADE:.3f}:d={FADE},"
              f"loudnorm=I=-14:TP=-1.5:LRA=11[out]")
    subprocess.run(["ffmpeg", "-v", "error", "-y", *ins, "-filter_complex", ";".join(fc), "-map", "[out]",
                    "-ar", "48000", "-ac", "2", str(tmp)], check=True)
    print("audio ok")


def main() -> None:
    v, a = WORK / "v.mp4", WORK / "a.wav"
    video(v)
    audio(a)
    subprocess.run(["ffmpeg", "-v", "error", "-y", "-i", str(v), "-i", str(a), "-c:v", "copy", "-c:a", "aac",
                    "-b:a", "256k", "-shortest", "-movflags", "+faststart", str(OUT)], check=True)
    print("done", OUT, f"{DUR:.2f}s")


if __name__ == "__main__":
    main()
