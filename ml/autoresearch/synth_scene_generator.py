#!/usr/bin/env python3
"""Seeded cut-paste generator with visibility-derived YOLO labels."""
from __future__ import annotations

import argparse
import hashlib
import io
import json
import os
import random
import sys
from dataclasses import dataclass
from pathlib import Path
from tempfile import NamedTemporaryFile
from typing import Any

import numpy as np
import yaml
from PIL import Image, ImageDraw, ImageFilter, ImageFont, ImageOps

EXTS = {".jpg", ".jpeg", ".png", ".webp", ".bmp"}
REPO = Path(__file__).resolve().parents[2]
if str(REPO) not in sys.path:
    sys.path.insert(0, str(REPO))

from ml.autoresearch.synth_constants import LETTERBOX_FILL_RGB
from ml.autoresearch.hard_negative_curriculum import seen_confusion_pairs
from ml.autoresearch.synth_surfaces import DISTRACTORS, SURFACES, cached_surfaces, distractor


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
    with Image.open(source) as original:
        image = ImageOps.exif_transpose(original).convert("RGBA")
    if image.getchannel("A").getextrema() != (255, 255):
        return trim_alpha(image), session
    home = Path(matting.get("cache_dir", "ml/.cache/rembg")).expanduser().resolve()
    cache = home / "cutouts_v1"
    digest = hashlib.sha256(source.read_bytes() + json.dumps(matting, sort_keys=True).encode()).hexdigest()
    cached = cache / f"{digest}.png"
    if cached.is_file():
        with Image.open(cached) as cutout:
            return cutout.copy(), session
    try:
        from rembg import new_session, remove
    except ImportError as exc:
        raise RuntimeError("Opaque reference needs rembg; install `rembg[cpu]` in the worktree venv") from exc
    if session is None:
        previous_home = os.environ.get("REMBG_HOME")
        os.environ["REMBG_HOME"] = str(home)
        try:
            session = new_session(matting.get("model", "birefnet-general-lite"), providers=["CPUExecutionProvider"])
        finally:
            if previous_home is None:
                del os.environ["REMBG_HOME"]
            else:
                os.environ["REMBG_HOME"] = previous_home
    image = remove(
        image.convert("RGB"), session=session, alpha_matting=bool(matting.get("alpha_matting", False)),
        alpha_matting_foreground_threshold=int(matting.get("foreground_threshold", 240)),
        alpha_matting_background_threshold=int(matting.get("background_threshold", 10)),
        alpha_matting_erode_size=int(matting.get("erode_size", 10)),
        post_process_mask=False, decontaminate=True,
    ).convert("RGBA")
    cutout = trim_alpha(image)
    cache.mkdir(parents=True, exist_ok=True)
    with NamedTemporaryFile(dir=cache, suffix=".png", delete=False) as temporary:
        temporary_path = Path(temporary.name)
        try:
            cutout.save(temporary, format="PNG")
            temporary.close()
            temporary_path.replace(cached)
        finally:
            temporary_path.unlink(missing_ok=True)
    return cutout, session


def trim_alpha(image: Image.Image) -> Image.Image:
    alpha = image.getchannel("A")
    bbox = alpha.point(lambda value: 255 if value > 8 else 0).getbbox()
    if not bbox:
        raise ValueError("Matting produced an empty foreground mask")
    image = image.crop(bbox)
    # Gentle edge feathering keeps labels based on the actual visible alpha.
    image.putalpha(image.getchannel("A").filter(ImageFilter.GaussianBlur(0.7)))
    return image


# Longest dimensions in cm, approximated from the catalog packaging type.
PRODUCT_CM = {"can": 12, "pet_bottle": 22, "sachet": 12, "box": 17, "pouch": 16,
              "tube": 16, "pack": 12, "loose": 10}
EFFECT_NAMES = {
    "motion_blur": "Motion blur", "defocus_blur": "Defocus blur", "jpeg": "JPEG compression",
    "white_balance": "White-balance shift", "sensor_noise": "Sensor noise", "glare": "Glare",
}


@dataclass
class Layer:
    image: Image.Image
    x: int
    y: int
    mask: np.ndarray
    name: str
    pose: str = ""
    stacked: bool = False
    source: str = ""

    def center(self) -> tuple[float, float]:
        return self.x + self.image.width / 2, self.y + self.image.height / 2


def layer_at(image: Image.Image, alpha: np.ndarray, x: int, y: int, size: tuple[int, int],
             name: str, pose: str, source: str, stacked: bool = False) -> Layer:
    w, h = size
    left, top = max(0, x), max(0, y)
    right, bottom = min(w, x + image.width), min(h, y + image.height)
    mask = np.zeros((h, w), dtype=bool)
    mask[top:bottom, left:right] = alpha[top-y:bottom-y, left-x:right-x]
    return Layer(image, x, y, mask, name, pose, stacked, source)


def transform(item: Image.Image, rng: random.Random, length: float, lying_prob: float,
              limit: int) -> tuple[Image.Image, str]:
    ratio = min(length, limit) / max(item.size)
    width, height = (max(2, round(value * ratio)) for value in item.size)
    if rng.random() < lying_prob:
        angle, pose = rng.choice([-90, 90]) + rng.uniform(-33, 33), "lying"
        height = max(2, round(height * rng.uniform(.77, .96)))
    else:
        angle, pose = rng.choice([-1, 1]) * rng.uniform(6, 38), "tilted"
        width = max(2, round(width * rng.uniform(.85, 1.0)))
    item = item.resize((width, height), Image.Resampling.LANCZOS)
    return item.rotate(angle, resample=Image.Resampling.BICUBIC, expand=True), pose


def paste_with_shadow(canvas: Image.Image, layer: Layer) -> None:
    image, x, y = layer.image, layer.x, layer.y
    alpha = layer.image.getchannel("A")
    for radius, opacity, dx, dy in [(5, .25, 7, 9), (1.7, .38, 2, 3)]:
        shadow = Image.new("RGBA", image.size, (20, 17, 14, 0))
        shadow.putalpha(alpha.filter(ImageFilter.GaussianBlur(radius)).point(lambda p: int(p * opacity)))
        canvas.alpha_composite(shadow, (x + dx, y + dy))
    canvas.alpha_composite(image, (x, y))


def color_match(item: Image.Image, background: Image.Image, x: int, y: int) -> Image.Image:
    rgb = np.asarray(item.convert("RGB"), dtype=np.float32)
    patch = background.crop((x, y, x + item.width, y + item.height)).resize((1, 1)).getpixel((0, 0))[:3]
    level = np.mean(patch)
    gain = 1 + np.clip((level - 145) / 450, -.14, .10) + (np.array(patch) - level) / 620
    matched = Image.fromarray(np.uint8(np.clip(rgb * gain, 0, 255))).convert("RGBA")
    matched.putalpha(item.getchannel("A"))
    return matched


def visible_masks(layers: list[Layer], foreground: np.ndarray | None = None) -> list[np.ndarray]:
    if not layers:
        return []
    covered = np.zeros_like(layers[0].mask) if foreground is None else foreground.copy()
    masks = []
    for layer in reversed(layers):
        masks.append(layer.mask & ~covered)
        covered |= layer.mask
    return masks[::-1]


def within_occlusion(layers: list[Layer], maximum: float, foreground: np.ndarray | None = None) -> bool:
    return all(np.count_nonzero(visible) >= np.count_nonzero(layer.mask) * (1 - maximum)
               for visible, layer in zip(visible_masks(layers, foreground), layers))


def place_products(canvas: Image.Image, products: list[tuple[str, Image.Image, float, str]],
                   lookalike_pair: list[str], pixels_per_cm: float, cfg: dict[str, Any],
                   rng: random.Random) -> list[Layer]:
    width, height = canvas.size
    maximum = float(cfg.get("max_occlusion", .40))
    target = float(cfg.get("target_occlusion", 0))
    for shrink in (1, .86, .73, .58):
        layers: list[Layer] = []
        for i, (sid, cutout, cm, source) in enumerate(products):
            item, pose = transform(cutout, rng, pixels_per_cm * cm * shrink * rng.uniform(.84, 1.13),
                                   float(cfg.get("lying_prob", .35)), round(min(canvas.size) * .48))
            w, h = item.size
            alpha = np.asarray(item.getchannel("A")) > 20
            prefer_stack = bool(layers) and rng.random() < float(cfg.get("stacked_prob", .25))
            # Try a crossing overlap first for stacks, then ordinary positions. A failed
            # layout retries at a smaller scale while retaining every sampled SKU.
            for trial in range(96):
                target_pair = target > 0 and i == 1 and trial < 48
                stacked = target_pair or (prefer_stack and trial < 24)
                nearby_pair = len(lookalike_pair) == 2 and i == 1 and trial < 20
                if stacked or nearby_pair:
                    anchor = layers[0] if nearby_pair else rng.choice(layers)
                    cx, cy = anchor.center()
                    reach = rng.uniform(0, .5) if target_pair else (.45 if stacked else .64)
                    angle = rng.uniform(0, 2 * np.pi)
                    x = round(cx - w / 2 + np.cos(angle) * (anchor.image.width + w) * reach)
                    y = round(cy - h / 2 + np.sin(angle) * (anchor.image.height + h) * reach)
                    x, y = max(0, min(width - w, x)), max(0, min(height - h, y))
                elif trial < 48:
                    x = max(0, min(width - w, round(rng.gauss((width - w) / 2, width * .17))))
                    y = max(0, min(height - h, round(rng.gauss((height - h) / 2, height * .17))))
                else:
                    x, y = rng.randint(0, width - w), rng.randint(0, height - h)
                candidate = layer_at(item, alpha, x, y, canvas.size, sid, pose, source, stacked)
                if stacked:
                    overlap = np.count_nonzero(anchor.mask & candidate.mask)
                    if overlap < .10 * min(np.count_nonzero(anchor.mask), np.count_nonzero(candidate.mask)):
                        continue
                    if target_pair and overlap < target * np.count_nonzero(anchor.mask):
                        continue
                if within_occlusion([*layers, candidate], maximum):
                    candidate.image = color_match(item, canvas, x, y)
                    layers.append(candidate)
                    break
            else:
                break
        if len(layers) == len(products):
            return layers
    raise ValueError("Could not place all sampled products within the occlusion limit")


def place_distractor(size: tuple[int, int], products: list[Layer], pixels_per_cm: float,
                     foreground: bool, maximum: float, rng: random.Random,
                     *, kind: str | None = None) -> Layer | None:
    width, height = size
    name = kind or rng.choice(DISTRACTORS)
    angle = rng.uniform(-32, 32) if name == "hand" else rng.uniform(-46, 46)
    prop = distractor(name, pixels_per_cm, rng).rotate(angle, resample=Image.Resampling.BICUBIC, expand=True)
    prop = prop.crop(prop.getbbox())
    w, h = prop.size
    alpha = np.asarray(prop.getchannel("A")) > 96
    for _ in range(30):
        if foreground:
            target = rng.choice(products)
            cx, cy = target.center()
            x = round(cx - w / 2 + rng.uniform(-.52, .52) * (w + target.image.width))
            y = round(cy - h / 2 + rng.uniform(-.45, .45) * (h + target.image.height))
            x, y = max(-w // 2, min(width - w // 2, x)), max(-h // 2, min(height - h // 2, y))
        else:
            x = rng.randint(-w // 3, max(-w // 3, width - 2 * w // 3))
            y = rng.randint(-h // 3, max(-h // 3, height - 2 * h // 3))
        if name == "hand":
            y = height - round(h * rng.uniform(.63, .93))  # Enter the frame wrist-first from the cashier's side.
        candidate = layer_at(prop, alpha, x, y, size, name, "", "")
        if not foreground and candidate.mask.any():
            return candidate
        if not foreground:
            continue
        overlap = np.count_nonzero(candidate.mask & target.mask)
        if overlap >= .035 * np.count_nonzero(target.mask) and within_occlusion(products, maximum, candidate.mask):
            return candidate
    return None


def effects(image: Image.Image, options: dict[str, Any], rng: random.Random) -> tuple[Image.Image, list[str], int | None]:
    image = image.convert("RGB")
    applied = []
    quality = None
    for name, probability in (("white_balance", .6), ("glare", .38), ("defocus_blur", .32),
                              ("motion_blur", .34), ("sensor_noise", .60), ("jpeg", .64)):
        effect_rng = random.Random(rng.getrandbits(64))
        if not options.get(name, True) or effect_rng.random() >= probability:
            continue
        applied.append(name)
        if name == "white_balance":
            shift = effect_rng.choice([-1, 1]) * effect_rng.uniform(.10, .24)
            gains = (1 + shift, effect_rng.uniform(.96, 1.04), 1 - shift)
            image = Image.merge("RGB", tuple(c.point(lambda v: max(0, min(255, round(v * g))))
                                             for c, g in zip(image.split(), gains)))
        elif name == "glare":
            y, x = np.mgrid[:image.height, :image.width]
            cx = effect_rng.uniform(.20, .80) * image.width
            cy = effect_rng.uniform(.16, .76) * image.height
            dx, dy = x - cx, y - cy
            spread = ((dx + .48 * dy) / (.17 * image.width)) ** 2 + (dy / (.045 * image.height)) ** 2
            alpha = Image.fromarray(np.uint8(np.exp(-spread * .5) * effect_rng.uniform(120, 185)))
            image.paste((255, 250, 232), mask=alpha)
        elif name == "defocus_blur":
            image = image.filter(ImageFilter.GaussianBlur(effect_rng.uniform(1.4, 3.4)))
        elif name == "motion_blur":
            # Pillow's convolution supports 5x5. Two directional passes approximate a longer exposure.
            kernel = np.zeros((5, 5))
            direction = effect_rng.choice([(0, 1), (1, 0), (1, 1), (1, -1)])
            for k in range(-2, 3):
                kernel[2 + k * direction[0], 2 + k * direction[1]] = 1
            blur = ImageFilter.Kernel((5, 5), kernel.ravel(), scale=5)
            image = image.filter(blur).filter(blur)
        elif name == "sensor_noise":
            noise = np.random.default_rng(effect_rng.getrandbits(64))
            read_noise = noise.normal(0, effect_rng.uniform(4, 10), (image.height, image.width, 1))
            chroma_noise = noise.normal(0, 2.4, (image.height, image.width, 3))
            image = Image.fromarray(np.uint8(np.clip(np.asarray(image) + read_noise + chroma_noise, 0, 255)))
        else:
            quality = effect_rng.randint(30, 67)
    return image, applied, quality


def load_references(refs_dir: Path, split: dict[str, Any], reuse_catalog_cutouts: bool = False) -> dict[str, list[tuple[Path, str]]]:
    excluded = set(split["unseen_skus"])
    seen = set(split["seen_skus"]) if "seen_skus" in split else None
    index = json.loads((refs_dir / "references_index.json").read_text(encoding="utf-8"))
    real: dict[str, list[tuple[Path, str]]] = {}
    procedural: dict[str, list[tuple[Path, str]]] = {}
    for row in index["references"]:
        sid, source = row["sku_id"], row.get("source", "reference")
        if sid in excluded or (seen is not None and sid not in seen):
            continue
        synthetic = source == "procedural_fallback"
        paths = [row["raw_path"]]
        if (synthetic or reuse_catalog_cutouts) and row.get("cutout_path"):
            paths.insert(0, row["cutout_path"])
        for relative in paths:
            path = (refs_dir / relative).resolve()
            if path.is_relative_to(refs_dir.resolve()) and path.is_file():
                (procedural if synthetic else real).setdefault(sid, []).append((path, source))
                break
    refs = procedural | real  # Use catalog artwork only where the reference index lacks a photo.
    if seen is not None and (missing := seen - refs.keys()):
        raise ValueError(f"Missing references for {len(missing)} seen SKUs: {', '.join(sorted(missing))}")
    if not refs:
        raise ValueError(f"No seen SKU references under {refs_dir}")
    return refs


def choose_backgrounds(cfg: dict[str, Any], refs_dir: Path) -> tuple[list[Path], bool]:
    if not cfg.get("background_dir"):
        cache = Path(cfg.get("background_cache_dir", "ml/.cache/synth_backgrounds_v2")).expanduser()
        return cached_surfaces(cache), True
    directory = Path(cfg["background_dir"]).expanduser()
    images = sorted(
        path for path in directory.iterdir()
        if path.suffix.lower() in EXTS and path.is_file()
        and not path.resolve().is_relative_to(refs_dir.resolve())
    )
    if not images:
        raise ValueError(f"No background images under configured directory {directory}")
    return images, False


def generate(config_path: Path, seed: int, n_scenes: int, out_dir: Path,
             *, reuse_catalog_cutouts: bool = False) -> list[dict[str, Any]]:
    cfg = yaml.safe_load(config_path.read_text(encoding="utf-8"))["synthesis"]
    refs_dir = Path(cfg["references_dir"]).expanduser()
    manifest = Path(cfg.get("split_manifest", REPO / "ml/autoresearch/benchmark_manifest.json")).expanduser()
    split = json.loads(manifest.read_text(encoding="utf-8"))
    return generate_scenes(cfg, seed, n_scenes, out_dir, refs_dir, split,
                           reuse_catalog_cutouts=reuse_catalog_cutouts)


def generate_scenes(cfg: dict[str, Any], seed: int, n_scenes: int, out_dir: Path,
                    refs_dir: Path, split: dict[str, Any],
                    *, reuse_catalog_cutouts: bool = False) -> list[dict[str, Any]]:
    if n_scenes < 1:
        raise ValueError("n_scenes must be positive")
    rng = random.Random(seed)
    size = int(cfg.get("img_width", 800)), int(cfg.get("img_height", 600))
    minimum, maximum = int(cfg.get("min_items", 1)), int(cfg.get("max_items", 6))
    occlusion_limit = float(cfg.get("max_occlusion", .40))
    target_occlusion = float(cfg.get("target_occlusion", 0))
    min_visible = float(cfg.get("min_visible", 0))
    maximum_occlusion = .60 if target_occlusion else .40
    empty_scenes = int(cfg.get("empty_scenes", 0))
    small_probability = float(cfg.get("small_item_probability", 0))
    if not (1 <= minimum <= maximum <= 6 and 0 <= target_occlusion <= occlusion_limit <= maximum_occlusion
            and min(size) >= 32):
        raise ValueError(
            f"Require 1–6 items, up to {maximum_occlusion:.0%} occlusion, and image dimensions of at least 32 px"
        )
    if not 0 <= min_visible <= 1:
        raise ValueError("Require a visible fraction between 0 and 1")
    if not (0 <= empty_scenes <= n_scenes and 0 <= small_probability <= 1):
        raise ValueError("Invalid empty-scene count or small-item probability")
    refs = load_references(refs_dir, split, reuse_catalog_cutouts)
    sku_order = sorted(refs)
    catalog = json.loads((REPO / "ml/data/catalog_100_vn_skus.json").read_text(encoding="utf-8"))["skus"]
    packaging = {sku["id"]: sku["packaging"] for sku in catalog}
    groups: dict[str, list[str]] = {}
    for sku in catalog:
        if sku["id"] in refs and sku["lookalike_group"]:
            groups.setdefault(sku["lookalike_group"], []).append(sku["id"])
    lookalikes = [group for group in groups.values() if len(group) >= 2]
    confusion_pairs = seen_confusion_pairs(cfg.get("confusion_pairs", []), set(refs))
    backgrounds, procedural = choose_backgrounds(cfg, refs_dir)
    for folder in ("images", "labels"):
        (out_dir / folder).mkdir(parents=True, exist_ok=True)
    matting = cfg.get("matting", {})
    cached: dict[Path, Image.Image] = {}
    fitted_surfaces: dict[Path, Image.Image] = {}
    session = None
    records = []
    counts: list[int] = []
    for n in range(n_scenes):
        count = 0
        if n < n_scenes - empty_scenes:
            if not counts:
                counts = list(range(minimum, maximum + 1))
                rng.shuffle(counts)
            count = counts.pop()
        scene_rng = random.Random(rng.getrandbits(64))
        bg_path = scene_rng.choice(backgrounds)
        if bg_path in fitted_surfaces:
            canvas = fitted_surfaces[bg_path].copy()
        else:
            with Image.open(bg_path) as src:
                canvas = ImageOps.fit(ImageOps.exif_transpose(src).convert("RGB"), size,
                                      method=Image.Resampling.LANCZOS).convert("RGBA")
            if procedural:
                fitted_surfaces[bg_path] = canvas.copy()
        pixels_per_cm = min(size) / scene_rng.uniform(43, 56)
        pair = []
        if count >= 2 and (confusion_pairs or lookalikes) and scene_rng.random() < float(cfg.get("lookalike_prob", .35)):
            pair = list(scene_rng.choice(confusion_pairs)) if confusion_pairs else scene_rng.sample(scene_rng.choice(lookalikes), 2)
        pool = [sid for sid in sku_order if sid not in pair]
        slots = count - len(pair)
        names = pair + scene_rng.sample(pool, min(slots, len(pool)))
        if len(names) < count:
            names += scene_rng.choices(sku_order, k=count - len(names))
        products = []
        small_items = []
        for sid in names:
            path, source = scene_rng.choice(refs[sid])
            if path not in cached:
                cached[path], session = load_cutout(path, matting=matting, session=session)
            cm = PRODUCT_CM.get(packaging.get(sid, ""), 14)
            if sid.endswith(("1l", "750ml", "900ml", "1kg")):
                cm *= 1.23
            cutout = cached[path]
            thin = max(cutout.size) >= 1.8 * min(cutout.size)
            small = bool(small_probability) and scene_rng.random() < small_probability ** (1 if thin else 1.5)
            if small:
                cm *= scene_rng.uniform(.45, .72)
            small_items.append(small)
            products.append((sid, cached[path], cm, source))
        layers = place_products(canvas, products, pair, pixels_per_cm, cfg, scene_rng)
        prop_rows = []
        foreground = None
        if not count or scene_rng.random() < float(cfg.get("distractor_prob", .8)):
            on_top = count > 0 and scene_rng.random() < float(cfg.get("foreground_distractor_prob", .55))
            if count:
                prop = place_distractor(size, layers, pixels_per_cm, on_top, occlusion_limit, scene_rng)
            else:
                kind = DISTRACTORS[(n - n_scenes + empty_scenes) % len(DISTRACTORS)]
                prop = place_distractor(size, [], pixels_per_cm, False, occlusion_limit, scene_rng, kind=kind)
                if prop is None:
                    raise ValueError(f"Could not place {kind} in a background training scene")
            if prop is None and on_top:
                on_top = False
                prop = place_distractor(size, layers, pixels_per_cm, on_top, occlusion_limit, scene_rng)
            if prop:
                ys, xs = np.nonzero(prop.mask)
                prop_rows.append({"kind": prop.name, "foreground": on_top,
                                  "bbox": [int(xs.min()), int(ys.min()), int(xs.max() + 1), int(ys.max() + 1)]})
                if on_top:
                    foreground = prop
                else:
                    paste_with_shadow(canvas, prop)
        for layer in layers:
            paste_with_shadow(canvas, layer)
        if foreground:
            paste_with_shadow(canvas, foreground)
        labels, items = [], []
        masks = visible_masks(layers, foreground.mask if foreground else None)
        for layer, visible, small in zip(layers, masks, small_items, strict=True):
            ys, xs = np.nonzero(visible)
            fraction = len(xs) / np.count_nonzero(layer.mask)
            if not len(xs) or fraction < min_visible:
                continue
            box = (int(xs.min()), int(ys.min()), int(xs.max() + 1), int(ys.max() + 1))
            labels.append(yolo_label(box, *size))
            items.append({"sku_id": layer.name, "bbox": list(box), "pose": layer.pose, "source": layer.source,
                          "stacked": layer.stacked, "small_scale": small,
                          "occlusion": round(1 - fraction, 6)})
        image, applied, quality = effects(canvas, cfg.get("effects", {}), scene_rng)
        stem = f"scene_{n:06d}"
        # Lossless storage keeps the disabled JPEG path clean and preserves the optional single compression pass.
        if quality is not None:
            with io.BytesIO() as buffer:
                image.save(buffer, "JPEG", quality=quality, subsampling=2)
                buffer.seek(0)
                with Image.open(buffer) as jpeg:
                    image = jpeg.copy()
        image.save(out_dir / "images" / f"{stem}.png")
        (out_dir / "labels" / f"{stem}.txt").write_text("".join(label + "\n" for label in labels), encoding="utf-8")
        records.append({"image": f"images/{stem}.png", "labels": f"labels/{stem}.txt",
                        "background": bg_path.name, "surface": bg_path.stem.rsplit("_", 1)[0] if procedural else "photo",
                        "items": items, "lookalike_pair": pair, "distractors": prop_rows,
                        "effects": applied, "jpeg_quality": quality})
    (out_dir / "metadata.json").write_text(json.dumps({"seed": seed, "scenes": records}, indent=2), encoding="utf-8")
    return records


def render_qa_grid(out_dir: Path, destination: Path, count: int = 16,
                   *, indices: list[int] | None = None) -> None:
    scenes = json.loads((out_dir / "metadata.json").read_text(encoding="utf-8"))["scenes"]
    if not scenes:
        raise ValueError("No generated scenes available for QA grid")
    if indices is not None:
        selected = [scenes[index] for index in indices]
    else:
        # Keep one of each procedural surface and prioritize multi-SKU scenes.
        scenes.sort(key=lambda scene: len({item["sku_id"] for item in scene["items"]}) > 1, reverse=True)
        selected = [found for surface in SURFACES
                    if (found := next((scene for scene in scenes if scene["surface"] == surface), None)) is not None]
        selected += [scene for scene in scenes if scene not in selected]
        selected = selected[:count]

    cols, rows = 4, (len(selected) + 3) // 4
    thumb_w, thumb_h, caption_h, gap = 360, 270, 66, 7
    grid = Image.new("RGB", (cols * (thumb_w + gap) + gap, rows * (thumb_h + caption_h + gap) + gap),
                     LETTERBOX_FILL_RGB)
    draw = ImageDraw.Draw(grid)
    title, caption = ImageFont.load_default(16), ImageFont.load_default(14)
    for i, scene in enumerate(selected):
        with Image.open(out_dir / scene["image"]) as raw:
            image = raw.convert("RGB")
        overlay = ImageDraw.Draw(image)
        for item in scene["items"]:
            x0, y0, x1, y1 = item["bbox"]
            overlay.rectangle((x0, y0, x1 - 1, y1 - 1), outline=(98, 255, 114), width=max(2, image.width // 420))
        image.thumbnail((thumb_w, thumb_h), Image.Resampling.LANCZOS)
        x, y = gap + (i % cols) * (thumb_w + gap), gap + (i // cols) * (thumb_h + caption_h + gap)
        grid.paste(image, (x + (thumb_w - image.width) // 2, y + (thumb_h - image.height) // 2))
        text_y = y + thumb_h
        draw.rectangle((x, text_y, x + thumb_w - 1, text_y + caption_h - 1), fill=(29, 32, 35))
        n = len(scene["items"])
        clutter = ", ".join(prop["kind"] for prop in scene["distractors"])
        summary = f"{n} {'item' if n == 1 else 'items'}  ·  {scene['surface']}"
        if clutter:
            summary += f"  ·  {clutter}"
        draw.text((x + 9, text_y + 5), summary, fill="white", font=title)
        names = [EFFECT_NAMES[name] for name in scene["effects"]] or ["No camera effects"]
        line = ""
        for name in names:
            extended = f"{line} · {name}" if line else name
            if draw.textlength(extended, font=caption) > thumb_w - 18:
                draw.text((x + 9, text_y + 27), line, fill=(212, 223, 231), font=caption)
                text_y += 17
                line = name
            else:
                line = extended
        draw.text((x + 9, text_y + 27), line, fill=(212, 223, 231), font=caption)
    destination.parent.mkdir(parents=True, exist_ok=True)
    grid.save(destination, format="PNG")


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--config", type=Path, default=Path("ml/autoresearch/synth_config.yaml"))
    parser.add_argument("--seed", type=int, default=None)
    parser.add_argument("--n_scenes", "--n-scenes", type=int, default=16)
    parser.add_argument("--out_dir", "--out-dir", type=Path, default=Path("ml/.cache/synth_scenes"))
    parser.add_argument("--qa-grid", type=Path, default=None, help="Optional box-overlay QA PNG path")
    parser.add_argument("--qa-scenes", type=int, nargs="+", help="Zero-based scene indices to include in --qa-grid")
    parser.add_argument("--reuse-catalog-cutouts", action="store_true", help="Prefer existing indexed alpha cutouts for QA")
    args = parser.parse_args(argv)
    if args.qa_scenes and (not args.qa_grid or any(not 0 <= i < args.n_scenes for i in args.qa_scenes)):
        parser.error("--qa-scenes requires --qa-grid and scene indices within --n-scenes")
    cfg = yaml.safe_load(args.config.read_text(encoding="utf-8"))["synthesis"]
    generate(args.config, int(cfg.get("seed", 42) if args.seed is None else args.seed), args.n_scenes, args.out_dir,
             reuse_catalog_cutouts=args.reuse_catalog_cutouts)
    if args.qa_grid:
        render_qa_grid(args.out_dir, args.qa_grid, indices=args.qa_scenes)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
