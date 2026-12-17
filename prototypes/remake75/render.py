#!/usr/bin/env python3
"""Prototype renderer for remake of video 75: shot list (data) -> MP4.

Inputs (in WORK dir):
  timeline.json  {"words":[{"w","t0","t1","sent"}], "sent_t0":[...], "duration": float}
  voice.wav      voiceover (optional for silent preview)
  mix.wav        final audio mix (optional; preferred over voice.wav)
  assets/*.jpg, assets/s1_veo.mp4
"""
from __future__ import annotations

import json
import math
import random
import subprocess
import sys
from functools import lru_cache
from pathlib import Path

import numpy as np
from PIL import Image, ImageDraw, ImageFilter, ImageFont

W, H, FPS = 1080, 1920, 30
WORK = Path(sys.argv[1] if len(sys.argv) > 1 else ".").resolve()
OUT = Path(sys.argv[2] if len(sys.argv) > 2 else WORK / "out.mp4")
A = WORK / "assets"
F_BLACK = "/usr/share/fonts/opentype/inter/InterDisplay-Black.otf"
F_BOLD = "/usr/share/fonts/opentype/inter/InterDisplay-Bold.otf"
AMBER = (255, 200, 61)
WHITE = (255, 255, 255)
CAP_Y = 1395          # caption centre (above bottom ~20% UI zone)
HEAD_Y = 420          # headline centre (below top ~12% UI zone)


def font(path: str, size: int) -> ImageFont.FreeTypeFont:
    return _font(path, size)


@lru_cache(maxsize=64)
def _font(path: str, size: int) -> ImageFont.FreeTypeFont:
    return ImageFont.truetype(path, size)


# ---------- text layers ----------

def _shadowed(layer: Image.Image, blur: int = 14, alpha: float = 0.75) -> Image.Image:
    a = layer.getchannel("A").filter(ImageFilter.GaussianBlur(blur))
    a = a.point(lambda v: int(v * alpha))
    sh = Image.new("RGBA", layer.size, (0, 0, 0, 0))
    sh.putalpha(a)
    out = Image.new("RGBA", layer.size, (0, 0, 0, 0))
    out.alpha_composite(sh, (0, 8))
    out.alpha_composite(layer)
    return out


def rich_lines(lines: list[list[tuple[str, tuple]]], f: ImageFont.FreeTypeFont, cy: int,
               stroke: int = 7, gap: int = 14) -> Image.Image:
    """lines = [[(text, color), ...], ...] centred around cy."""
    layer = Image.new("RGBA", (W, H), (0, 0, 0, 0))
    d = ImageDraw.Draw(layer)
    asc, desc = f.getmetrics()
    lh = asc + desc
    total = len(lines) * lh + (len(lines) - 1) * gap
    y = cy - total // 2
    for parts in lines:
        widths = [d.textlength(t, font=f) for t, _ in parts]
        x = (W - sum(widths)) / 2
        for (t, col), wdt in zip(parts, widths):
            d.text((x, y), t, font=f, fill=col, stroke_width=stroke, stroke_fill=(0, 0, 0))
            x += wdt
        y += lh + gap
    return _shadowed(layer)


def headline(text_lines: list[str], accent_words: set[str], size: int = 112, cy: int = HEAD_Y) -> Image.Image:
    f = font(F_BLACK, size)
    lines = []
    for ln in text_lines:
        parts = []
        toks = ln.split(" ")
        for i, tok in enumerate(toks):
            col = AMBER if tok.strip(",.?!") in accent_words else WHITE
            parts.append((tok + (" " if i < len(toks) - 1 else ""), col))
        lines.append(parts)
    return rich_lines(lines, f, cy, stroke=8)


# ---------- captions ----------

def build_chunks(words: list[dict]) -> list[dict]:
    chunks, cur = [], []
    for i, w in enumerate(words):
        if cur:
            txt = " ".join(words[j]["w"] for j in cur + [i])
            if len(cur) >= 3 or len(txt) > 18 or words[cur[-1]]["sent"] != w["sent"]:
                chunks.append({"idx": cur})
                cur = []
        cur.append(i)
        if w["w"][-1:] in ".,!?:":
            chunks.append({"idx": cur})
            cur = []
    if cur:
        chunks.append({"idx": cur})
    for k, c in enumerate(chunks):
        c["t0"] = words[c["idx"][0]]["t0"]
        nxt = chunks[k + 1]["idx"][0] if k + 1 < len(chunks) else None
        c["t1"] = words[nxt]["t0"] if nxt is not None else words[c["idx"][-1]]["t1"] + 0.6
    return chunks


@lru_cache(maxsize=512)
def caption_img(chunk_key: tuple, active: int) -> Image.Image:
    words = CAPTION_WORDS
    d = ImageDraw.Draw(Image.new("RGBA", (10, 10)))
    size = 86
    while True:
        f = font(F_BLACK, size)
        parts = []
        for n, j in enumerate(chunk_key):
            t = words[j]["w"].upper().replace("—", "").strip()
            if not t:
                continue
            col = AMBER if j == active else WHITE
            parts.append((t + (" " if n < len(chunk_key) - 1 else ""), col))
        lines = [parts]
        if sum(d.textlength(t, font=f) for t, _ in parts) > 960 and len(parts) > 1:
            mid = len(parts) // 2
            lines = [parts[:mid], parts[mid:]]
        widest = max(sum(d.textlength(t, font=f) for t, _ in ln) for ln in lines)
        if widest <= 980 or size <= 60:
            break
        size -= 6
    return rich_lines(lines, f, CAP_Y, stroke=8, gap=6)


# ---------- image helpers ----------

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


def ease(x: float) -> float:
    x = min(max(x, 0.0), 1.0)
    return 1 - (1 - x) ** 3


def card_bg(name: str, dim: float = 0.45) -> Image.Image:
    img = kb(load(name), 1.0).filter(ImageFilter.GaussianBlur(28))
    arr = (np.asarray(img).astype(np.float32) * dim).astype(np.uint8)
    return Image.fromarray(arr)


@lru_cache(maxsize=8)
def card_anthropic() -> Image.Image:
    bg = card_bg("s1_bunker.jpg").convert("RGBA")
    f1, f2 = font(F_BLACK, 156), font(F_BOLD, 76)
    bg.alpha_composite(rich_lines([[("ANTHROPIC", WHITE)]], f1, 860, stroke=0))
    bg.alpha_composite(rich_lines([[("создатели нейросети ", WHITE), ("Claude", AMBER)]], f2, 1010, stroke=0))
    return bg.convert("RGB")


@lru_cache(maxsize=8)
def card_source() -> Image.Image:
    bg = card_bg("s5_laptop.jpg", 0.38).convert("RGBA")
    bg.alpha_composite(rich_lines([[("ИСТОЧНИК", (190, 190, 190))]], font(F_BOLD, 52), 760, stroke=0))
    bg.alpha_composite(rich_lines([[("The Information", WHITE)]], font(F_BLACK, 118), 870, stroke=0))
    bg.alpha_composite(rich_lines([[("мотив не раскрыт", AMBER)]], font(F_BOLD, 70), 1010, stroke=0))
    return bg.convert("RGB")


@lru_cache(maxsize=2)
def wifi_off_icon() -> Image.Image:
    s = 300
    ic = Image.new("RGBA", (s, s), (0, 0, 0, 0))
    d = ImageDraw.Draw(ic)
    cx, cy = s // 2, int(s * 0.72)
    for r in (40, 90, 140):
        d.arc((cx - r, cy - r, cx + r, cy + r), 225, 315, fill=WHITE, width=24)
    d.ellipse((cx - 16, cy - 16, cx + 16, cy + 16), fill=WHITE)
    d.line((40, 40, s - 40, s - 40), fill=(0, 0, 0), width=40)
    d.line((40, 40, s - 40, s - 40), fill=(235, 64, 52), width=26)
    return _shadowed(ic, blur=10, alpha=0.8)


@lru_cache(maxsize=2)
def blackout_layers() -> tuple[Image.Image, np.ndarray, np.ndarray]:
    """Dark copy of the city, per-pixel threshold map (districts go dark one by one) and a mask of the lit window."""
    src = load("s6_city.jpg")
    dark = Image.fromarray((np.asarray(src).astype(np.float32) * 0.14).astype(np.uint8))
    sw, sh = src.size
    rng = random.Random(7)
    bs = 170
    thr = np.zeros((sh, sw), np.float32)
    for y in range(0, sh, bs):
        for x in range(0, sw, bs):
            thr[y:y + bs, x:x + bs] = rng.uniform(0.05, 0.9)
    thr_img = Image.fromarray((thr * 255).astype(np.uint8)).filter(ImageFilter.GaussianBlur(45))
    wx, wy = WINDOW_XY
    keep = Image.new("L", (sw, sh), 0)
    r = 0.028 * sw
    ImageDraw.Draw(keep).ellipse((wx * sw - r, wy * sh - r, wx * sw + r, wy * sh + r), fill=255)
    keep = keep.filter(ImageFilter.GaussianBlur(10))
    return dark, np.asarray(thr_img).astype(np.float32) / 255.0, np.asarray(keep).astype(np.float32) / 255.0


WINDOW_XY = (0.507, 0.62)


def blackout_frame(p: float, z: float, cx: float = 0.5, cy: float = 0.58) -> Image.Image:
    src = load("s6_city.jpg")
    dark, thr, keep = blackout_layers()
    m = ((thr < p).astype(np.float32) * (1.0 - keep))[..., None]
    a = np.asarray(src).astype(np.float32)
    out = a * (1 - m) + np.asarray(dark).astype(np.float32) * m
    # the one window that stays on glows brighter as everything else dies
    glow = Image.fromarray((keep * 255).astype(np.uint8)).filter(ImageFilter.GaussianBlur(60))
    g = (np.asarray(glow).astype(np.float32) / 255.0)[..., None] * p
    out = out + g * np.array([60.0, 140.0, 255.0]) * 0.9
    return kb(Image.fromarray(np.clip(out, 0, 255).astype(np.uint8)), z, cx, cy)


# ---------- veo ----------

def load_veo() -> np.ndarray | None:
    p = A / "s1_veo.mp4"
    if not p.is_file():
        return None
    cmd = ["ffmpeg", "-v", "error", "-i", str(p), "-vf",
           f"fps={FPS},scale={W}:{H}:force_original_aspect_ratio=increase,crop={W}:{H}",
           "-f", "rawvideo", "-pix_fmt", "rgb24", "-"]
    raw = subprocess.run(cmd, capture_output=True, check=True).stdout
    return np.frombuffer(raw, np.uint8).reshape(-1, H, W, 3)


# ---------- timeline ----------

TL = json.loads((WORK / "timeline.json").read_text("utf-8"))
CAPTION_WORDS = TL["words"]
ST = TL["sent_t0"]
DUR = TL["duration"]


def word_t(word: str, after: float = 0.0) -> float:
    for w in CAPTION_WORDS:
        if w["w"].strip(".,:—?!").lower() == word.lower() and w["t0"] >= after - 1e-6:
            return w["t0"]
    raise KeyError(word)


t_food = word_t("Еда")
t_water = word_t("Вода", t_food)
t_meds = word_t("Лекарства", t_water)
t_solar = word_t("Солнечные", t_meds)
t_krome = word_t("Кроме")
t_ob = word_t("Об", ST[7])

# sentence indices: 0 hook, 1 anthropic, 2 list, 3 obychny, 4 krome, 5 llm, 6 dazhe, 7 zachem, 8 question
SHOTS = [
    dict(k="veo", t0=0.0, t1=ST[1]),
    dict(k="veo_cont", t0=ST[1], t1=t_food),
    dict(k="list", img="s3_food.jpg", t0=t_food, t1=t_water),
    dict(k="list", img="s3_water.jpg", t0=t_water, t1=t_meds),
    dict(k="list", img="s3_meds.jpg", t0=t_meds, t1=t_solar),
    dict(k="list", img="s3_solar.jpg", t0=t_solar, t1=ST[3]),
    dict(k="crate", t0=ST[3], t1=ST[5]),
    dict(k="laptop", t0=ST[5], t1=ST[6]),
    dict(k="blackout", t0=ST[6], t1=ST[7]),
    dict(k="face", t0=ST[7], t1=ST[8]),
    dict(k="veo_rev", t0=ST[8], t1=DUR),
]
NO_CAPTIONS = {"veo_rev"}

HOOK = headline(["ГОТОВИТСЯ", "К КОНЦУ СВЕТА"], {"КОНЦУ", "СВЕТА"}, size=118)
ANTH = rich_lines([[("ANTHROPIC", WHITE)]], font(F_BLACK, 132), 360, stroke=8)
ANTH.alpha_composite(rich_lines([[("создатели нейросети ", WHITE), ("Claude", AMBER)]], font(F_BOLD, 64), 485, stroke=6))
SOURCE = rich_lines([[("ИСТОЧНИК", (210, 210, 210))]], font(F_BOLD, 52), 1290, stroke=6)
SOURCE.alpha_composite(rich_lines([[("The Information", WHITE)]], font(F_BLACK, 116), 1405, stroke=8))
QUESTION = headline(["А ВЫ БЫ ВЗЯЛИ", "ИИ В БУНКЕР?"], {"ИИ", "БУНКЕР?"}, size=104, cy=480)
CHUNKS = build_chunks(CAPTION_WORDS)


def caption_at(t: float) -> Image.Image | None:
    for c in CHUNKS:
        if c["t0"] <= t < c["t1"]:
            active = c["idx"][0]
            for j in c["idx"]:
                if CAPTION_WORDS[j]["t0"] <= t:
                    active = j
            return caption_img(tuple(c["idx"]), active)
    return None


def frame_at(t: float, veo: np.ndarray | None) -> Image.Image:
    sh = next(s for s in SHOTS if s["t0"] <= t < s["t1"] or s is SHOTS[-1])
    p = (t - sh["t0"]) / max(1e-3, sh["t1"] - sh["t0"])
    lt = t - sh["t0"]
    k = sh["k"]
    if k in ("veo", "veo_cont", "veo_rev"):
        if veo is not None:
            n = len(veo)
            if k in ("veo", "veo_cont"):
                idx = min(n - 1, int(t * FPS))
            else:  # play backwards so the last frame equals the very first frame -> seamless loop
                idx = max(0, int((sh["t1"] - t) * FPS))
                idx = min(n - 1, idx)
            img = Image.fromarray(veo[idx])
            z = 1.18 + (0.10 * ease(lt / 0.3) if k == "veo_cont" else 0.0)  # punch-in at the cut
            img = kb(img, z, 0.5, 0.47)
        else:
            z = 1.18 + 0.10 * (lt / 6.0) if k == "veo" else 1.18 + 0.10 * ((sh["t1"] - t) / 6.0)
            img = kb(load("s1_bunker.jpg"), z, 0.5, 0.47)
        img = img.convert("RGBA")
        img.alpha_composite({"veo": HOOK, "veo_cont": ANTH, "veo_rev": QUESTION}[k])
        base = img
    elif k == "card_anthropic":
        base = kb(card_anthropic(), 1.0 + 0.04 * p).convert("RGBA")
    elif k == "card_source":
        base = kb(card_source(), 1.0 + 0.04 * p).convert("RGBA")
    elif k == "list":
        z = 1.16 - 0.12 * ease(lt / 0.35)  # fast punch-out on every hit
        base = kb(load(sh["img"]), z).convert("RGBA")
    elif k == "crate":
        z = 1.0 + 0.06 * p
        if t >= t_krome:
            z += 0.14 * ease((t - t_krome) / 0.25)  # punch-in on "кроме"
        base = kb(load("s4_crate.jpg"), z, 0.55, 0.6).convert("RGBA")
    elif k == "laptop":
        base = kb(load("s5_laptop.jpg"), 1.05 + 0.08 * p, 0.5, 0.42).convert("RGBA")
        if lt > 0.35:
            ic = wifi_off_icon()
            sc = 0.6 + 0.4 * ease((lt - 0.35) / 0.2)
            icr = ic.resize((int(ic.width * sc), int(ic.height * sc)), Image.BILINEAR)
            base.alpha_composite(icr, (W // 2 - icr.width // 2, 470 - icr.height // 2))
    elif k == "face":
        base = kb(load("s1_bunker.jpg"), 2.05 + 0.35 * p, 0.5, 0.40)
        if t >= t_ob:
            d = 1.0 - 0.38 * ease((t - t_ob) / 0.25)
            base = Image.fromarray((np.asarray(base).astype(np.float32) * d).astype(np.uint8))
        base = base.convert("RGBA")
        if t >= t_ob:
            base.alpha_composite(SOURCE)
    elif k == "blackout":
        e = ease((p - 0.45) / 0.55) if p > 0.45 else 0.0
        cx = 0.5 + (WINDOW_XY[0] - 0.5) * e
        cy = 0.58 + (WINDOW_XY[1] - 0.58) * e
        base = blackout_frame(min(1.0, p * 1.7), 1.06 + 0.04 * p + 1.6 * e, cx, cy).convert("RGBA")
    else:
        raise ValueError(k)
    if k not in NO_CAPTIONS and not (k == "face" and t >= t_ob):
        cap = caption_at(t)
        if cap is not None:
            base.alpha_composite(cap)
    return base.convert("RGB")


def main() -> None:
    veo = load_veo()
    n = int(math.ceil(DUR * FPS))
    audio = WORK / "mix.wav" if (WORK / "mix.wav").is_file() else (WORK / "voice.wav")
    cmd = ["ffmpeg", "-v", "error", "-y", "-f", "rawvideo", "-pix_fmt", "rgb24", "-s", f"{W}x{H}",
           "-r", str(FPS), "-i", "-"]
    if audio.is_file():
        cmd += ["-i", str(audio), "-c:a", "aac", "-b:a", "192k", "-shortest"]
    cmd += ["-c:v", "libx264", "-preset", "medium", "-crf", "18", "-pix_fmt", "yuv420p",
            "-movflags", "+faststart", str(OUT)]
    proc = subprocess.Popen(cmd, stdin=subprocess.PIPE)
    for i in range(n):
        proc.stdin.write(frame_at(i / FPS, veo).tobytes())
    proc.stdin.close()
    proc.wait()
    print("rendered", OUT, f"{DUR:.2f}s", "veo" if veo is not None else "no-veo")


if __name__ == "__main__":
    main()
