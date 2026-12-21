"""Render the app mark and the layered landscape shared by the Mac and web previews."""

import math
import sys
from pathlib import Path

from PIL import Image, ImageColor, ImageDraw


def gradient(size, colors):
    image = Image.new("RGB", size)
    draw = ImageDraw.Draw(image)
    stops = [ImageColor.getrgb(c) for c in colors]
    for y in range(size[1]):
        p = y / size[1] * (len(stops) - 1)
        k = int(p)
        color = tuple(round(a + (b - a) * (p - k)) for a, b in zip(stops[k], stops[k + 1]))
        draw.line((0, y, size[0], y), fill=color)
    return image


def mark():
    image = gradient((1024, 1024), ["#12afa1", "#007b78", "#064c56"])
    mask = Image.new("L", image.size)
    ImageDraw.Draw(mask).rounded_rectangle((0, 0, 1023, 1023), 241, fill="white")
    image.putalpha(mask)
    draw = ImageDraw.Draw(image)
    for x, y, fill in [(190, 190, "white"), (190, 550, "#b2f0dd"), (550, 550, "white")]:
        draw.rounded_rectangle((x, y, x + 284, y + 284), 76, fill)
    sparkle = []
    for i in range(128):
        theta = i * math.pi / 64
        sparkle.append((697 + 204 * math.cos(theta) ** 3, 324 + 204 * math.sin(theta) ** 3))
    draw.polygon(sparkle, "#ffe779")
    return image


def wallpaper():
    width, height = 762, 1572
    image = gradient((width, height), ["#116796", "#4ab8c6", "#ffcc80", "#e57e57"])
    draw = ImageDraw.Draw(image)
    draw.ellipse((412, 792, 647, 1027), fill="#fff3bb")
    for level, slope, phase, color in [
        (984, 155, 1, "#529da5"), (1080, -292, 0.5, "#28868e"), (1144, 253, 3, "#127981"),
        (1185, -366, 1.6, "#07636e"), (1373, 440, 0.1, "#054353"), (1440, -390, 0.7, "#092d42"),
    ]:
        ridge = [(x, level + (x / width - 0.5) * slope + 40 * math.sin(x / 155 + phase)) for x in range(width)]
        draw.polygon([(0, height), *ridge, (width, height)], color)
    return image


if __name__ == "__main__":
    folder = Path(sys.argv[1])
    logo = mark()
    logo.resize((160, 160), Image.Resampling.LANCZOS).save(folder / "Brand.png")
    icon = Image.new("RGBA", (1024, 1024))
    icon.alpha_composite(logo.resize((824, 824), Image.Resampling.LANCZOS), (100, 100))
    icon.save(folder / "AppIcon.icns")
    wallpaper().save(folder / "Wallpaper.png")
