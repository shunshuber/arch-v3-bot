# language: Python 3.11, file: make_icon_pack.py
# Monochrome glyph set for Arch V3: one drawing per emoji the bot prints in
# buttons and text. Glyph outlines come from the system emoji font
# (Segoe UI Emoji ships monochrome base outlines), recolored to a single ink,
# tight-cropped and centered. One ink per run -- no color duplicates.
from __future__ import annotations

import argparse
import json
import unicodedata
from pathlib import Path

from PIL import Image, ImageDraw, ImageFont

OUT = Path(__file__).parent
PNG_DIR = OUT / "png"

SIZE = 512
CANVAS = 1024
FONT_SIZE = 720
FIT = 0.72          # glyph occupies 72% of the square, same optical weight

COLORS = {
    "white": (237, 237, 237, 255),
    "gray": (154, 154, 154, 255),
    "black": (16, 16, 16, 255),
}

FONT_CANDIDATES = [
    r"C:\Windows\Fonts\seguiemj.ttf",
    "/usr/share/fonts/truetype/noto/NotoEmoji-Regular.ttf",
    "/System/Library/Fonts/Apple Color Emoji.ttc",
]

# every emoji the bot prints in buttons / cards / status lines
EMOJI = [
    # brand + status
    "👻", "🟢", "🔴", "⚪", "✅", "❌", "⚠️", "⛔", "🚫", "❗", "➕",
    # ranks
    "🏅", "⭐️", "👑", "⚡", "♾",
    # methods
    "🗳", "💻", "📝", "✉️", "💰", "🤖", "📣", "💬", "📄", "🔄", "🔁",
    "👁️", "👀", "⚙️", "🎟", "💳", "🚀",
    # shop / terms
    "📅", "🗓️", "📆", "✏️", "⏳",
    # targets / data
    "🎯", "👤", "📱", "📦", "💎", "🗑", "🔒", "🔖", "🌐", "🌍", "🔗",
    "⏭", "➡️", "↗️", "⬅️", "📊", "🕒", "🧾", "🔎", "🛡", "🔕", "🎁",
    # method and reason glyphs still drawn by the plain emoji font
    "🎲", "👶", "💊", "💋", "💢", "📢",
]


def load_font() -> tuple[ImageFont.FreeTypeFont, str]:
    for path in FONT_CANDIDATES:
        if Path(path).exists():
            try:
                return ImageFont.truetype(path, FONT_SIZE), path
            except OSError:
                continue
    raise SystemExit("no emoji font found")


def glyph_name(ch: str) -> str:
    parts = []
    for c in ch:
        if c == "\ufe0f":
            continue
        try:
            parts.append(unicodedata.name(c))
        except ValueError:
            parts.append(f"U+{ord(c):04X}")
    return " ".join(parts)


def slug(ch: str) -> str:
    return "-".join(f"{ord(c):x}" for c in ch if c != "\ufe0f")


def render(ch: str, font_path: str, ink) -> Image.Image | None:
    """Draw one glyph, crop to its ink, scale to FIT, center on SIZE.

    Wide glyphs can overrun the canvas at the nominal size, which used to cut
    their edges off; shrink the font until the ink sits inside with margin.
    """
    size = FONT_SIZE
    while size > 80:
        font = ImageFont.truetype(font_path, size)
        im = Image.new("RGBA", (CANVAS, CANVAS), (0, 0, 0, 0))
        d = ImageDraw.Draw(im)
        d.text((CANVAS / 2, CANVAS / 2), ch, font=font, fill=ink, anchor="mm")
        box = im.getbbox()
        if (box and box[0] > 2 and box[1] > 2
                and box[2] < CANVAS - 2 and box[3] < CANVAS - 2):
            break
        size = int(size * 0.9)
    else:
        return None
    glyph = im.crop(box)
    side = max(glyph.size)
    target = int(SIZE * FIT)
    scale = target / side
    glyph = glyph.resize(
        (max(1, round(glyph.width * scale)), max(1, round(glyph.height * scale))),
        Image.LANCZOS)
    out = Image.new("RGBA", (SIZE, SIZE), (0, 0, 0, 0))
    out.alpha_composite(glyph, ((SIZE - glyph.width) // 2,
                               (SIZE - glyph.height) // 2))
    return out


def contact_sheet(files: list[tuple[str, str, Path]], ink) -> Path:
    cols = 10
    cell = 96
    rows = (len(files) + cols - 1) // cols
    light_ink = (ink[0] + ink[1] + ink[2]) / 3 > 128
    bg = (24, 24, 24, 255) if light_ink else (255, 255, 255, 255)
    fg = (205, 205, 205, 255) if light_ink else (90, 90, 90, 255)
    sheet = Image.new("RGBA", (cols * cell, rows * (cell + 22)), bg)
    d = ImageDraw.Draw(sheet)
    try:
        label = ImageFont.truetype("arial.ttf", 11)
    except OSError:
        label = ImageFont.load_default()
    for i, (ch, _name, path) in enumerate(files):
        x = (i % cols) * cell
        y = (i // cols) * (cell + 22)
        icon = Image.open(path).resize((72, 72), Image.LANCZOS)
        sheet.alpha_composite(icon, (x + 12, y + 6))
        d.text((x + 5, y + cell + 2), f"{ch} {slug(ch)[:8]}",
               fill=fg, font=label)
    out = OUT / "preview.png"
    sheet.convert("RGB").save(out, "PNG")
    return out


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--color", default="white", choices=sorted(COLORS),
                    help="ink color; exactly one variant is written")
    args = ap.parse_args()
    ink = COLORS[args.color]
    font, font_path = load_font()
    PNG_DIR.mkdir(exist_ok=True)

    glyphs, missing = {}, []
    made = []
    for ch in EMOJI:
        im = render(ch, font_path, ink)
        if im is None:
            missing.append(ch)
            continue
        fname = f"{slug(ch)}.png"
        im.save(PNG_DIR / fname, "PNG")
        glyphs[ch] = {"file": f"png/{fname}", "name": glyph_name(ch)}
        made.append((ch, glyph_name(ch), PNG_DIR / fname))

    manifest = {
        "size": SIZE,
        "color": args.color,
        "color_value": "#%02x%02x%02x" % ink[:3],
        "font": Path(font_path).name,
        "glyphs": glyphs,
        "missing": missing,
    }
    (OUT / "manifest.json").write_text(
        json.dumps(manifest, ensure_ascii=False, indent=2) + "\n",
        encoding="utf-8")
    sheet = contact_sheet(made, ink)
    print(f"glyphs: {len(glyphs)} written, {len(missing)} missing "
          f"(ink={args.color}, font={Path(font_path).name})")
    if missing:
        print("missing:", " ".join(missing))
    print("preview:", sheet)


if __name__ == "__main__":
    main()
