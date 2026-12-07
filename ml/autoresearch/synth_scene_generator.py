#!/usr/bin/env python3
"""Seeded cut-paste generator with visibility-derived YOLO labels."""
from __future__ import annotations

import argparse
import io
import json
import os
import random
import sys
from pathlib import Path
from typing import Any

import numpy as np
import yaml
from PIL import Image, ImageDraw, ImageFilter, ImageOps

EXTS = {".jpg", ".jpeg", ".png", ".webp", ".bmp"}
REPO = Path(__file__).resolve().parents[2]
if str(REPO) not in sys.path:
    sys.path.insert(0, str(REPO))

from ml.autoresearch.synth_constants import LETTERBOX_FILL_RGB


def unseen_skus(manifest: Path) -> set[str]:
    return set(json.loads(manifest.read_text(encoding="utf-8"))["unseen_skus"])


def visible_fraction(mask: np.ndarray, later_masks: list[np.ndarray]) -> float:
    visible = mask.copy()
    for later in later_masks:
        visible &= ~later
    total = int(mask.sum())
    return int(visible.sum()) / total if total else 0.0


def passes_occlusion(mask: np.ndarray, later_masks: list[np.ndarray], maximum: float = 0.40) -> bool:
    return visible_fraction(mask, later_masks) >= 1.0 - maximum


def yolo_label(box: tuple[int, int, int, int], width: int, height: int, class_id: int = 0) -> str:
    x0, y0, x1, y1 = box
    if not (0 <= x0 < x1 <= width and 0 <= y0 < y1 <= height):
        raise ValueError(f"Box outside image bounds: {box} for {width}x{height}")
    return f"{class_id} {(x0+x1)/(2*width):.8f} {(y0+y1)/(2*height):.8f} {(x1-x0)/width:.8f} {(y1-y0)/height:.8f}"


def load_cutout(source: Path, *, matting: dict[str, Any], session: Any = None) -> tuple[Image.Image, Any]:
    image = Image.open(source).convert("RGBA")
    if image.getchannel("A").getextrema() != (255, 255):
        return trim_alpha(image), session
    try:
        os.environ["REMBG_HOME"] = str(Path(matting.get("cache_dir", "ml/.cache/rembg")).expanduser().resolve())
        from rembg import new_session, remove
    except ImportError as exc:
        raise RuntimeError("Opaque reference needs rembg; install `rembg[cpu]` in the worktree venv") from exc
    if session is None:
        session = new_session(matting.get("model", "u2netp"), providers=["CPUExecutionProvider"])
    image = remove(
        image.convert("RGB"), session=session, alpha_matting=bool(matting.get("alpha_matting", False)),
        alpha_matting_foreground_threshold=int(matting.get("foreground_threshold", 240)),
        alpha_matting_background_threshold=int(matting.get("background_threshold", 10)),
        alpha_matting_erode_size=int(matting.get("erode_size", 10)),
        post_process_mask=False, decontaminate=True,
    ).convert("RGBA")
    return trim_alpha(image), session


def trim_alpha(image: Image.Image) -> Image.Image:
    alpha = image.getchannel("A")
    bbox = alpha.point(lambda value: 255 if value > 8 else 0).getbbox()
    if not bbox:
        raise ValueError("Matting produced an empty foreground mask")
    image = image.crop(bbox)
    # Gentle edge feathering keeps labels based on the actual visible alpha.
    image.putalpha(image.getchannel("A").filter(ImageFilter.GaussianBlur(0.7)))
    return image


def transform(item: Image.Image, rng: random.Random, target_h: int, lying_prob: float, max_size: tuple[int, int]) -> Image.Image:
    scale = target_h / max(item.height, item.width * 0.65)
    scale = min(scale, max_size[0] / item.width, max_size[1] / item.height)
    item = item.resize((max(2, round(item.width * scale)), max(2, round(item.height * scale))), Image.Resampling.LANCZOS)
    if rng.random() < lying_prob:
        item = item.rotate(rng.choice([72, 90, 108, 252, 270, 288]), resample=Image.Resampling.BICUBIC, expand=True)
    else:
        item = item.rotate(rng.uniform(-24, 24), resample=Image.Resampling.BICUBIC, expand=True)
    fit = min(1.0, max_size[0] / item.width, max_size[1] / item.height)
    if fit < 1.0:
        item = item.resize((max(2, round(item.width*fit)), max(2, round(item.height*fit))), Image.Resampling.LANCZOS)
    return item


def color_match(item: Image.Image, background: Image.Image, x: int, y: int) -> Image.Image:
    rgb = np.asarray(item.convert("RGB"), dtype=np.float32)
    bg = np.asarray(background.crop((max(0, x), max(0, y), min(background.width, x + item.width), min(background.height, y + item.height))).convert("RGB"), dtype=np.float32)
    if bg.size:
        # Small local white balance and exposure adjustment; keep packaging color intact.
        gain = np.clip(bg.mean(axis=(0, 1)) / 128.0, 0.84, 1.16)
        rgb *= gain[None, None, :]
    matched = Image.fromarray(np.uint8(np.clip(rgb, 0, 255))).convert("RGBA")
    matched.putalpha(item.getchannel("A"))
    return matched


def add_distractors(canvas: Image.Image, rng: random.Random) -> None:
    draw = ImageDraw.Draw(canvas)
    w, h = canvas.size
    for _ in range(rng.randint(0, 2)):
        x, y = rng.randrange(w), rng.randrange(h)
        if rng.random() < 0.55:
            ww, hh = rng.randint(40, max(41, w // 4)), rng.randint(22, max(23, h // 8))
            color = rng.choice([(170, 205, 221, 255), (208, 176, 191, 255), (174, 205, 164, 255)])
            draw.rounded_rectangle((x, y, min(w, x + ww), min(h, y + hh)), radius=4, fill=color, outline=(92, 92, 92, 255), width=2)
        elif rng.random() < .5:
            ww, hh = rng.randint(35, 70), rng.randint(45, 90)
            draw.polygon([(x, y+8), (x+ww, y+8), (x+ww-5, y+hh), (x+5, y+hh)], fill=(198, 168, 126, 255), outline=(85, 65, 45, 255))
            draw.arc((x+ww//4, y, x+3*ww//4, y+24), 180, 360, fill=(85, 65, 45, 255), width=3)
        else:
            ww, hh = rng.randint(25, 60), rng.randint(35, 80)
            draw.ellipse((x, y, min(w, x + ww), min(h, y + hh)), fill=(120, 136, 118, 105))


def effects(image: Image.Image, options: dict[str, Any], rng: random.Random) -> Image.Image:
    image = image.convert("RGB")
    if options.get("white_balance", True):
        channels = image.split()
        gains = [rng.uniform(.92, 1.08), rng.uniform(.96, 1.04), rng.uniform(.92, 1.08)]
        image = Image.merge("RGB", tuple(c.point(lambda v, g=g: int(max(0, min(255, v * g)))) for c, g in zip(channels, gains)))
    if options.get("defocus_blur", True) and rng.random() < 0.35:
        image = image.filter(ImageFilter.GaussianBlur(rng.uniform(.25, 1.0)))
    if options.get("motion_blur", True) and rng.random() < 0.2:
        horizontal = rng.random() < .5
        kernel = [0, 0, 0, 0, 1/3, 0, 0, 0, 0]
        if horizontal:
            kernel[3:6] = [1/3, 1/3, 1/3]
        else:
            kernel[1], kernel[4], kernel[7] = 1/3, 1/3, 1/3
        image = image.filter(ImageFilter.Kernel((3, 3), kernel, scale=1))
    arr = np.asarray(image, dtype=np.float32)
    if options.get("sensor_noise", True):
        arr += np.random.default_rng(rng.getrandbits(64)).normal(0, rng.uniform(1, 5), arr.shape)
    image = Image.fromarray(np.uint8(np.clip(arr, 0, 255)))
    if options.get("glare", True) and rng.random() < .18:
        overlay = Image.new("RGBA", image.size, (0, 0, 0, 0))
        d = ImageDraw.Draw(overlay)
        x, y = rng.randrange(image.width), rng.randrange(image.height)
        d.ellipse((x-35, y-16, x+35, y+16), fill=(255, 248, 220, rng.randrange(12, 38)))
        overlay = overlay.filter(ImageFilter.GaussianBlur(18))
        image = Image.alpha_composite(image.convert("RGBA"), overlay).convert("RGB")
    if options.get("jpeg", True):
        buf = io.BytesIO()
        image.save(buf, "JPEG", quality=rng.randint(68, 94), subsampling=0)
        buf.seek(0)
        image = Image.open(buf).convert("RGB").copy()
    return image


def generate(config_path: Path, seed: int, n_scenes: int, out_dir: Path) -> list[dict[str, Any]]:
    if n_scenes < 1:
        raise ValueError("n_scenes must be positive")
    config = yaml.safe_load(config_path.read_text(encoding="utf-8"))
    cfg = config["synthesis"]
    rng = random.Random(seed)
    refs_dir = Path(cfg["references_dir"]).expanduser()
    bg_dir = Path(cfg["background_dir"]).expanduser()
    if not refs_dir.is_dir():
        raise ValueError(f"Reference directory does not exist: {refs_dir}")
    if not bg_dir.is_dir():
        raise ValueError(f"Background directory does not exist: {bg_dir}")
    manifest = Path(cfg.get("split_manifest", REPO / "ml/autoresearch/benchmark_manifest.json"))
    excluded = unseen_skus(manifest)
    index = json.loads((refs_dir / "references_index.json").read_text(encoding="utf-8"))
    refs = {}
    for row in index["references"]:
        sid = row["sku_id"]
        if sid not in excluded and row.get("source") != "procedural_fallback":
            # Always matte the real source photo, never reuse legacy floodfill/GrabCut cutouts.
            path = refs_dir / row["raw_path"]
            if path.exists():
                refs.setdefault(sid, []).append(path)
    if not refs:
        raise ValueError(f"No seen SKU references under {refs_dir}")
    backgrounds = sorted(
        p for p in bg_dir.iterdir()
        if p.suffix.lower() in EXTS
        and not p.resolve().is_relative_to(refs_dir.resolve())
        and p.is_file()
    )
    if not backgrounds:
        raise ValueError(f"No background images under configured directory {bg_dir}")
    out_dir.mkdir(parents=True, exist_ok=True)
    (out_dir / "images").mkdir(exist_ok=True)
    (out_dir / "labels").mkdir(exist_ok=True)
    matting = cfg.get("matting", {})
    cached: dict[Path, Image.Image] = {}
    session = None
    sku_order = sorted(refs)
    records = []
    for n in range(n_scenes):
        width, height = int(cfg.get("img_width", 800)), int(cfg.get("img_height", 600))
        bg_path = rng.choice(backgrounds)
        with Image.open(bg_path) as src:
            canvas = ImageOps.fit(src.convert("RGB"), (width, height), method=Image.Resampling.LANCZOS).convert("RGBA")
        add_distractors(canvas, rng)
        names = rng.sample(sku_order, min(len(sku_order), rng.randint(int(cfg.get("min_items", 1)), int(cfg.get("max_items", 5)))))
        layers = []
        for sid in names:
            source = rng.choice(refs[sid])
            if source not in cached:
                cached[source], session = load_cutout(source, matting=matting, session=session)
            cutout = transform(cached[source], rng, rng.randint(height // 5, height // 2), float(cfg.get("lying_prob", .35)), (width, height))
            if layers and rng.random() < float(cfg.get("stacked_prob", .25)):
                previous = layers[-1]
                x = max(0, min(width-cutout.width, previous[2] + rng.randint(-cutout.width//3, cutout.width//3)))
                y = max(0, min(height-cutout.height, previous[3] + rng.randint(-cutout.height//3, cutout.height//3)))
            else:
                x = rng.randint(0, max(0, width - cutout.width))
                y = rng.randint(0, max(0, height - cutout.height))
            cutout = color_match(cutout, canvas, x, y)
            alpha = np.asarray(cutout.getchannel("A")) > 20
            mask = np.zeros((height, width), dtype=bool)
            mask[y:y+cutout.height, x:x+cutout.width] = alpha
            layers.append((sid, cutout, x, y, mask))
        # Remove heavily hidden products before compositing; recompute visibility after each removal.
        keep = list(range(len(layers)))
        while True:
            bad = [i for pos, i in enumerate(keep) if not passes_occlusion(layers[i][4], [layers[j][4] for j in keep[pos+1:]], float(cfg.get("max_occlusion", .40)))]
            if not bad:
                break
            keep = [i for i in keep if i not in bad]
        for i in keep:
            sid, cutout, x, y, _ = layers[i]
            alpha = cutout.getchannel("A")
            contact = Image.new("RGBA", cutout.size, (22, 18, 14, 0))
            contact.putalpha(alpha.filter(ImageFilter.GaussianBlur(2)).point(lambda p: int(p * .32)))
            drop = Image.new("RGBA", cutout.size, (18, 16, 14, 0))
            drop.putalpha(alpha.filter(ImageFilter.GaussianBlur(6)).point(lambda p: int(p * .20)))
            canvas.alpha_composite(drop, (min(width-cutout.width, x+9), min(height-cutout.height, y+12)))
            canvas.alpha_composite(contact, (x, y+2 if y+cutout.height < height else y))
            canvas.alpha_composite(cutout, (x, y))
        labels = []
        occ_rows = []
        for pos, i in enumerate(keep):
            sid, _, _, _, mask = layers[i]
            visible = mask.copy()
            for j in keep[pos+1:]:
                visible &= ~layers[j][4]
            ys, xs = np.where(visible)
            if not len(xs):
                continue
            box = (int(xs.min()), int(ys.min()), int(xs.max()+1), int(ys.max()+1))
            labels.append(yolo_label(box, width, height))
            occ_rows.append({"sku_id": sid, "bbox": list(box), "occlusion": round(1-int(visible.sum())/max(1,int(mask.sum())), 4)})
        image = effects(canvas, cfg.get("effects", {}), rng)
        stem = f"scene_{n:06d}"
        image.save(out_dir / "images" / f"{stem}.jpg", quality=95, subsampling=0)
        (out_dir / "labels" / f"{stem}.txt").write_text("\n".join(labels) + ("\n" if labels else ""), encoding="utf-8")
        records.append({"image": f"images/{stem}.jpg", "labels": f"labels/{stem}.txt", "background": str(bg_path), "items": occ_rows})
    (out_dir / "metadata.json").write_text(json.dumps({"seed": seed, "scenes": records}, indent=2), encoding="utf-8")
    return records


def render_qa_grid(out_dir: Path, destination: Path, count: int = 16) -> None:
    paths = sorted((out_dir / "images").glob("*.jpg"))[:count]
    if not paths:
        raise ValueError("No generated scenes available for QA grid")
    cols, rows = 4, (len(paths) + 3) // 4
    thumb_w, thumb_h = 320, 240
    grid = Image.new("RGB", (cols * thumb_w, rows * (thumb_h + 24)), LETTERBOX_FILL_RGB)
    draw = ImageDraw.Draw(grid)
    for i, path in enumerate(paths):
        image = Image.open(path).convert("RGB")
        labels = (out_dir / "labels" / f"{path.stem}.txt").read_text().splitlines()
        for line in labels:
            _, xc, yc, nw, nh = line.split()
            x0 = (float(xc)-float(nw)/2)*image.width
            y0 = (float(yc)-float(nh)/2)*image.height
            x1 = (float(xc)+float(nw)/2)*image.width
            y1 = (float(yc)+float(nh)/2)*image.height
            ImageDraw.Draw(image).rectangle((x0, y0, x1, y1), outline=(0, 255, 70), width=max(2, image.width//300))
        image.thumbnail((thumb_w, thumb_h), Image.Resampling.LANCZOS)
        x, y = (i % cols) * thumb_w, (i // cols) * (thumb_h + 24)
        grid.paste(image, (x, y + (thumb_h-image.height)//2))
        draw.text((x + 4, y + thumb_h + 3), path.stem, fill=(20, 20, 20))
    destination.parent.mkdir(parents=True, exist_ok=True)
    grid.save(destination, format="PNG", optimize=False)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--config", type=Path, default=Path("ml/autoresearch/synth_config.yaml"))
    parser.add_argument("--seed", type=int, default=None)
    parser.add_argument("--n_scenes", "--n-scenes", type=int, default=16)
    parser.add_argument("--out_dir", "--out-dir", type=Path, default=Path("ml/.cache/synth_scenes"))
    parser.add_argument("--qa-grid", type=Path, default=None, help="Optional box-overlay QA PNG path")
    args = parser.parse_args(argv)
    cfg = yaml.safe_load(args.config.read_text(encoding="utf-8"))["synthesis"]
    generate(args.config, int(cfg.get("seed", 42) if args.seed is None else args.seed), args.n_scenes, args.out_dir)
    if args.qa_grid:
        render_qa_grid(args.out_dir, args.qa_grid)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
