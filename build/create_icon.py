from __future__ import annotations

from pathlib import Path

from PIL import Image, ImageDraw


ROOT = Path(__file__).resolve().parent.parent
ASSETS = ROOT / "build" / "assets"


def create_icon() -> None:
    ASSETS.mkdir(parents=True, exist_ok=True)
    size = 1024
    image = Image.new("RGBA", (size, size), "#081426")
    draw = ImageDraw.Draw(image)
    for y in range(size):
        ratio = y / (size - 1)
        color = (
            round(8 + 8 * ratio),
            round(20 + 26 * ratio),
            round(38 + 48 * ratio),
            255,
        )
        draw.line((0, y, size, y), fill=color)
    draw.rounded_rectangle((64, 64, 960, 960), radius=228, outline="#1d4ed8", width=22)
    # Two interlocking broadcast paths form an abstract S/N monogram.
    draw.arc((205, 218, 705, 718), start=208, end=520, fill="#38bdf8", width=92)
    draw.arc((319, 306, 819, 806), start=28, end=340, fill="#2563eb", width=92)
    draw.polygon(((684, 168), (860, 256), (684, 344)), fill="#f8fafc")
    draw.ellipse((454, 454, 570, 570), fill="#f8fafc")
    image.save(ASSETS / "streamnexa.png", optimize=True)
    image.save(
        ASSETS / "streamnexa.ico",
        format="ICO",
        sizes=[(16, 16), (24, 24), (32, 32), (48, 48), (64, 64), (128, 128), (256, 256)],
    )
    print(f"Created {ASSETS / 'streamnexa.ico'}")


if __name__ == "__main__":
    create_icon()
