#!/usr/bin/env python3
"""Astra lip-reading short in the "Мульт" (cream paper) style: shot list as data -> MP4.

usage: render_astra.py WORK OUT.mp4 [--plan]   (--plan only writes sfx_events.json)
"""
from __future__ import annotations

import json
import math
import subprocess
import sys
from functools import lru_cache
from pathlib import Path

import numpy as np
from PIL import Image, ImageDraw, ImageFilter, ImageFont

W, H, FPS = 1080, 1920, 30
WORK = Path(sys.argv[1]).resolve()
OUT = Path(sys.argv[2]) if len(sys.argv) > 2 else WORK / "out.mp4"
A = WORK / "assets"
F_BLACK = "/usr/share/fonts/opentype/inter/InterDisplay-Black.otf"
F_BOLD = "/usr/share/fonts/opentype/inter/InterDisplay-Bold.otf"
INK = (30, 32, 38)
TERRA = (200, 75, 36)
COBALT = (36, 99, 166)
CREAM = (244, 239, 228)
CAP_Y = 1500
HEAD_Y = 380


@lru_cache(maxsize=64)
def font(path: str, size: int) -> ImageFont.FreeTypeFont:
    return ImageFont.truetype(path, size)


def ease(x: float) -> float:
    x = min(max(x, 0.0), 1.0)
    return 1 - (1 - x) ** 3


def pop(x: float) -> float:
    """0..1 with a small overshoot — for things that 'land'."""
    x = min(max(x, 0.0), 1.0)
    return 1 + 2.2 * (x - 1) ** 3 + 1.2 * (x - 1) ** 2 if x < 1 else 1.0


def shadow(layer: Image.Image, blur: int = 16, alpha: float = 0.28, dy: int = 8) -> Image.Image:
    a = layer.getchannel("A").filter(ImageFilter.GaussianBlur(blur)).point(lambda v: int(v * alpha))
    sh = Image.new("RGBA", layer.size, (0, 0, 0, 0))
    sh.putalpha(a)
    out = Image.new("RGBA", layer.size, (0, 0, 0, 0))
    out.alpha_composite(sh, (0, dy))
    out.alpha_composite(layer)
    return out


def text_block(lines: list[list[tuple[str, tuple]]], f: ImageFont.FreeTypeFont, cy: int, *,
               pill: tuple | None = None, pad: tuple[int, int] = (34, 18), gap: int = 10,
               radius: int = 28) -> Image.Image:
    layer = Image.new("RGBA", (W, H), (0, 0, 0, 0))
    d = ImageDraw.Draw(layer)
    asc, desc = f.getmetrics()
    lh = asc + desc
    widths = [sum(d.textlength(t, font=f) for t, _ in ln) for ln in lines]
    total = len(lines) * lh + (len(lines) - 1) * gap
    y0 = cy - total // 2
    if pill:
        bw = max(widths) + 2 * pad[0]
        d.rounded_rectangle((W / 2 - bw / 2, y0 - pad[1], W / 2 + bw / 2, y0 + total + pad[1]), radius, fill=pill)
    y = y0
    for ln, wdt in zip(lines, widths):
        x = (W - wdt) / 2
        for t, col in ln:
            d.text((x, y - 4), t, font=f, fill=col)
            x += d.textlength(t, font=f)
        y += lh + gap
    return shadow(layer) if pill else layer


def words_line(text: str, accents: set[str], color=INK, accent=TERRA) -> list[tuple[str, tuple]]:
    toks = text.split(" ")
    return [(t + (" " if i < len(toks) - 1 else ""), accent if t.strip("?.,!") in accents else color)
            for i, t in enumerate(toks)]


# ---------- assets ----------

@lru_cache(maxsize=16)
def load(name: str) -> Image.Image:
    return Image.open(A / name).convert("RGB")


def kb(img: Image.Image, z: float, cx: float = 0.5, cy: float = 0.5) -> Image.Image:
    sw, sh = img.size
    base_w = min(sw, sh * W / H)
    cw = base_w / z
    ch = cw * H / W
    x0 = min(max(cx * sw - cw / 2, 0), sw - cw)
    y0 = min(max(cy * sh - ch / 2, 0), sh - ch)
    return img.resize((W, H), Image.BILINEAR, box=(x0, y0, x0 + cw, y0 + ch))


def fade_to_cream(img: Image.Image, k: float) -> Image.Image:
    a = np.asarray(img).astype(np.float32)
    return Image.fromarray((a * (1 - k) + np.array(CREAM, np.float32) * k).astype(np.uint8))


def load_veo() -> np.ndarray | None:
    p = A / "a1_veo.mp4"
    if not p.is_file():
        return None
    raw = subprocess.run(["ffmpeg", "-v", "error", "-i", str(p), "-vf",
                          f"fps={FPS},scale={W}:{H}:force_original_aspect_ratio=increase,crop={W}:{H}",
                          "-f", "rawvideo", "-pix_fmt", "rgb24", "-"], capture_output=True, check=True).stdout
    return np.frombuffer(raw, np.uint8).reshape(-1, H, W, 3)


# ---------- timeline ----------

TL = json.loads((WORK / "timeline.json").read_text("utf-8"))
WORDS = TL["words"]
ST = TL["sent_t0"]
DUR = TL["duration"]
T_END_SPEECH = WORDS[-1]["t1"]


def wt(word: str, after: float = 0.0) -> float:
    for w in WORDS:
        if w["w"].strip(".,:—?!").lower() == word.lower() and w["t0"] >= after - 1e-6:
            return w["t0"]
    raise KeyError(word)


t_pochti = ST[1]
t_8 = wt("8%", ST[2])
t_4prog = wt("4", ST[3])
t_72 = wt("72%", ST[3])
t_4of5 = wt("4", ST[4])
t_najti = wt("находит", ST[8])
t_tail = T_END_SPEECH + 0.15

# sentences: 0 hook, 1 «Почти.», 2 volkov 8%, 3 four programs 72%, 4 pin, 5 ten tries, 6 sound, 7 can't lip-read, 8 finds program
SHOTS = [
    dict(k="veo", t0=0.0, t1=ST[2]),
    dict(k="test", t0=ST[2], t1=ST[3]),
    dict(k="four", t0=ST[3], t1=ST[4]),
    dict(k="phone", t0=ST[4], t1=ST[6]),
    dict(k="sound", t0=ST[6], t1=ST[7]),
    dict(k="lips", t0=ST[7], t1=ST[8]),
    dict(k="tool", t0=ST[8], t1=t_tail),
    dict(k="tail", t0=t_tail, t1=DUR + 1),
]

SFX_EVENTS = [
    ["pop", 0.05, -10],
    ["stamp", t_pochti - 0.02, -6],
    ["whoosh", ST[2] - 0.2, -12],
    ["pop", t_8 - 0.03, -7],
    ["whoosh", ST[3] - 0.2, -12],
    ["ticks", t_72 - 0.05, -10],
    ["pop", t_72 + 0.55, -8],
    ["whoosh", ST[4] - 0.2, -12],
    ["taps", ST[4] + 0.4, -12],
    ["pop", t_4of5 - 0.03, -7],
    ["whoosh", ST[6] - 0.2, -12],
    ["whoosh", ST[7] - 0.2, -12],
    ["whoosh", ST[8] - 0.2, -12],
    ["pop", t_najti - 0.03, -9],
]

# ---------- layout: place a whole frame scaled/shifted on paper (keeps everything inside the safe zone) ----------

@lru_cache(maxsize=16)
def paper_of(name: str) -> tuple:
    a = np.asarray(load(name)).astype(np.float32)
    edge = np.concatenate([a[:40].reshape(-1, 3), a[-40:].reshape(-1, 3), a[:, :40].reshape(-1, 3), a[:, -40:].reshape(-1, 3)])
    return tuple(int(v) for v in np.median(edge, axis=0))


def place(img: Image.Image, s: float, dx: float = 0.0, dy: float = 0.0, paper: tuple = CREAM) -> Image.Image:
    """Whole image scaled by s (1.0 = fills the 9:16 frame) and centred at (0.5+dx, 0.5+dy) of the frame.
    Uncovered areas are paper colour; the image edge is feathered so no seam shows."""
    w, h = max(2, int(W * s)), max(2, int(H * s))
    x0 = int(W / 2 + dx * W - w / 2)
    y0 = int(H / 2 + dy * H - h / 2)
    canvas = Image.new("RGB", (W, H), paper)
    im = img.resize((w, h), Image.BILINEAR)
    fe = 70
    rx = np.minimum(np.arange(w), np.arange(w)[::-1]).astype(np.float32)
    ry = np.minimum(np.arange(h), np.arange(h)[::-1]).astype(np.float32)
    # feather only edges that land inside the frame
    if x0 <= 0:
        rx[: -x0 + 1] = fe
    if x0 + w >= W:
        rx[W - x0 - 1:] = fe
    if y0 <= 0:
        ry[: -y0 + 1] = fe
    if y0 + h >= H:
        ry[H - y0 - 1:] = fe
    rx = np.minimum(np.maximum(rx, 0), fe) / fe
    ry = np.minimum(np.maximum(ry, 0), fe) / fe
    mask = Image.fromarray((np.minimum.outer(ry, rx) * 255).astype(np.uint8))
    canvas.paste(im, (x0, y0), mask)
    return canvas


HOOK = text_block([words_line("ЧИТАЕТ", set()), words_line("ПО ГУБАМ?", {"ГУБАМ?"})],
                  font(F_BLACK, 124), HEAD_Y, pill=(255, 255, 255, 230), pad=(40, 22))


@lru_cache(maxsize=4)
def stamp() -> Image.Image:
    f = font(F_BLACK, 132)
    d = ImageDraw.Draw(Image.new("RGBA", (10, 10)))
    tw = int(d.textlength("ПОЧТИ", font=f))
    s = Image.new("RGBA", (tw + 80, 220), (0, 0, 0, 0))
    dd = ImageDraw.Draw(s)
    dd.rounded_rectangle((8, 8, s.width - 8, s.height - 8), 22, outline=TERRA, width=12, fill=(255, 255, 255, 200))
    dd.text((40, 26), "ПОЧТИ", font=f, fill=TERRA)
    return s.rotate(-9, expand=True, resample=Image.BICUBIC)


@lru_cache(maxsize=8)
def tag(text: str, y: int = 290) -> Image.Image:
    return text_block([[(text, COBALT)]], font(F_BOLD, 44), y, pill=(255, 255, 255, 235), pad=(28, 14), radius=24)


@lru_cache(maxsize=64)
def big_number(value: str, label: str, y: int = 760) -> Image.Image:
    layer = text_block([[(value, TERRA)]], font(F_BLACK, 290), y)
    layer.alpha_composite(text_block([[(label, INK)]], font(F_BOLD, 66), y + 230))
    return layer


def scaled(layer: Image.Image, s: float, cx: int = W // 2, cy: int = 860) -> Image.Image:
    if abs(s - 1) < 1e-3:
        return layer
    lw, lh = int(W * s), int(H * s)
    r = layer.resize((lw, lh), Image.BILINEAR)
    out = Image.new("RGBA", (W, H), (0, 0, 0, 0))
    out.alpha_composite(r, (int(cx - cx * s), int(cy - cy * s)))
    return out


# ---------- captions ----------

def build_chunks() -> list[dict]:
    chunks, cur = [], []
    for i, w in enumerate(WORDS):
        if cur:
            txt = " ".join(WORDS[j]["w"] for j in cur + [i])
            if len(cur) >= 3 or len(txt) > 19 or WORDS[cur[-1]]["sent"] != w["sent"]:
                chunks.append(cur)
                cur = []
        cur.append(i)
        if w["w"][-1:] in ".,!?:":
            chunks.append(cur)
            cur = []
    if cur:
        chunks.append(cur)
    out = []
    for k, c in enumerate(chunks):
        t1 = WORDS[chunks[k + 1][0]]["t0"] if k + 1 < len(chunks) else WORDS[c[-1]]["t1"] + 0.15
        out.append({"idx": tuple(c), "t0": WORDS[c[0]]["t0"], "t1": t1})
    return out


CHUNKS = build_chunks()


@lru_cache(maxsize=512)
def caption_img(idx: tuple, active: int) -> Image.Image:
    size = 76
    d = ImageDraw.Draw(Image.new("RGBA", (10, 10)))
    while True:
        f = font(F_BLACK, size)
        parts = [(WORDS[j]["w"].upper() + (" " if n < len(idx) - 1 else ""), TERRA if j == active else INK)
                 for n, j in enumerate(idx)]
        if sum(d.textlength(t, font=f) for t, _ in parts) <= 920 or size <= 54:
            break
        size -= 6
    return text_block([parts], f, CAP_Y, pill=(255, 255, 255, 238), pad=(30, 16), radius=26)


def caption_at(t: float) -> Image.Image | None:
    for c in CHUNKS:
        if c["t0"] <= t < c["t1"]:
            act = c["idx"][0]
            for j in c["idx"]:
                if WORDS[j]["t0"] <= t:
                    act = j
            return caption_img(c["idx"], act)
    return None


# ---------- frames ----------

def frame_at(t: float, veo: np.ndarray | None) -> Image.Image:
    sh = next(x for x in SHOTS if x["t0"] <= t < x["t1"])
    lt, p, k = t - sh["t0"], (t - sh["t0"]) / max(1e-3, sh["t1"] - sh["t0"]), sh["k"]
    over: list[Image.Image] = []
    paper = paper_of("a1_hook.jpg")
    if k == "veo":
        sc = 0.92 + (0.10 * ease((t - t_pochti) / 0.2) if t >= t_pochti else 0.0)
        src = Image.fromarray(veo[min(len(veo) - 1, int(t * FPS))]) if veo is not None else load("a1_hook.jpg")
        base = place(src, sc, 0.0, 0.02, paper)
        over.append(HOOK)
        if t >= t_pochti:
            st = stamp()
            s_ = 1.6 - 0.6 * pop((t - t_pochti) / 0.22)
            r = st.resize((int(st.width * s_), int(st.height * s_)), Image.BILINEAR)
            lay = Image.new("RGBA", (W, H), (0, 0, 0, 0))
            lay.alpha_composite(r, (W // 2 - r.width // 2 + 110, 640 - r.height // 2))
            over.append(shadow(lay, 14, 0.25))
    elif k == "test":
        base = place(load("a2_test.jpg"), 1.04 + 0.05 * p, 0.0, 0.03, paper_of("a2_test.jpg"))
        over.append(tag("ТЕСТ: АЛЕКС ВОЛКОВ, ПОДКАСТ THURSDAI"))
        if t >= t_8:
            base = fade_to_cream(base, 0.62 * ease((t - t_8) / 0.2))
            over.append(scaled(big_number("8%", "слов угадала сама"), 1.25 - 0.25 * pop((t - t_8) / 0.25)))
    elif k == "four":
        # hard cut straight into the whole scheme, lifted ~10% above the captions
        sc = 0.86 + 0.025 * p + (0.012 * math.sin(math.pi * min(1.0, (t - t_4prog) / 0.3)) if t >= t_4prog else 0.0)
        base = place(load("a3_four.jpg"), sc, 0.0, -0.10, paper_of("a3_four.jpg"))
        if t >= t_72:
            base = fade_to_cream(base, 0.62 * ease((t - t_72) / 0.2))
            v = int(round(8 + 64 * ease((t - t_72) / 0.6)))
            over.append(big_number(f"{v}%", "с 4 программами"))
    elif k == "phone":
        base = kb(load("a4_phone.jpg"), 1.28 + 0.07 * p, 0.5, 0.47)
        over.append(tag("ТЕСТ: СТАРТАП INTELLIGENCE", 560))   # below the ceiling camera, above the phone
        if t >= t_4of5:
            base = fade_to_cream(base, 0.62 * ease((t - t_4of5) / 0.2))
            label = "видео — код угадан" if t < ST[5] else "по 10 попыток"
            over.append(scaled(big_number("4 из 5", label, 840), 1.25 - 0.25 * pop((t - t_4of5) / 0.25), cy=940))
    elif k == "sound":
        pulse = 0.012 * math.sin(2 * math.pi * 3.2 * lt)
        base = place(load("a5_sound.jpg"), 0.82 + 0.03 * p + pulse, -0.05, 0.0, paper_of("a5_sound.jpg"))
    elif k == "lips":
        src = Image.fromarray(veo[min(len(veo) - 1, int((2.5 + lt) * FPS))]) if veo is not None else load("a1_hook.jpg")
        base = kb(src, 2.0 + 0.25 * p, 0.5, 0.43)
    elif k == "tool":
        z = 1.0 + 0.04 * p + (0.06 * ease((t - t_najti) / 0.25) if t >= t_najti else 0.0)
        base = place(load("a6_tool.jpg"), 0.90 * z, -0.04, 0.0, paper_of("a6_tool.jpg"))
    else:  # tail: the very first frame again -> seamless loop
        src = Image.fromarray(veo[0]) if veo is not None else load("a1_hook.jpg")
        base = place(src, 0.92, 0.0, 0.02, paper)
        over.append(HOOK)
    base = base.convert("RGBA")
    for o in over:
        base.alpha_composite(o)
    if k != "tail":
        cap = caption_at(t)
        if cap is not None:
            base.alpha_composite(cap)
    return base.convert("RGB")


def main() -> None:
    (WORK / "sfx_events.json").write_text(json.dumps(SFX_EVENTS), "utf-8")
    if "--plan" in sys.argv:
        print("plan written")
        return
    veo = load_veo()
    n = int(math.ceil(DUR * FPS))
    audio = WORK / "mix.wav" if (WORK / "mix.wav").is_file() else WORK / "voice.wav"
    cmd = ["ffmpeg", "-v", "error", "-y", "-f", "rawvideo", "-pix_fmt", "rgb24", "-s", f"{W}x{H}", "-r", str(FPS),
           "-i", "-"]
    if audio.is_file():
        cmd += ["-i", str(audio), "-c:a", "aac", "-b:a", "192k", "-shortest"]
    cmd += ["-c:v", "libx264", "-preset", "medium", "-crf", "18", "-pix_fmt", "yuv420p", "-movflags", "+faststart",
            str(OUT)]
    proc = subprocess.Popen(cmd, stdin=subprocess.PIPE)
    for i in range(n):
        proc.stdin.write(frame_at(i / FPS, veo).tobytes())
    proc.stdin.close()
    proc.wait()
    print("rendered", OUT, f"{DUR:.2f}s", "veo" if veo is not None else "no-veo")


if __name__ == "__main__":
    main()
