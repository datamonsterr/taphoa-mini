"""Procedural counter textures and physically scaled checkout clutter."""
from __future__ import annotations

import math
import random
from pathlib import Path
from tempfile import NamedTemporaryFile

import numpy as np
from PIL import Image, ImageDraw, ImageFilter, ImageFont

SURFACES = ("wood", "tile", "cloth", "tray")
DISTRACTORS = ("banknote", "receipt", "bag", "hand")


def counter_texture(material: str, variant: int) -> Image.Image:
    rng = np.random.default_rng(5917 + 43 * variant)
    width, height = 960, 720
    y, x = np.mgrid[:height, :width].astype(np.float32)
    u, v = x + (variant - 1) * .22 * y, y - (.10 + .09 * variant) * x
    grain = rng.normal(0, 1.7, (height, width))
    light = 18 * np.exp(-((x - 560) / 470) ** 2 - ((y - 180) / 410) ** 2) - 11
    if material == "wood":
        base = ((153, 111, 76), (108, 77, 59), (182, 138, 99))[variant]
        growth = v + 17 * np.sin(u / 215) + 6 * np.sin(u / 73)
        growth += 16 * np.exp(-((u - 253 - variant * 72) / 120) ** 2 - ((v - 332) / 56) ** 2)
        grain += 7 * np.sin(growth / 3.0) + 9 * np.sin(growth / 12) + 2 * np.sin(growth * 1.8)
        grain += rng.normal(0, 5, height)[(growth.astype(int) % height)]
        seam = (v + 45) % 205
        grain += 4 * np.sin(v / 100) - 54 * (seam < 2) + 13 * ((seam >= 2) & (seam < 4))
    elif material == "tile":
        base = ((190, 185, 169), (174, 185, 180), (187, 171, 153))[variant]
        u = u + 72
        v = v + 96
        dist = np.minimum(np.abs((u % 250) - 125), np.abs((v % 218) - 109))
        grain += 8 * np.sin((u + v) / 58 + np.sin(v / 26)) + 4 * np.sin(u / 16) * np.cos(v / 20)
        grain += rng.normal(0, 5, (8, 8))[((v - 109).astype(int) // 218) % 8, ((u - 125).astype(int) // 250) % 8]
        grain += -52 * (dist < 3) + 15 * ((dist >= 3) & (dist < 5))
    elif material == "cloth":
        base = ((102, 117, 107), (119, 93, 94), (91, 105, 125))[variant]
        grain += 6 * np.sin(u * 2.1) * np.cos(v * 2.1) + 3 * (np.sin(u * 1.8) + np.cos(v * 1.8))
        grain += 6 * np.sin(v / 48 + u / 175) + 7 * np.cos(v / 24 + np.sin(u / 85))
        grain += 6 * ((u % 67) < 10) + 6 * ((v % 67) < 10)
    else:  # Brushed tray with a raised rim, partly outside the camera crop.
        base = ((142, 148, 151), (128, 146, 145), (151, 146, 141))[variant]
        edge = np.hypot(np.maximum(abs(u - width / 2) - width * .42, 0),
                        np.maximum(abs(v - height / 2) - height * .39, 0))
        grain += 38 * np.exp(-((edge - 17) / 7) ** 2) - 48 * np.exp(-((edge - 30) / 7) ** 2)
        grain -= 33 * (edge > 39)
        grain += rng.normal(0, 4, height)[v.astype(int) % height] + 11 * np.sin((x + y) / 150)
    return Image.fromarray(np.clip(np.array(base) + (grain + light)[..., None], 0, 255).astype(np.uint8))


def cached_surfaces(cache: Path) -> list[Path]:
    cache.mkdir(parents=True, exist_ok=True)
    paths = []
    for material in SURFACES:
        for variant in range(3):
            path = cache / f"{material}_{variant}.png"
            if not path.is_file():
                with NamedTemporaryFile(dir=cache, suffix=".png") as temporary:
                    counter_texture(material, variant).save(temporary, format="PNG")
                    temporary.flush()
                    # Readers see a complete image even when another generator shares the cache.
                    temporary_path = Path(temporary.name)
                    try:
                        path.hardlink_to(temporary_path)
                    except FileExistsError:
                        pass
            paths.append(path)
    return paths


def distractor(kind: str, pixels_per_cm: float, rng: random.Random) -> Image.Image:
    """Render a generic prop at a nominal scale of 20 px/cm, then project it into the scene."""
    scale = 20
    sizes_cm = {"banknote": (15, 7), "receipt": (7.5, 16), "bag": (22, 27), "hand": (11, 19)}
    w, h = (round(value * scale) for value in sizes_cm[kind])
    image = Image.new("RGBA", (w, h))
    draw = ImageDraw.Draw(image)
    if kind == "banknote":
        paper, ink = rng.choice([((133, 178, 161), (32, 87, 66)), ((171, 196, 214), (45, 80, 117)),
                                 ((213, 176, 182), (114, 59, 75))])
        draw.rounded_rectangle((2, 2, w - 3, h - 3), radius=5, fill=paper, outline=ink, width=2)
        draw.rectangle((9, 9, w - 10, h - 10), outline=ink)
        for k in range(16):
            points = [(78 + (45 + 8 * math.sin(7 * t + k / 3)) * math.cos(t),
                       70 + (41 + 7 * math.sin(7 * t + k / 3)) * math.sin(t))
                      for t in np.linspace(0, 2 * math.pi, 145)]
            draw.line(points, fill=ink, width=1)
        draw.rounded_rectangle((236, 62, 270, 104), radius=13, fill=(*paper, 150), outline=ink, width=2)
        draw.text((130, 20), "NGAN HANG  /  SPECIMEN", fill=ink, font=ImageFont.load_default(10))
        draw.text((143, 42), "20 000", fill=ink, font=ImageFont.load_default(32))
        draw.text((126, 109), f"VN {rng.randrange(10000000, 99999999)}", fill=ink, font=ImageFont.load_default(11))
        draw.line((8, 79, w - 9, 68), fill=(*ink, 100), width=2)
    elif kind == "receipt":
        draw.polygon([(8, 6), (w - 9, 4), (w - 3, h - 11), (w - 42, h - 4),
                      (w - 55, h - 10), (10, h - 3), (3, h - 62)], fill=(238, 232, 218))
        ink = (63, 63, 65)
        draw.text((25, 18), "TAP HOA", font=ImageFont.load_default(21), fill=ink)
        draw.text((21, 52), "HOA DON BAN LE", font=ImageFont.load_default(13), fill=ink)
        draw.line((16, 78, w - 17, 78), fill=ink)
        for i, name in enumerate(("Nuoc ngot", "Banh snack", "Sua tuoi", "Mi goi", "TONG CONG")):
            y = 88 + i * 21
            draw.text((14, y), name, font=ImageFont.load_default(12), fill=ink)
            draw.text((100, y), f"{rng.randrange(5, 49)}.000", font=ImageFont.load_default(11), fill=ink)
        for x in range(21, w - 20, 4):
            draw.rectangle((x, 211, x + rng.randrange(1, 3), 247), fill=ink)
        draw.text((16, 260), "CAM ON QUY KHACH", font=ImageFont.load_default(12), fill=ink)
        draw.polygon([(10, h - 3), (10, h - 40), (43, h - 10)], fill=(211, 203, 188))
        draw.line((8, 182, w - 5, 177), fill=(208, 202, 187), width=3)
    elif kind == "bag":
        color = rng.choice([(225, 229, 221), (116, 166, 147), (205, 155, 143)])
        outline = [(13, 485), (35, 270), (27, 210), (42, 23), (88, 13), (110, 169),
                   (165, 220), (246, 208), (303, 164), (338, 16), (378, 29), (392, 211),
                   (419, 313), (431, 477), (363, 523), (132, 532)]
        draw.polygon(outline, fill=(*color, 180))
        draw.line(outline + outline[:1], fill=(*color, 220), width=4, joint="curve")
        for _ in range(32):
            x, y = rng.randrange(60, 373), rng.randrange(235, 454)
            points = [(x, y), (x + rng.randrange(-42, 41), y + 20), (x + rng.randrange(-52, 56), y + 45)]
            draw.line(points, fill=(247, 246, 235, rng.randrange(115, 192)), width=rng.randrange(1, 5))
            draw.line([(a + 4, b) for a, b in points], fill=(*color, 115), width=3)
        draw.line([(50, 481), (174, 503), (278, 488), (416, 477)], fill=(*color, 237), width=8)
    else:
        skin = rng.choice([(186, 126, 94), (205, 151, 116), (157, 104, 76)])
        shade = tuple(value - 22 for value in skin)
        draw.polygon([(56, 378), (53, 269), (28, 228), (36, 170), (170, 157), (198, 220),
                      (182, 281), (162, 325), (168, 378)], fill=skin)
        for x, top, width, bottom in [(66, 31, 36, 211), (103, 7, 36, 201), (139, 19, 34, 210), (173, 57, 30, 243)]:
            draw.rounded_rectangle((x, top, x + width, bottom), radius=width // 2, fill=skin, outline=shade, width=1)
            for offset in range(3, width // 2, 3):
                highlight = tuple(min(255, value + offset) for value in skin)
                draw.rounded_rectangle((x + offset, top + offset, x + width - offset, bottom - offset),
                                       radius=(width - 2 * offset) // 2, fill=highlight)
            draw.rounded_rectangle((x + 7, top + 7, x + width - 7, top + 32), radius=7,
                                   fill=tuple(min(value + 23, 255) for value in skin), outline=shade)
            for joint in (top + 61, top + 102):
                draw.arc((x + 4, joint, x + width - 4, joint + 14), 187, 345, fill=shade, width=2)
        draw.rounded_rectangle((55, 159, 180, 284), radius=48, fill=skin)
        thumb = Image.new("RGBA", (85, 151))
        ImageDraw.Draw(thumb).rounded_rectangle((20, 4, 64, 148), radius=20, fill=skin, outline=shade, width=2)
        image.alpha_composite(thumb.rotate(31, Image.Resampling.BICUBIC), (3, 130))
        draw.arc((59, 210, 145, 300), 187, 292, fill=shade, width=2)
        draw.arc((80, 227, 161, 275), 197, 332, fill=shade, width=2)

    rgba = np.array(image)
    y, x = np.mgrid[:h, :w].astype(np.float32)
    relief = 7 * np.sin(x / 31 + y / 56) + 5 * np.cos(y / 20 + np.sin(x / 23))
    relief += np.random.default_rng(rng.getrandbits(64)).normal(0, 1.6, relief.shape)
    rgba[..., :3] = np.clip(rgba[..., :3] + relief[..., None], 0, 255)
    image = Image.fromarray(rgba)
    image.putalpha(image.getchannel("A").filter(ImageFilter.GaussianBlur(.75)))
    ratio = pixels_per_cm / scale
    return image.resize((max(2, round(w * ratio)), max(2, round(h * ratio))), Image.Resampling.LANCZOS)
