"""Prepare a seen-only crop bundle and cache frozen W4 teachers on the local GPU."""

import argparse
import json
import math
from collections import Counter
from pathlib import Path
from random import Random

import numpy as np
import torch
from PIL import Image
from torch.nn import functional as F

from ml.autoresearch import eval_harness as eh
from ml.autoresearch.embedder_bakeoff import (
    BACKBONES,
    CACHE,
    clutter_boxes,
    train_manifest,
)
from ml.autoresearch.embedder_distill import (
    MODELS,
    CropDataset,
    bundle_rows,
    load_backbone,
)
from ml.autoresearch.hard_negative_curriculum import detector_crop


def gallery_views(root, skus):
    index = json.loads((root / "references_index.json").read_text())["references"]
    groups = {sku: [] for sku in skus}
    for row in index:
        if row["sku_id"] in groups:
            groups[row["sku_id"]].append(row)
    for sku, refs in groups.items():
        count = 0
        for row in sorted(refs, key=lambda item: item["source"] == "procedural_fallback"):
            path = eh._relative_path(root, row["cutout_path"])
            if not path.is_file():
                path = eh._relative_path(root, row["raw_path"])
            if not path.is_file():
                continue
            with Image.open(path) as image:
                rgba = image.convert("RGBA")
            matte = Image.new("RGBA", rgba.size, (240, 240, 240, 255))
            matte.alpha_composite(rgba)
            count += 1
            yield sku, matte.convert("RGB"), rgba if row["source"] != "procedural_fallback" else None
            if count == 4:
                break
        if not count:
            raise ValueError(f"No enrollment view for {sku}")


def occlude(image, bbox, cutouts, rng):
    """Paste a genuine alpha cutout inside the annotated box at 15–55% coverage."""
    x1, y1, x2, y2 = map(round, bbox)
    w, h = x2 - x1, y2 - y1
    if min(w, h) < 12:
        return image, None
    for _ in range(8):
        cutout, density = rng.choice(cutouts)
        fraction = rng.uniform(.16, min(.54, density))
        scale = math.sqrt(fraction / density)
        patch = cutout.resize((round(w * scale), round(h * scale)), Image.Resampling.BICUBIC)
        actual = np.count_nonzero(np.asarray(patch.getchannel("A")) >= 128) / (w * h)
        if .15 <= actual <= .55:
            view = image.copy()
            x = x1 + rng.randrange(w - patch.width + 1)
            y = y1 + rng.randrange(h - patch.height + 1)
            view.paste(patch, (x, y), patch)
            return view, actual
    raise ValueError("Could not sample an in-range photographic occlusion")


def make_crops(args, output):
    manifest = train_manifest(args.manifest)
    skus = sorted(manifest["seen_skus"])
    labels = {sku: i for i, sku in enumerate(skus)}
    photos = eh.load_split(args.benchmark_root, manifest, "photoreal_train")
    seed = 42
    import yaml

    from ml.autoresearch.synth_scene_generator import generate_scenes

    phase_dir = CACHE / "phase3"
    texture_dir = CACHE / "textures"
    cfg = yaml.safe_load(Path(__file__).with_name("synth_config.yaml").read_text())["synthesis"]
    cfg.update(background_dir=None, background_cache_dir=str(texture_dir),
               matting=cfg["matting"] | {"cache_dir": str(CACHE / "matting")})
    count = cfg["training_scenes"] - len(photos)
    phase_meta = phase_dir / "metadata.json"
    if phase_meta.is_file():
        cached = json.loads(phase_meta.read_text())
        if cached["seed"] != seed or len(cached["scenes"]) != count:
            raise ValueError("Cached Phase 3 draw has the wrong seed or scene count")
        synthetic = cached["scenes"]
    else:
        synthetic = generate_scenes(cfg, seed, count, phase_dir, args.gallery, manifest, reuse_catalog_cutouts=True)

    crop_dir = output / "crops"
    crop_dir.mkdir(parents=True)
    rng = Random(seed)
    rows = []

    def append(image, sku, source, family, view, coverage=None):
        index = len(rows)
        if source == "gallery":
            path = f"crops/{index:06d}.png"
            image.save(output / path)
        else:
            path = f"crops/{index:06d}.jpg"
            image.thumbnail((512, 512), Image.Resampling.LANCZOS)
            image.save(output / path, quality=94, subsampling=0)
        rows.append({"path": path, "label": -1 if sku is None else labels[sku], "source": source,
                     "family": family, "view": view, "occlusion": coverage})

    donors = []
    for sku, matte, cutout in gallery_views(args.gallery, skus):
        append(matte, sku, "gallery", None, "gallery")
        if cutout is not None:
            alpha = cutout.getchannel("A")
            if alpha.getextrema()[0] < 128 and (edges := alpha.getbbox()):
                cutout = cutout.crop(edges)
                density = np.mean(np.asarray(cutout.getchannel("A")) >= 128)
                if density >= .55:
                    donors.append((cutout, density))
    if not donors:
        raise ValueError("No seen photographic alpha cutouts for augmentation")

    def add_scene(image, items, family, source):
        boxes = []
        for item in items:
            bbox, sku = item["bbox"], item["sku_id"]
            boxes.append(bbox)
            append(eh._crop(image, bbox, .08), sku, source, family, "clean")
            augmented, coverage = (occlude(image, bbox, donors, rng) if rng.random() < .65 else (image, None))
            jitter = detector_crop(augmented, bbox, rng.choice(("context", "context", "partial", "tight")), rng)
            append(jitter, sku, source, family, "jitter", coverage)
        if free := clutter_boxes(image, boxes):
            append(eh._crop(image, free[0], 0.), None, source, family, "clutter")

    for row in photos:
        add_scene(eh.read_scene(args.benchmark_root, row), row["items"], row["family_id"], "photoreal_train")
    for row in synthetic:
        path = eh._relative_path(phase_dir, row["image"])
        family = f"w4-phase3:{seed}:{path.stem}"
        with Image.open(path) as image:
            add_scene(image.convert("RGB"), row["items"], family, "phase3")
    metadata = {"skus": skus, "rows": rows, "manifest_sha256": eh.sha256_file(args.manifest),
                "phase3_metadata_sha256": eh.sha256_file(phase_meta), "teacher_revisions": {
                    key: MODELS[key] for key in ("so400m", "dinov2base")}}
    (output / "crops.json").write_text(json.dumps(metadata, separators=(",", ":")) + "\n")
    print(json.dumps({"crops": dict(Counter(row["source"] for row in rows)),
                      "occluded": sum(row["occlusion"] is not None for row in rows)}), flush=True)


@torch.inference_mode()
def features(bundle, rows, name, batch, device):
    model = load_backbone(name, CACHE / "models" / name, attention="sdpa").to(device).eval()
    side = BACKBONES[name][1]
    data = torch.utils.data.DataLoader(CropDataset(bundle, side, rows), batch_size=batch,
                                        num_workers=2, pin_memory=True)
    vectors = []
    for i, (images, _) in enumerate(data, start=1):
        vectors.append(F.normalize(model(images.to(device, non_blocking=True)).float(), dim=-1).cpu())
        if i % 25 == 0 or i == len(data):
            print(f"{name} frozen features {i}/{len(data)} batches", flush=True)
    return torch.cat(vectors)


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--benchmark-root", type=Path, default=eh.BENCHMARK_ROOT)
    parser.add_argument("--gallery", type=Path, default=eh.BENCHMARK_ROOT / "references")
    parser.add_argument("--bundle", type=Path, default=CACHE / "bundle")
    parser.add_argument("--batch", type=int, default=6)
    parser.add_argument("--crops-only", action="store_true")
    args = parser.parse_args(argv)
    args.manifest = eh.MANIFEST
    if not args.bundle.resolve().is_relative_to(CACHE):
        parser.error(f"Write the teacher bundle under {CACHE}")
    if args.batch < 1:
        parser.error("Batch size must be positive")
    bundle = args.bundle
    if not (bundle / "crops.json").exists():
        staging = bundle.with_name(bundle.name + ".staging")
        make_crops(args, staging)
        staging.rename(bundle)
    rows, _ = bundle_rows(bundle)
    if args.crops_only:
        return 0
    torch.set_num_threads(2)
    device = torch.device("cuda:0")
    keys = ("so400m", "dinov2base")
    for key in keys:
        path = bundle / f"{key}.npy"
        if not path.is_file():
            vector = features(bundle, rows, key, args.batch, device)
            with path.with_suffix(".part").open("wb") as handle:
                np.save(handle, vector.numpy(), allow_pickle=False)
            path.with_suffix(".part").replace(path)
            torch.cuda.empty_cache()
    combined = eh._normalize(np.concatenate([np.load(bundle / f"{key}.npy", allow_pickle=False) for key in keys], axis=1))
    if combined.shape != (len(rows), 1920) or not np.isfinite(combined).all():
        raise ValueError("Invalid precomputed teacher embeddings")
    with (bundle / "teacher.part").open("wb") as handle:
        np.save(handle, combined, allow_pickle=False)
    (bundle / "teacher.part").replace(bundle / "teacher.npy")
    (bundle / "teacher.json").write_text(json.dumps({"crops_sha256": eh.sha256_file(bundle / "crops.json"),
                                                    "teacher_sha256": eh.sha256_file(bundle / "teacher.npy")}) + "\n")
    print(f"Teacher matrix {combined.shape} cached at {bundle / 'teacher.npy'}", flush=True)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
