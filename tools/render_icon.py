"""Render the «Нахуй цензуру Спотик» app mark as PNG and multi-size ICO.

Usage: python tools/render_icon.py
Outputs: assets/app_icon.png (512 px) and assets/app_icon.ico (Windows icon).
"""
from __future__ import annotations

import math
import os
from pathlib import Path

from PIL import Image, ImageDraw, ImageFont

ROOT = Path(__file__).resolve().parent.parent
ASSETS = ROOT / "assets"

SURFACE = "#24201c"
BORDER = "#342d27"
FRAME = "#5a4d3f"
TEXT = "#f1eadf"
ACCENT = "#e6a23c"
TAPE = [(20, 48), (82, 38), (97, 44), (87, 51), (99, 58), (86, 65), (94, 72), (20, 80)]


def serif_font(size: int):
    """Georgia Bold, with common fallbacks on systems without it."""
    font_dirs = [
        Path(os.environ.get("WINDIR", r"C:\Windows")) / "Fonts",
        Path("/usr/share/fonts/truetype/dejavu"),
        Path("/usr/share/fonts/truetype/liberation"),
    ]
    names = (
        "georgiab.ttf", "georgia.ttf", "DejaVuSerif-Bold.ttf",
        "LiberationSerif-Bold.ttf", "segoeuib.ttf", "arialbd.ttf",
    )
    for directory in font_dirs:
        for name in names:
            candidate = directory / name
            if candidate.exists():
                try:
                    return ImageFont.truetype(str(candidate), size)
                except Exception:
                    continue
    try:
        return ImageFont.load_default(size=size)
    except Exception:
        return None


def render_mark(size: int) -> Image.Image:
    """Bookplate mark: dark tile, thin frame, serif «Н», torn amber tape."""
    scale = 4 if size <= 256 else 2
    canvas = size * scale
    image = Image.new("RGBA", (canvas, canvas), (0, 0, 0, 0))
    draw = ImageDraw.Draw(image)
    draw.rounded_rectangle(
        (0, 0, canvas - 1, canvas - 1), radius=int(canvas * 0.24),
        fill=SURFACE, outline=BORDER, width=max(1, int(round(canvas * 0.028))),
    )
    margin = canvas * 0.16
    draw.rounded_rectangle(
        (margin, margin, canvas - margin, canvas - margin), radius=int(canvas * 0.05),
        outline=FRAME, width=max(1, int(round(canvas * 0.022))),
    )
    font = serif_font(int(round(canvas * 0.56)))
    if font is not None:
        draw.text((canvas * 0.5, canvas * 0.455), "Н", font=font, fill=TEXT, anchor="mm")

    tape_width = canvas * 0.80
    tape_height = tape_width * 42 / 79.0
    scale_x, scale_y = tape_width / 79.0, tape_height / 42.0
    center_x, center_y = canvas * 0.5, canvas * 0.60
    angle = math.radians(-6)
    cos_a, sin_a = math.cos(angle), math.sin(angle)
    points = []
    for px, py in TAPE:
        x = (px - 20) * scale_x - tape_width / 2
        y = (py - 38) * scale_y - tape_height / 2
        points.append((center_x + x * cos_a - y * sin_a, center_y + x * sin_a + y * cos_a))
    draw.polygon(points, fill=ACCENT)
    return image.resize((size, size), Image.Resampling.LANCZOS)


def main() -> None:
    ASSETS.mkdir(parents=True, exist_ok=True)
    mark = render_mark(512)
    mark.save(ASSETS / "app_icon.png")
    render_mark(256).save(
        ASSETS / "app_icon.ico",
        format="ICO",
        sizes=[(256, 256), (128, 128), (64, 64), (48, 48), (32, 32), (24, 24), (16, 16)],
    )
    print("saved", ASSETS / "app_icon.png")
    print("saved", ASSETS / "app_icon.ico")


if __name__ == "__main__":
    main()
