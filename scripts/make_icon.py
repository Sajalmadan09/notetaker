"""Generate Kiroku's app icon: a red hanko seal with 記 stamped on a manga paper tile.

uv run python scripts/make_icon.py   ->  notetaker/assets/Kiroku.icns (+ extension icons)
"""
from __future__ import annotations

import random
import shutil
import subprocess
import tempfile
from pathlib import Path

from PIL import Image, ImageDraw, ImageFilter, ImageFont

ROOT = Path(__file__).resolve().parent.parent
INK = (26, 23, 20, 255)
PAPER = (243, 237, 226, 255)
TONE = (214, 204, 186, 255)
RED = (210, 58, 42, 255)
SEAL_TEXT = (255, 248, 236, 255)
MINCHO = "/System/Library/Fonts/ヒラギノ明朝 ProN.ttc"
S = 1024


def tile() -> Image.Image:
    img = Image.new("RGBA", (S, S), (0, 0, 0, 0))
    d = ImageDraw.Draw(img)
    box, radius = (100, 92, 908, 900), 182          # Apple icon grid: ~824 pt content, rounded
    shadow = (box[0] + 22, box[1] + 22, box[2] + 22, box[3] + 22)
    d.rounded_rectangle(shadow, radius, fill=INK)    # hard manga drop shadow
    d.rounded_rectangle(box, radius, fill=PAPER)
    # Screentone dots, clipped to the tile.
    tone = Image.new("RGBA", (S, S), (0, 0, 0, 0))
    td = ImageDraw.Draw(tone)
    for y in range(box[1], box[3], 22):
        for x in range(box[0] + (11 if (y // 22) % 2 else 0), box[2], 22):
            td.ellipse((x - 3, y - 3, x + 3, y + 3), fill=TONE)
    mask = Image.new("L", (S, S), 0)
    ImageDraw.Draw(mask).rounded_rectangle(box, radius, fill=255)
    img.paste(tone, (0, 0), Image.composite(tone.split()[3], Image.new("L", (S, S), 0), mask))
    d.rounded_rectangle(box, radius, outline=INK, width=20)
    return img


def seal() -> Image.Image:
    size = 560
    s = Image.new("RGBA", (size, size), (0, 0, 0, 0))
    d = ImageDraw.Draw(s)
    pad = 30
    d.rounded_rectangle((pad, pad, size - pad, size - pad), 46, fill=RED)
    d.rounded_rectangle((pad + 26, pad + 26, size - pad - 26, size - pad - 26), 28, outline=SEAL_TEXT, width=12)
    font = ImageFont.truetype(MINCHO, 330, index=1)  # W6
    bbox = d.textbbox((0, 0), "記", font=font)
    w, h = bbox[2] - bbox[0], bbox[3] - bbox[1]
    d.text(((size - w) / 2 - bbox[0], (size - h) / 2 - bbox[1] - 6), "記", font=font, fill=SEAL_TEXT)
    # Stamped-ink texture: a few paper-coloured specks inside the red.
    rnd = random.Random(7)
    for _ in range(170):
        x, y = rnd.randint(pad + 6, size - pad - 6), rnd.randint(pad + 6, size - pad - 6)
        r = rnd.choice((1.5, 2, 2.5, 3.5))
        if s.getpixel((int(x), int(y)))[:3] == RED[:3]:
            d.ellipse((x - r, y - r, x + r, y + r), fill=(240, 120, 100, 255))
    return s.rotate(-6, resample=Image.BICUBIC, expand=True).filter(ImageFilter.SMOOTH)


def master() -> Image.Image:
    img = tile()
    st = seal()
    img.alpha_composite(st, ((S - st.width) // 2 + 4, (S - st.height) // 2 - 4))
    return img


def main() -> None:
    out = ROOT / "notetaker" / "assets"
    img = master()
    img.save(out / "Kiroku-1024.png")
    with tempfile.TemporaryDirectory() as tmp:
        iconset = Path(tmp) / "Kiroku.iconset"
        iconset.mkdir()
        for px in (16, 32, 128, 256, 512):
            img.resize((px, px), Image.LANCZOS).save(iconset / f"icon_{px}x{px}.png")
            img.resize((px * 2, px * 2), Image.LANCZOS).save(iconset / f"icon_{px}x{px}@2x.png")
        subprocess.run(["iconutil", "-c", "icns", str(iconset), "-o", str(out / "Kiroku.icns")], check=True)
    # Chrome extension icons: the seal alone reads better at 16 px than the whole tile.
    st = seal()
    sq = Image.new("RGBA", (max(st.size),) * 2, (0, 0, 0, 0))
    sq.alpha_composite(st, ((sq.width - st.width) // 2, (sq.height - st.height) // 2))
    for px in (16, 48, 128):
        sq.resize((px, px), Image.LANCZOS).save(ROOT / "extension" / f"icon{px}.png")
    print("wrote", out / "Kiroku.icns", "and extension icons")


if __name__ == "__main__":
    shutil.which("iconutil") or exit("needs macOS iconutil")
    main()
