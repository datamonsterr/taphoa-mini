"""Build the distillation view set and cache SO400M-384 teacher embeddings (issue #502, W1).

Views come only from training data: Gallery v3 references of the 85 *seen* SKUs, the W2 detector
corpus (Phase-3 cut-paste scenes + the 35 ``photoreal_train`` families), background windows of
those scenes, and external generic product photos (``world_vn_filtered``). No ``val_dev``,
``locked_test`` or ``unseen_index_test`` scene and no unseen-SKU reference is read.

    PY=~/.cache/taphoa-ml/venv-gpu-cu126/bin/python
    $PY ml/edge/kd_data.py views --out /media/storage/cache/taphoa-ml/edge_w1/kd
    $PY ml/edge/kd_data.py teacher --out /media/storage/cache/taphoa-ml/edge_w1/kd   # CUDA ORT
"""

from __future__ import annotations

import argparse
import json
import random
import sys
from pathlib import Path

import numpy as np
from PIL import Image, ImageEnhance, ImageFilter

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "ml" / "autoresearch"))
import eval_harness as eh

CACHE = Path("/media/storage/cache/taphoa-ml")
CORPUS = CACHE / "opus_w2_detector_scale" / "corpus"
GALLERY_V3 = Path.home() / ".cache" / "taphoa-ml" / "references_100_v3"
WORLD = Path.home() / ".cache" / "taphoa-ml" / "world_vn_filtered"
TEACHER = CACHE / "colab_so400m_384_arcface" / "export_ep8_ema" / "embedder.onnx"
ORT_GPU = CACHE / "ort-gpu-cu12"
MAX_SIDE = 448


def _photometric(image: Image.Image, rng: random.Random) -> Image.Image:
    for enhancer in (ImageEnhance.Brightness, ImageEnhance.Contrast, ImageEnhance.Color):
        image = enhancer(image).enhance(rng.uniform(0.75, 1.25))
    if rng.random() < 0.25:
        image = image.rotate(rng.uniform(-10, 10), Image.Resampling.BILINEAR, expand=True, fillcolor=(128, 128, 128))
    if rng.random() < 0.2:
        image = image.filter(ImageFilter.GaussianBlur(rng.uniform(0.5, 1.6)))
    if rng.random() < 0.3:
        scale = rng.uniform(0.3, 0.7)
        small = image.resize((max(8, round(image.width * scale)), max(8, round(image.height * scale))))
        image = small.resize(image.size, Image.Resampling.BILINEAR)
    return image


def _jitter(box, width, height, rng: random.Random, sigma: float) -> list[float]:
    x1, y1, x2, y2 = box
    w, h = x2 - x1, y2 - y1
    x1 += rng.gauss(0, sigma) * w
    x2 += rng.gauss(0, sigma) * w
    y1 += rng.gauss(0, sigma) * h
    y2 += rng.gauss(0, sigma) * h
    x1, x2 = sorted((max(0, x1), min(width, x2)))
    y1, y2 = sorted((max(0, y1), min(height, y2)))
    return [x1, y1, max(x2, x1 + 8), max(y2, y1 + 8)]


def _yolo_boxes(label: Path, width: int, height: int) -> list[list[float]]:
    boxes = []
    for line in label.read_text().split("\n"):
        if line.strip():
            _, cx, cy, w, h = map(float, line.split())
            boxes.append([(cx - w / 2) * width, (cy - h / 2) * height, (cx + w / 2) * width, (cy + h / 2) * height])
    return boxes


def _iou_any(box, boxes) -> float:
    if not boxes:
        return 0.0
    return float(eh._iou_matrix(np.asarray([box]), np.asarray(boxes)).max())


def _composite(path: Path, color) -> Image.Image:
    with Image.open(path) as image:
        bg = Image.new("RGBA", image.size, (*color, 255))
        bg.alpha_composite(image.convert("RGBA"))
        return bg.convert("RGB")


def _gallery_rows(skus: set[str]) -> list[dict]:
    index = json.loads((GALLERY_V3 / "references_index.json").read_text())
    rows = []
    for row in index["references"]:
        if row["sku_id"] not in skus:
            continue
        path = GALLERY_V3 / row["cutout_path"]
        rows.append({"path": path if path.is_file() else GALLERY_V3 / row["raw_path"], "sku": row["sku_id"]})
    return rows


def build_views(out: Path, seed: int, scene_jitter: int, bg_windows: int, gallery_views: int) -> None:
    rng = random.Random(seed)
    manifest = json.loads(eh.MANIFEST.read_text())
    seen = set(manifest["seen_skus"])
    views_dir = out / "views"
    views_dir.mkdir(parents=True, exist_ok=True)
    rows: list[dict] = []

    def save(image: Image.Image, source: str, sku: str | None, group: str) -> None:
        image = image.convert("RGB")
        if max(image.size) > MAX_SIDE:
            image.thumbnail((MAX_SIDE, MAX_SIDE), Image.Resampling.BICUBIC)
        name = f"{len(rows):06d}.jpg"
        image.save(views_dir / name, quality=95)
        rows.append({"path": f"views/{name}", "source": source, "sku": sku, "group": group})

    # 1. Gallery v3 seen-SKU references: canonical enrollment view + augmented composites.
    for row in _gallery_rows(seen):
        save(_composite(row["path"], (240, 240, 240)), "gallery_canonical", row["sku"], row["sku"])
        for _ in range(gallery_views):
            color = tuple(rng.randint(60, 250) for _ in range(3))
            image = _composite(row["path"], color)
            w, h = image.size
            image = image.crop(_jitter([0, 0, w, h], w, h, rng, 0.04))
            save(_photometric(image, rng), "gallery_aug", row["sku"], row["sku"])

    # 2. W2 corpus GT crops (cut-paste + photoreal_train), one clean + one augmented each.
    hybrid = CORPUS / "hybrid"
    for line in (hybrid / "embedder_train.jsonl").read_text().splitlines():
        row = json.loads(line)
        if row["sku_id"] not in seen:
            continue
        with Image.open(hybrid / row["rel_path"]) as image:
            image = image.convert("RGB")
        save(image, f"corpus_{row['source']}", row["sku_id"], row["sku_id"])
        save(_photometric(image, rng), f"corpus_{row['source']}_aug", row["sku_id"], row["sku_id"])

    # 3. Detector-like noisy boxes and background windows on corpus training scenes.
    scenes = sorted((hybrid / "images" / "train").glob("*"))
    rng.shuffle(scenes)
    jitter_left, bg_left = scene_jitter, bg_windows
    for scene_path in scenes:
        if jitter_left <= 0 and bg_left <= 0:
            break
        label = hybrid / "labels" / "train" / (scene_path.stem + ".txt")
        with Image.open(scene_path) as image:
            scene = image.convert("RGB")
        boxes = _yolo_boxes(label, *scene.size) if label.is_file() else []
        for box in boxes[:2]:
            if jitter_left > 0:
                save(_photometric(scene.crop(_jitter(box, *scene.size, rng, 0.08)), rng), "scene_jitter", None, "scene")
                jitter_left -= 1
        if bg_left > 0:
            for _ in range(10):
                w = rng.uniform(0.1, 0.35) * scene.width
                h = rng.uniform(0.15, 0.45) * scene.height
                x, y = rng.uniform(0, scene.width - w), rng.uniform(0, scene.height - h)
                window = [x, y, x + w, y + h]
                if _iou_any(window, boxes) < 0.05:
                    save(scene.crop(window), "background", None, "background")
                    bg_left -= 1
                    break

    # 4. External generic product photos (no tap hoa eval images), whole-image crops.
    for line in (WORLD / "manifest.jsonl").read_text().splitlines():
        row = json.loads(line)
        if row["has_bbox"]:
            continue
        with Image.open(WORLD / row["rel_path"]) as image:
            image = image.convert("RGB")
        save(image if rng.random() < 0.5 else _photometric(image, rng), f"world_{row['source']}", None, "world")

    (out / "views.jsonl").write_text("".join(json.dumps(r) + "\n" for r in rows))
    counts: dict[str, int] = {}
    for row in rows:
        counts[row["source"]] = counts.get(row["source"], 0) + 1
    print(json.dumps({"views": len(rows), "by_source": counts}, indent=1))


def build_extra_views(out: Path, seed: int, sku110k: int) -> None:
    """Real retail crops (RPC checkout top-down scenes, SKU110K shelves) from world_vn_filtered boxes."""
    rng = random.Random(seed + 1)
    views_dir = out / "views_extra"
    views_dir.mkdir(parents=True, exist_ok=True)
    rows: list[dict] = []
    shelf_left = sku110k
    for line in (WORLD / "manifest.jsonl").read_text().splitlines():
        row = json.loads(line)
        if not row["has_bbox"]:
            continue
        with Image.open(WORLD / row["rel_path"]) as image:
            scene = image.convert("RGB")
        boxes = _yolo_boxes(WORLD / row["label_path"], *scene.size)
        if row["source"] == "sku110k_shelves":
            boxes = [b for b in boxes if min(b[2] - b[0], b[3] - b[1]) >= 48]
            rng.shuffle(boxes)
            boxes = boxes[: min(5, shelf_left)]
            shelf_left -= len(boxes)
        for box in boxes:
            crop = scene.crop(_jitter(box, *scene.size, rng, 0.05))
            if rng.random() < 0.5:
                crop = _photometric(crop, rng)
            if max(crop.size) > MAX_SIDE:
                crop.thumbnail((MAX_SIDE, MAX_SIDE), Image.Resampling.BICUBIC)
            name = f"{len(rows):06d}.jpg"
            crop.save(views_dir / name, quality=95)
            rows.append({"path": f"views_extra/{name}", "source": f"real_{row['source']}", "sku": None, "group": "real"})
    (out / "views_extra.jsonl").write_text("".join(json.dumps(r) + "\n" for r in rows))
    print(json.dumps({"extra_views": len(rows)}))


def teacher(out: Path, batch: int, views: str = "views.jsonl", target_name: str = "teacher_so400m.npy") -> None:
    sys.path.insert(0, str(ORT_GPU))
    import onnxruntime as ort

    rows = [json.loads(line) for line in (out / views).read_text().splitlines()]
    options = ort.SessionOptions()
    providers = [("CUDAExecutionProvider", {"gpu_mem_limit": str(4 * 2**30), "use_tf32": "0"}), "CPUExecutionProvider"]
    session = ort.InferenceSession(str(TEACHER), options, providers=providers)
    assert session.get_providers()[0] == "CUDAExecutionProvider", session.get_providers()
    cfg = dict(eh.DEFAULT_CONFIG, embedder_size=384, embedder_batch=batch)
    target = out / target_name
    vectors = np.lib.format.open_memmap(target, mode="w+", dtype=np.float16, shape=(len(rows), 1152))
    for start in range(0, len(rows), 256):
        chunk = rows[start:start + 256]
        images = [Image.open(out / row["path"]).convert("RGB") for row in chunk]
        embedded, _ = eh._embed(session, images, cfg)
        vectors[start:start + len(chunk)] = embedded.astype(np.float16)
        print(f"teacher {start + len(chunk)}/{len(rows)}", flush=True)
    vectors.flush()


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("command", choices=("views", "teacher", "views-extra", "teacher-extra"))
    parser.add_argument("--out", type=Path, default=CACHE / "edge_w1" / "kd")
    parser.add_argument("--seed", type=int, default=502)
    parser.add_argument("--scene-jitter", type=int, default=4000)
    parser.add_argument("--bg-windows", type=int, default=1500)
    parser.add_argument("--gallery-views", type=int, default=12)
    parser.add_argument("--batch", type=int, default=8)
    parser.add_argument("--sku110k", type=int, default=1500)
    args = parser.parse_args()
    if args.command == "views":
        build_views(args.out, args.seed, args.scene_jitter, args.bg_windows, args.gallery_views)
    elif args.command == "views-extra":
        build_extra_views(args.out, args.seed, args.sku110k)
    elif args.command == "teacher-extra":
        teacher(args.out, args.batch, "views_extra.jsonl", "teacher_so400m_extra.npy")
    else:
        teacher(args.out, args.batch)


if __name__ == "__main__":
    main()
