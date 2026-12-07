#!/usr/bin/env python3
"""Build the seed-42 Banana test set and benchmark the live V2 ONNX exports."""

from __future__ import annotations

import argparse
import errno
import hashlib
import json
import math
import os
import platform
import random
import shutil
import sys
import tempfile
import time
from collections import Counter, defaultdict
from pathlib import Path

import cv2
import matplotlib
import numpy as np
import onnxruntime as ort
from huggingface_hub import HfApi, snapshot_download
from PIL import Image

matplotlib.use("Agg")
import matplotlib.pyplot as plt
from matplotlib.ticker import PercentFormatter

ROOT = Path(__file__).resolve().parents[2]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))
from ml.autoresearch.synth_constants import LETTERBOX_FILL_RGB

CACHE = Path.home() / ".cache/taphoa-ml"
MODEL_REPO = "datamonsterr/taphoa-vn-recognition-models"
DETECTORS = ("D1_v2_yolo11n_nc1", "D2_v2_yolo11s_nc1", "D3_v2_rtdetr_l_nc1")
EMBEDDERS = (
    "E6_v2_convnext_tiny_gem",
    "E7_v2_siglip2_dora_balanced",
    "E8_v2_fast_vit_small",
    "E9_v2_distilled_student",
)
COHORTS = {"raw": 0, "phone_v1": 1, "phone_v2": 2}
SEED, THREADS, WARMUP, BLOCK = 42, 4, 3, 8
CONF, IOU, MAX_DET, CROP_PADDING = 0.25, 0.55, 64, 0.08
COMMON_DETECTOR, RETRIEVAL_PROPOSALS = DETECTORS[1], 12
CAVEAT = (
    "Gemini-generated scenes can omit, duplicate or distort prompted products and backgrounds. "
    "Ground labels are prompt metadata. Raw images and their phone variants are siblings, "
    "so 100 images represent 45 source scenes. This is a synthetic diagnostic without "
    "independent real-checkout or hand-labeled box/SKU ground truth."
)


def read_json(path):
    return json.loads(path.read_text(encoding="utf-8"))


def write_json(path, value):
    path.parent.mkdir(parents=True, exist_ok=True)
    with tempfile.NamedTemporaryFile(mode="w", encoding="utf-8", dir=path.parent, delete=False) as out:
        pending = Path(out.name)
        try:
            json.dump(value, out, indent=2, ensure_ascii=False, allow_nan=False)
            out.write("\n")
            out.close()
            pending.replace(path)
        finally:
            pending.unlink(missing_ok=True)


def sha256(path):
    with path.open("rb") as source:
        return hashlib.file_digest(source, "sha256").hexdigest()


def require(condition, message):
    if not condition:
        raise ValueError(message)


def safe_relative(value):
    path = Path(value)
    require(not path.is_absolute() and ".." not in path.parts, f"Expected relative path: {value}")
    return path


def describe_images(images):
    return {
        "images": len(images),
        "source_families": len({row["family_id"] for row in images}),
        "unique_prompt_skus": len({sku for row in images for sku in row["prompt_skus"]}),
        "prompt_items": sum(row["prompted_count"] for row in images),
        "by_augmentation": dict(Counter(row["augmentation"] for row in images)),
        "by_background": {
            background: dict(Counter(row["augmentation"] for row in images if row["background"] == background))
            for background in sorted({row["background"] for row in images})
        },
        "family_size_histogram": dict(sorted(Counter(Counter(row["family_id"] for row in images).values()).items())),
    }


def select_variants(families_by_background):
    """Balance final backgrounds and both variants, then maximize augmented family coverage."""
    rng = random.Random(SEED)
    backgrounds = sorted(families_by_background)
    larger_backgrounds = set(rng.sample(backgrounds, 100 % len(backgrounds)))
    targets = {
        background: 100 // len(backgrounds) + (background in larger_backgrounds) - len(families_by_background[background])
        for background in backgrounds
    }
    odd = [background for background in backgrounds if targets[background] % 2]
    v1_extras = set(rng.sample(odd, (len(odd) + 1) // 2))
    result = {}
    for background in backgrounds:
        families = sorted(families_by_background[background])
        rng.shuffle(families)
        aug_count = targets[background]
        doubles = aug_count - len(families)
        v1_count = aug_count // 2 + (background in v1_extras)
        require(0 <= doubles <= v1_count <= len(families), f"Infeasible augmentation balance for {background}")
        for index, family in enumerate(families):
            result[family] = (1, 2) if index < doubles else (1,) if index < v1_count else (2,)
    return result


def build_testset(source, target, skus):
    raw = source / "raw"
    aug = source / "augmented"
    raw_jpgs = {path.stem: path for path in raw.glob("*.jpg")}
    plan_data = read_json(source / "scene_plan.json")
    plan = {row["scene_id"]: row for row in plan_data["scenes"]}
    require(plan_data["seed"] == SEED and len(plan) == len(plan_data["scenes"]) == 45, "Expected 45 seed-42 planned scenes")
    require(set(raw_jpgs) == {path.stem for path in raw.glob("*.json")} == set(plan), "Raw images, sidecars, and scene plan differ")
    prompt_fields = ("scene_id", "skus", "background", "angle_deg", "lighting", "occlusion", "prompt_version")
    families_by_background = defaultdict(list)
    for family, planned in plan.items():
        metadata = read_json(raw / f"{family}.json")
        require(
            all(metadata[field] == planned[field] for field in prompt_fields) and metadata["ok"],
            f"Invalid canonical raw sidecar for {family}",
        )
        families_by_background[planned["background"]].append(family)
    require(len(families_by_background) == 6, "Expected six prompt backgrounds")
    require({sku for row in plan.values() for sku in row["skus"]} == set(skus), "Prompt SKU coverage differs from catalog")

    aug_rows = read_json(aug / "augmented_manifest.json")
    variants = {}
    for row in aug_rows:
        family, variant = row["scene_id"], row["variant"]
        name = f"{family}_phone_v{variant}.jpg"
        require(
            family in plan and variant in (1, 2) and Path(row["augmented_path"]).name == name
            and Path(row["source_path"]).name == raw_jpgs[family].name and row["ops"]["variant"] == variant,
            f"Invalid augmentation record: {name}",
        )
        variants[family, variant] = (aug / name, row["ops"])
    require(len(variants) == len(aug_rows) == 90, "Expected 90 distinct augmented records")
    require({path for path, _ in variants.values()} == set(aug.glob("*.jpg")), "Augmentation inventory differs from files")

    selected = select_variants(families_by_background)
    images, paths = [], []
    for family, raw_path in sorted(raw_jpgs.items()):
        prompt = plan[family]
        for variant in (0, *selected[family]):
            path, ops = variants[family, variant] if variant else (raw_path, None)
            with Image.open(path) as image:
                width, height = image.size
                require(image.format == "JPEG", f"Expected JPEG image: {path.name}")
                image.verify()
            paths.append(path)
            images.append({
                "image_id": path.stem,
                "file": f"images/{path.name}",
                "source_file": path.relative_to(source).as_posix(),
                "sha256": sha256(path),
                "bytes": path.stat().st_size,
                "width": width,
                "height": height,
                "family_id": family,
                "augmentation": f"phone_v{variant}" if variant else "raw",
                "augmentation_ops": ops,
                **{field: prompt[field] for field in prompt_fields[2:]},
                "prompt_skus": prompt["skus"],
                "prompted_count": len(prompt["skus"]),
            })

    counts = describe_images(images)
    require(counts["images"] == len({row["sha256"] for row in images}) == 100, "Expected 100 distinct image hashes")
    require(counts["by_augmentation"] == {"raw": 45, "phone_v1": 28, "phone_v2": 27}, "Unexpected cohort totals")
    require(counts["family_size_histogram"] == {2: 35, 3: 10}, "Unexpected sibling counts")
    require(all(sum(group.values()) in (16, 17) and abs(group["phone_v1"] - group["phone_v2"]) <= 1
                for group in counts["by_background"].values()), "Background or variant imbalance")

    manifest = {
        "schema_version": 1,
        "seed": SEED,
        "selection": "All 45 raws; seed-shuffled background quotas of 16/17 total and variant quotas within one locally; one or two phone variants per family.",
        "caveat": CAVEAT,
        "counts": counts,
        "images": images,
    }

    def verify(directory):
        image_dir = directory / "images"
        require({path.name for path in image_dir.iterdir()} == {path.name for path in paths}, "Test-set file inventory differs")
        for row in images:
            path = directory / row["file"]
            require(path.is_file() and path.stat().st_size == row["bytes"] and sha256(path) == row["sha256"],
                    f"Test-set image hash or size mismatch: {row['file']}")
        # JSON maps encode integer family sizes as strings.
        require(read_json(directory / "manifest.json") == json.loads(json.dumps(manifest)), "Existing test-set manifest differs")

    if not target.exists():
        target.parent.mkdir(parents=True, exist_ok=True)
        with tempfile.TemporaryDirectory(dir=target.parent) as temporary:
            staged = Path(temporary) / target.name
            (staged / "images").mkdir(parents=True)
            for path, row in zip(paths, images, strict=True):
                destination = staged / row["file"]
                try:
                    os.link(path, destination)
                except OSError as error:
                    if error.errno not in (errno.EXDEV, errno.EPERM, errno.EOPNOTSUPP):
                        raise
                    shutil.copyfile(path, destination)
            write_json(staged / "manifest.json", manifest)
            verify(staged)
            try:
                staged.rename(target)
            except OSError as error:
                if error.errno not in (errno.EEXIST, errno.ENOTEMPTY):
                    raise
                verify(target)
    else:
        verify(target)
    return manifest


def resolve_models(model_dir, revision):
    api = HfApi()
    commit = api.model_info(MODEL_REPO, revision=revision).sha
    files = set(api.list_repo_files(MODEL_REPO, revision=commit))
    paths = {run: f"experiments/{run}/{run}.onnx" for run in (*DETECTORS, *EMBEDDERS)}
    required = (*DETECTORS, *EMBEDDERS[:-1])
    require(all(paths[run] in files for run in required), "Live registry lacks a required exact ONNX export")
    selected = {run: path for run, path in paths.items() if path in files}
    patterns = [path for onnx in selected.values()
                for path in (onnx, str(Path(onnx).with_name("config.json")), str(Path(onnx).with_name("sha256.json")))
                if path in files]
    snapshot_download(MODEL_REPO, revision=commit, allow_patterns=patterns, local_dir=model_dir, max_workers=6)
    models = {}
    for run, relative in selected.items():
        path = model_dir / relative
        digest = sha256(path)
        checksums_path = path.with_name("sha256.json")
        if str(Path(relative).with_name("sha256.json")) in files:
            checksum = read_json(checksums_path)[path.name]
            require(checksum["sha256"] == digest and checksum["size_bytes"] == path.stat().st_size,
                    f"Model content differs from registry checksum: {run}")
        config_path = path.with_name("config.json")
        config = read_json(config_path) if str(Path(relative).with_name("config.json")) in files else {}
        models[run] = {
            "file": relative,
            "sha256": digest,
            "bytes": path.stat().st_size,
            "architecture": config.get("backbone", config.get("base_model")),
        }
    return commit, models, {run: "No exact ONNX export at this registry revision" for run in paths.keys() - selected.keys()}


def open_model(path, record):
    options = ort.SessionOptions()
    options.intra_op_num_threads = THREADS
    options.inter_op_num_threads = 1
    options.execution_mode = ort.ExecutionMode.ORT_SEQUENTIAL
    session = ort.InferenceSession(str(path), options, providers=["CPUExecutionProvider"])
    inputs, outputs = session.get_inputs(), session.get_outputs()
    require(len(inputs) == len(outputs) == 1 and inputs[0].type == outputs[0].type == "tensor(float)",
            f"Expected one FP32 image input and one FP32 output: {path.name}")
    require(len(inputs[0].shape) == 4 and inputs[0].shape[1] == 3
            and all(isinstance(side, int) for side in inputs[0].shape[2:]), f"Expected explicit NCHW image dimensions: {path.name}")
    metadata = session.get_modelmeta().custom_metadata_map
    record.update({
        "input": {"name": inputs[0].name, "shape": inputs[0].shape},
        "output": {"name": outputs[0].name, "shape": outputs[0].shape},
        "onnx_metadata": {field: metadata[field] for field in ("author", "version", "head", "task", "end2end") if field in metadata},
    })
    return session, inputs[0].name, inputs[0].shape


def image_rgb(path):
    with Image.open(path) as image:
        return image.convert("RGB")


def nms(boxes, scores):
    order = np.argsort(-scores, kind="stable")
    areas = np.prod(boxes[:, 2:] - boxes[:, :2], axis=1)
    kept = []
    while order.size and len(kept) < MAX_DET:
        first, order = order[0], order[1:]
        kept.append(first)
        intersection = np.minimum(boxes[first, 2:], boxes[order, 2:]) - np.maximum(boxes[first, :2], boxes[order, :2])
        shared = np.prod(np.maximum(intersection, 0), axis=1)
        order = order[shared / (areas[first] + areas[order] - shared) <= IOU]
    return kept


def detect(session, key, shape, image, rtdetr):
    start = time.perf_counter()
    iw, ih = image.size
    _, _, height, width = shape
    pixels = np.asarray(image)
    if rtdetr:
        pixels = cv2.resize(pixels, (width, height), interpolation=cv2.INTER_LINEAR)
    else:
        gain = min(width / iw, height / ih)
        w, h = round(iw * gain), round(ih * gain)
        left, top = (width - w) // 2, (height - h) // 2
        pixels = cv2.resize(pixels, (w, h), interpolation=cv2.INTER_LINEAR)
        pixels = cv2.copyMakeBorder(pixels, top, height - h - top, left, width - w - left,
                                    cv2.BORDER_CONSTANT, value=(114, 114, 114))
    image_tensor = np.ascontiguousarray(pixels.transpose(2, 0, 1)[None], dtype=np.float32) / 255
    forward = time.perf_counter()
    output = session.run(None, {key: image_tensor})[0]
    forward_ms = (time.perf_counter() - forward) * 1000
    require(output.shape[0] == 1 and output.ndim == 3 and np.isfinite(output).all(), "Invalid detector output")
    if rtdetr:
        # Ultralytics RTDETRDecoder export already selects top queries and emits probabilities.
        rows = output[0]
        require(rows.shape[1] == 6 and np.all(rows[:, 5] == 0)
                and np.all((rows[:, :5] >= 0) & (rows[:, :5] <= 1)), "Unexpected RT-DETR export layout")
    else:
        require(output.shape[1] == 5, "Unexpected YOLO11 raw output layout")
        rows = output[0].T
    rows = rows[rows[:, 4] > CONF]
    half = rows[:, 2:4] / 2
    boxes = np.concatenate([rows[:, :2] - half, rows[:, :2] + half], axis=1)
    if rtdetr:
        boxes *= (iw, ih, iw, ih)
    else:
        boxes = (boxes - (left, top, left, top)) / gain
    # YOLO NMS runs before clipping coordinates back to the original image.
    keep = np.arange(min(MAX_DET, len(boxes))) if rtdetr else nms(boxes, rows[:, 4])
    boxes = np.clip(boxes[keep], 0, (iw, ih, iw, ih))
    valid = np.all(boxes[:, 2:] > boxes[:, :2], axis=1)
    proposals = [
        {"bbox_xyxy": box.tolist(), "confidence": float(score)}
        for box, score in zip(boxes[valid], rows[keep, 4][valid], strict=True)
    ]
    return proposals, forward_ms, (time.perf_counter() - start) * 1000


def crop(image, bbox):
    x1, y1, x2, y2 = bbox
    dx, dy = (x2 - x1) * CROP_PADDING, (y2 - y1) * CROP_PADDING
    return image.crop((max(0, math.floor(x1 - dx)), max(0, math.floor(y1 - dy)),
                       min(image.width, math.ceil(x2 + dx)), min(image.height, math.ceil(y2 + dy))))


def unit_rows(matrix):
    norms = np.linalg.norm(matrix, axis=1, keepdims=True)
    require(np.isfinite(norms).all() and np.all(norms > 0), "Model produced invalid embedding norms")
    return matrix / norms


def crop_tensor(image, side, mean, std):
    scale = side / max(image.size)
    w, h = (max(1, round(side * scale)) for side in image.size)
    resized = image.resize((w, h), Image.Resampling.BICUBIC)
    canvas = Image.new("RGB", (side, side), tuple(round(float(channel) * 255) for channel in mean))
    canvas.paste(resized, ((side - w) // 2, (side - h) // 2))
    pixels = np.asarray(canvas, dtype=np.float32) / 255
    return ((pixels - mean) / std).transpose(2, 0, 1)


def embed(session, key, shape, images, mean, std):
    start = time.perf_counter()
    vectors, forward_ms = [], 0.0
    batch_size = shape[0] if isinstance(shape[0], int) else BLOCK
    for index in range(0, len(images), batch_size):
        batch = [crop_tensor(image, shape[2], mean, std) for image in images[index:index + batch_size]]
        live = len(batch)
        if isinstance(shape[0], int):
            batch.extend([batch[-1]] * (batch_size - live))
        tensor = np.ascontiguousarray(np.stack(batch), dtype=np.float32)
        forward = time.perf_counter()
        output = session.run(None, {key: tensor})[0]
        forward_ms += (time.perf_counter() - forward) * 1000
        require(output.ndim == 2 and output.shape[0] == len(batch), "Unexpected embedding output")
        vectors.append(output[:live])
    return unit_rows(np.concatenate(vectors)), forward_ms, (time.perf_counter() - start) * 1000


def gallery_inputs(gallery_root, skus, images):
    index = gallery_root / "references_index.json"
    by_sku = defaultdict(list)
    for reference in read_json(index)["references"]:
        by_sku[reference["sku_id"]].append(reference)
    require(set(by_sku) == set(skus), "Gallery SKU set differs from the catalog")

    family_prompts = {row["family_id"]: row["prompt_skus"] for row in images}
    gallery, reference_rows, overlap_skus = [], [], set()
    overlap_hashes = set()
    for sku in skus:
        refs = by_sku[sku][:4]
        real = [row for row in by_sku[sku] if row["source"] != "procedural_fallback"][:2]
        covered = {row["raw_path"] for row in real}
        for reference in refs:
            raw = gallery_root / safe_relative(reference["raw_path"])
            cutout = gallery_root / safe_relative(reference["cutout_path"])
            used = cutout if cutout.is_file() else raw
            with Image.open(used) as source:
                rgba = source.convert("RGBA")
            matte = Image.new("RGBA", rgba.size, (*LETTERBOX_FILL_RGB, 255))
            matte.alpha_composite(rgba)
            gallery.append(matte.convert("RGB"))
            reused = reference["raw_path"] in covered
            if reused:
                overlap_skus.add(sku)
                overlap_hashes.add(sha256(raw if raw.is_file() else cutout))
            reference_rows.append({
                "sku": sku,
                "file": used.relative_to(gallery_root).as_posix(),
                "sha256": sha256(used),
                "source": reference["source"],
                "source_reference_in_generation_recipe": reused,
            })
    test_hashes = {row["sha256"] for row in images}
    return gallery, {
        "name": gallery_root.name,
        "index_sha256": sha256(index),
        "method": "First four indexed views per SKU (cutout preferred; RGBA composited on RGB 240); mean of unit embeddings, normalized per SKU.",
        "sku_count": len(skus),
        "reference_count": len(reference_rows),
        "by_source": dict(Counter(row["source"] for row in reference_rows)),
        "source_overlap": {
            "shared_source_references": sum(row["source_reference_in_generation_recipe"] for row in reference_rows),
            "distinct_shared_source_file_hashes": len(overlap_hashes),
            "shared_source_skus": len(overlap_skus),
            "families_with_shared_source_sku": sum(bool(overlap_skus.intersection(prompt)) for prompt in family_prompts.values()),
            "exact_test_image_hash_matches": len(test_hashes.intersection(row["sha256"] for row in reference_rows)),
            "basis": "Reconstructed from the generation recipe: the same reference index supplied up to the first two non-procedural raw views per SKU to the scene collage. Gallery cutouts can derive from those same images. This measures source overlap, so the gallery is not an independent reference holdout.",
        },
        "references": reference_rows,
    }


def timing(values):
    return None if not values else {
        "samples": len(values),
        "mean_ms": float(np.mean(values)),
        "p50_ms": float(np.median(values)),
        "p95_ms": float(np.percentile(values, 95)),
    }


def detector_summary(rows):
    expected = sum(row["prompted_count"] for row in rows)
    actual = sum(row["detected_count"] for row in rows)
    errors = [row["count_error"] for row in rows]
    exact, over, under = (sum(test(error) for error in errors) for test in
                          (lambda n: n == 0, lambda n: n > 0, lambda n: n < 0))
    recovered = sum(min(row["prompted_count"], row["detected_count"]) for row in rows)
    return {
        "images": len(rows), "prompted_items": expected, "detections": actual,
        "exact_images": exact, "over_images": over, "under_images": under,
        "exact_rate": exact / len(rows), "over_rate": over / len(rows), "under_rate": under / len(rows),
        "missed_count": sum(max(0, -error) for error in errors),
        "extra_count": sum(max(0, error) for error in errors),
        "mean_count_error": (actual - expected) / len(rows),
        "mean_absolute_count_error": sum(map(abs, errors)) / len(rows),
        "count_recovery_capped": recovered / expected,
        "detected_to_prompted_ratio": actual / expected,
        "onnx_forward": timing([row["onnx_ms"] for row in rows]),
        "detector_pipeline": timing([row["detector_ms"] for row in rows]),
    }


def retrieval_summary(rows):
    proposals = [proposal for row in rows for proposal in row["retrieval"]]
    hits1, hits5 = (sum(row[key] for row in rows) for key in ("top1_hits", "top5_hits"))
    expected = sum(row["prompted_count"] for row in rows)
    crop_count = len(proposals)
    return {
        "images": len(rows), "images_with_crops": sum(bool(row["retrieval"]) for row in rows),
        "proposals": crop_count, "top1_hits": hits1, "top5_hits": hits5,
        "top1_scene_membership": hits1 / crop_count if crop_count else None,
        "top5_scene_membership": hits5 / crop_count if crop_count else None,
        "mean_top1_cosine": sum(row["cosine"] for row in proposals) / crop_count if crop_count else None,
        "mean_margin": sum(row["margin"] for row in proposals) / crop_count if crop_count else None,
        "unique_prompt_sku_recall_at_1": sum(row["unique_top1_prompt_hits"] for row in rows) / expected,
        "unique_prompt_sku_recall_at_5": sum(row["unique_top5_prompt_hits"] for row in rows) / expected,
        "embedding_onnx_per_image": timing([row["onnx_ms"] for row in rows if row["retrieval"]]),
        "embedding_pipeline_per_image": timing([row["embedding_ms"] for row in rows if row["retrieval"]]),
        "embedding_onnx_ms_per_crop": sum(row["onnx_ms"] for row in rows) / crop_count if crop_count else None,
    }


def slices(rows, summarize):
    groups = {"overall": summarize(rows)}
    for field in ("background", "augmentation"):
        values = defaultdict(list)
        for row in rows:
            values[row[field]].append(row)
        groups[f"by_{field}"] = {name: summarize(group) for name, group in sorted(values.items())}
    return groups


def image_key(row):
    return {key: row[key] for key in ("image_id", "family_id", "background", "augmentation", "prompted_count")}


def evaluate_detectors(model_dir, models, target, images):
    detectors = {}
    warm = image_rgb(target / images[0]["file"])
    for name in DETECTORS:
        record = models[name]
        session, key, shape = open_model(model_dir / record["file"], record)
        rtdetr = name == DETECTORS[2]
        require(shape[0] == 1, f"Expected fixed detector batch one: {name}")
        expected_head = "RTDETRDecoder" if rtdetr else "Detect"
        require(record["onnx_metadata"].get("head") == expected_head, f"Unexpected detector head: {name}")
        record["preprocess"] = "RGB [0,1], linear stretch" if rtdetr else "RGB [0,1], linear centered letterbox (114)"
        record["postprocess"] = (
            "Normalized cxcywh/score/class, scale to original image, decoder top queries, no NMS"
            if rtdetr else "Pixel cxcywh/score, reverse letterbox, class-agnostic NMS"
        )
        for _ in range(WARMUP):
            detect(session, key, shape, warm, rtdetr)
        rows = []
        for item in images:
            image = image_rgb(target / item["file"])
            proposals, onnx_ms, total_ms = detect(session, key, shape, image, rtdetr)
            rows.append({
                **image_key(item),
                "detected_count": len(proposals),
                "count_error": len(proposals) - item["prompted_count"],
                "proposals": proposals,
                "onnx_ms": onnx_ms,
                "detector_ms": total_ms,
            })
            if len(rows) % 25 == 0:
                print(f"{name}: {len(rows)}/100 scenes", flush=True)
        detectors[name] = {**slices(rows, detector_summary), "per_image": rows}
        del session
    return detectors


def rank_image(vectors, prototypes, skus, prompt):
    similarities = np.clip(np.einsum("nd,sd->ns", vectors, prototypes), -1, 1)
    top = np.argsort(-similarities, axis=1, kind="stable")[:, :5]
    output = []
    for scores, indices in zip(similarities, top, strict=True):
        ranks = [skus[index] for index in indices]
        cosine = float(scores[indices[0]])
        output.append({
            "top5_skus": ranks,
            "top5_cosines": scores[indices].tolist(),
            "top1_scene_hit": ranks[0] in prompt,
            "top5_scene_hit": not prompt.isdisjoint(ranks),
            "cosine": cosine,
            "margin": cosine - float(scores[indices[1]]),
        })
    return output


def evaluate_embedders(model_dir, models, target, images, detectors, gallery, gallery_info, skus):
    d2_rows = detectors[COMMON_DETECTOR]["per_image"]
    selected = [
        sorted(range(len(row["proposals"])), key=lambda i: -row["proposals"][i]["confidence"])[:RETRIEVAL_PROPOSALS]
        for row in d2_rows
    ]
    pairings, comparison = {}, {}
    refs_per_sku = Counter(row["sku"] for row in gallery_info["references"])
    boundaries = np.cumsum([refs_per_sku[sku] for sku in skus])[:-1]
    print(f"Common D2 retrieval: {sum(map(len, selected))} crops across 100 images, top {RETRIEVAL_PROPOSALS} by confidence", flush=True)
    for name in EMBEDDERS:
        if name not in models:
            continue
        record = models[name]
        session, key, shape = open_model(model_dir / record["file"], record)
        require(shape[2] == shape[3], f"Expected square embedding input: {name}")
        siglip = name == EMBEDDERS[1]
        mean = np.array((0.5, 0.5, 0.5) if siglip else (0.485, 0.456, 0.406), dtype=np.float32)
        std = np.array((0.5, 0.5, 0.5) if siglip else (0.229, 0.224, 0.225), dtype=np.float32)
        record["preprocess"] = {"resize": "RGB bicubic aspect fit, centered on mean RGB",
                                "mean": [round(float(x), 3) for x in mean],
                                "std": [round(float(x), 3) for x in std]}
        for _ in range(WARMUP):
            embed(session, key, shape, gallery[:BLOCK], mean, std)
        embeddings, _, _ = embed(session, key, shape, gallery, mean, std)
        prototypes = unit_rows(np.stack([np.mean(group, axis=0) for group in np.split(embeddings, boundaries)]))
        print(f"{name}: gallery embedded", flush=True)
        rows, fallback = [], []
        for item, detector_row, indices in zip(images, d2_rows, selected, strict=True):
            image = image_rgb(target / item["file"])
            prompt = set(item["prompt_skus"])
            retrieval, onnx_ms, embed_ms = [], 0.0, 0.0
            if indices:
                inputs = [crop(image, detector_row["proposals"][i]["bbox_xyxy"]) for i in indices]
                vectors, onnx_ms, embed_ms = embed(session, key, shape, inputs, mean, std)
                retrieval = rank_image(vectors, prototypes, skus, prompt)
            else:
                embed(session, key, shape, [image], mean, std)
                fallback.append(item["image_id"])
            hits1 = sum(row["top1_scene_hit"] for row in retrieval)
            hits5 = sum(row["top5_scene_hit"] for row in retrieval)
            rows.append({
                **image_key(item),
                "d2_proposal_indices": indices,
                "proposals": len(retrieval),
                "top1_hits": hits1,
                "top5_hits": hits5,
                "top1_scene_membership": hits1 / len(retrieval) if retrieval else None,
                "top5_scene_membership": hits5 / len(retrieval) if retrieval else None,
                "unique_top1_prompt_hits": len(prompt.intersection(row["top5_skus"][0] for row in retrieval)),
                "unique_top5_prompt_hits": len(prompt.intersection(sku for row in retrieval for sku in row["top5_skus"])),
                "mean_top1_cosine": sum(row["cosine"] for row in retrieval) / len(retrieval) if retrieval else None,
                "mean_margin": sum(row["margin"] for row in retrieval) / len(retrieval) if retrieval else None,
                "retrieval": retrieval,
                "onnx_ms": onnx_ms,
                "embedding_ms": embed_ms,
            })
            if len(rows) % 25 == 0:
                print(f"{name}: {len(rows)}/100 scenes on common D2 proposals", flush=True)
        summary = slices(rows, retrieval_summary)
        pairings[name] = {**summary, "per_image": rows}
        comparison[name] = {
            "common_detector": COMMON_DETECTOR,
            "images_evaluated": len(images),
            "unscored_full_frame_fallbacks": fallback,
            "common_proposal_results": summary,
        }
        del session
    return {COMMON_DETECTOR: pairings}, comparison


def render_chart(path, metrics):
    detections, pairs, embedders = (metrics[key] for key in ("detectors", "pairings", "embedders"))
    det_ids, emb_ids = list(detections), list(embedders)
    det_labels, emb_labels = ([name.split("_")[0] for name in names] for names in (det_ids, emb_ids))
    fig, axes = plt.subplots(2, 2, figsize=(12.5, 8.2), layout="constrained")
    fig.set_facecolor("#f6f8fb")
    fig.suptitle("Banana 100  |  V2 ONNX baseline", color="#16243a", fontsize=20, fontweight="bold")
    for ax in axes.flat:
        ax.set_facecolor("#f6f8fb")
        ax.spines[["top", "right", "left"]].set_visible(False)
        ax.spines["bottom"].set_color("#c5d0dd")
        ax.tick_params(length=0, labelcolor="#324761")

    ax = axes[0, 0]
    ax.set_title("Prompted item count", loc="left", fontweight="bold", pad=10)
    bottom = np.zeros(len(det_ids))
    for key, label, color in (("under_rate", "Under", "#c07d47"), ("exact_rate", "Exact", "#22777b"),
                              ("over_rate", "Over", "#94a8c4")):
        values = [detections[name]["overall"][key] for name in det_ids]
        bars = ax.bar(det_labels, values, bottom=bottom, width=0.57, label=label, color=color)
        ax.bar_label(bars, labels=[f"{value:.0%}" if value >= 0.045 else "" for value in values],
                     label_type="center", color="#ffffff" if key == "exact_rate" else "#172c44", fontsize=9)
        bottom += values
    ax.set(ylim=(0, 1.03), ylabel="Share of 100 images")
    ax.yaxis.set_major_formatter(PercentFormatter(1))
    ax.legend(ncol=3, loc="upper center", bbox_to_anchor=(0.5, -0.10), frameon=False)

    ax = axes[0, 1]
    ax.set_title("Scene-membership retrieval  |  Common D2 crops", loc="left", fontweight="bold", pad=10)
    for shift, key, label, color in ((-0.18, "top1_scene_membership", "Top-1", "#22777b"),
                                     (0.18, "top5_scene_membership", "Top-5", "#456d9b")):
        values = [pairs[COMMON_DETECTOR][name]["overall"][key] for name in emb_ids]
        bars = ax.bar(np.arange(len(emb_ids)) + shift, values, width=0.33, label=label, color=color)
        ax.bar_label(bars, labels=[f"{value:.1%}" for value in values], padding=3, color="#324761", fontsize=9)
    ax.set_xticks(range(len(emb_labels)), emb_labels)
    ax.set(ylim=(0, 1.12), ylabel="Membership per scored crop")
    ax.yaxis.set_major_formatter(PercentFormatter(1))
    ax.legend(ncol=2, loc="upper center", bbox_to_anchor=(0.5, -0.10), frameon=False)

    ax = axes[1, 0]
    ax.set_title("Common D2 crops  |  Top-1 by augmentation", loc="left", fontweight="bold", pad=10)
    colors = ("#456d9b", "#22777b", "#c07d47", "#9a617c")
    for index, name in enumerate(emb_ids):
        cohort = embedders[name]["common_proposal_results"]["by_augmentation"]
        values = [cohort[group]["top1_scene_membership"] for group in COHORTS]
        ax.plot(("Raw", "Phone v1", "Phone v2"), values, color=colors[index], marker="o", label=emb_labels[index])
    ax.set(ylim=(0, 1.04), ylabel="Top-1 membership")
    ax.yaxis.set_major_formatter(PercentFormatter(1))
    ax.grid(axis="y", color="#d9e2ed")
    ax.set_axisbelow(True)
    ax.legend(frameon=False, loc="lower right", ncol=2)

    ax = axes[1, 1]
    ax.set_title("CPU ONNX forward time  |  4 threads", loc="left", fontweight="bold", pad=10)
    det_ms = [detections[name]["overall"]["onnx_forward"]["mean_ms"] for name in det_ids]
    emb_ms = [embedders[name]["common_proposal_results"]["overall"]["embedding_onnx_ms_per_crop"] for name in emb_ids]
    positions = range(len(det_ms) + len(emb_ms))
    bars = ax.barh(positions, det_ms + emb_ms, color=["#456d9b"] * len(det_ms) + ["#22777b"] * len(emb_ms))
    ax.set_yticks(positions, [f"{label} / image" for label in det_labels] + [f"{label} / crop" for label in emb_labels])
    ax.invert_yaxis()
    ax.set(xlabel="Mean milliseconds", xlim=(0, max(det_ms + emb_ms) * 1.24))
    ax.bar_label(bars, fmt="%.1f", padding=4, color="#324761")
    fig.supxlabel("Top 12 D2 proposals/image  •  zero-box frames unscored  •  45 sibling families  •  gallery source overlap",
                  fontsize=9, color="#324761")
    path.parent.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(dir=path.parent) as directory:
        output = Path(directory) / path.name
        fig.savefig(output, dpi=180, format="png")
        output.replace(path)
    plt.close(fig)


def cpu_identity():
    cpuinfo = Path("/proc/cpuinfo")
    if cpuinfo.is_file():
        for line in cpuinfo.read_text(encoding="utf-8").splitlines():
            key, _, value = line.partition(":")
            if key.strip() == "model name":
                return value.strip()
    return platform.processor() or platform.machine()


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--source", type=Path, default=CACHE / "banana_gemini_v3")
    parser.add_argument("--testset", type=Path, help="Defaults to SOURCE/banana_testset_100")
    parser.add_argument("--gallery", type=Path, default=CACHE / "references_100_v2")
    parser.add_argument("--model-cache", type=Path, default=Path("/tmp/taphoa_banana_models"))
    parser.add_argument("--revision", help="Pin an HF registry revision; defaults to live HEAD")
    parser.add_argument("--detector-checkpoint", type=Path, help="Optional JSON copy of detector results before retrieval")
    parser.add_argument("--metrics", type=Path, default=ROOT / "ml/reports/metrics/banana_baseline_100_metrics.json")
    parser.add_argument("--chart", type=Path, default=ROOT / "ml/reports/charts/banana_synth/banana_baseline_100.png")
    parser.add_argument("--build-only", action="store_true", help="Build and re-verify the portable test set without model downloads")
    args = parser.parse_args()
    cv2.setNumThreads(1)

    catalog = ROOT / "ml/data/catalog_100_vn_skus.json"
    skus = sorted(row["id"] for row in read_json(catalog)["skus"])
    require(len(skus) == len(set(skus)) == 100, "Expected exactly 100 unique catalog SKUs")
    target = args.testset or args.source / "banana_testset_100"
    manifest = build_testset(args.source, target, skus)
    images = manifest["images"]
    print(f"Verified test set: {manifest['counts']}", flush=True)
    if args.build_only:
        return

    revision, models, excluded = resolve_models(args.model_cache, args.revision)
    print(f"HF revision {revision}: {', '.join(models)}; excluded: {excluded}", flush=True)
    gallery, gallery_info = gallery_inputs(args.gallery, skus, images)
    detectors = evaluate_detectors(args.model_cache, models, target, images)
    if args.detector_checkpoint:
        write_json(args.detector_checkpoint, {"revision": revision, "manifest_sha256": sha256(target / "manifest.json"),
                                              "detectors": detectors})
    for name, data in detectors.items():
        result = data["overall"]
        print(f"{name}: {result['detections']} proposals for {result['prompted_items']} prompt items; "
              f"{result['exact_images']} exact / {result['over_images']} over / {result['under_images']} under", flush=True)
    pairings, comparison = evaluate_embedders(args.model_cache, models, target, images, detectors, gallery, gallery_info, skus)
    metrics = {
        "schema_version": 1,
        "testset": {"seed": SEED, "manifest_sha256": sha256(target / "manifest.json"), **manifest["counts"]},
        "catalog_sha256": sha256(catalog),
        "caveat": CAVEAT,
        "model_registry": {"repo": MODEL_REPO, "revision": revision, "evaluated": models, "excluded": excluded},
        "gallery": gallery_info,
        "method": {
            "backgrounds": "Prompt categories; rendered material can drift (e.g. banana_006 and banana_036).",
            "detectors": {"confidence_min_exclusive": CONF, "yolo_nms_iou": IOU, "maximum_detections": MAX_DET,
                          "prompt_dependent_filtering": False,
                          "count_recovery": "Sum of min(detections, prompted count) divided by summed prompt count; localization is unknown."},
            "retrieval": {
                "crop_padding_each_edge": CROP_PADDING, "gallery_skus_ranked_per_crop": len(skus),
                "definition": "Top-k hit if any ranked SKU appears in the prompt. Similarity and margin are top-1 cosine and top-1 minus top-2 cosine. Proposals are not assigned to individual products.",
                "aggregation": "Micro over proposals for Top-k, cosine and margin; zero-proposal images retain an empty row and contribute to unique-prompt-SKU recall.",
                "common_detector": COMMON_DETECTOR, "proposals_per_image_cap": RETRIEVAL_PROPOSALS,
                "comparability": "Identical D2 proposals for each embedder: confidence-ranked top 12 per image, all when at most 12. Selection uses no recognition results or prompts. D2 detector counts retain all proposals.",
                "fallback": "If D2 gives zero proposals for an image, run the full frame once per embedder to verify execution; exclude that frame embedding from retrieval metrics.",
            },
        },
        "runtime": {
            "processor": cpu_identity(), "cpu_affinity": sorted(os.sched_getaffinity(0)) if hasattr(os, "sched_getaffinity") else None,
            "provider": "CPUExecutionProvider", "ort_version": ort.__version__, "opencv_version": cv2.__version__,
            "python_version": platform.python_version(), "numpy_version": np.__version__,
            "ort_intra_op_threads": THREADS, "ort_inter_op_threads": 1, "opencv_threads": cv2.getNumThreads(),
            "ort_execution_mode": "sequential", "warmup_calls_per_model": WARMUP, "dynamic_embedding_batch_limit": BLOCK,
            "scope": "Forward timing covers session.run only. Detector pipeline adds transform and decoding, excluding JPEG I/O. Embedder pipeline covers individual crop transforms, ONNX calls, and normalization, excluding JPEG I/O, crop extraction, gallery building and ranking.",
        },
        "detectors": detectors,
        "embedders": comparison,
        "pairings": pairings,
    }
    render_chart(args.chart, metrics)
    write_json(args.metrics, metrics)
    print("Wrote baseline metrics and chart", flush=True)


if __name__ == "__main__":
    main()
