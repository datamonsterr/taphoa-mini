#!/usr/bin/env python3
"""Build a seen-only hybrid dataset, train one iteration, and measure it."""

from __future__ import annotations

import argparse
import json
import random
import shutil
import subprocess
import sys
from itertools import cycle, islice
from pathlib import Path

import yaml
from PIL import Image

if __package__ in (None, ""):
    sys.path.insert(0, str(Path(__file__).resolve().parents[2]))

from ml.autoresearch.eval_harness import load_split, sha256_file, verify_integrity
from ml.autoresearch.hard_negative_curriculum import (
    BACKGROUND_SKU,
    background_push_loss,
    detector_crop,
    seen_confusion_pairs,
)

HERE = Path(__file__).resolve().parent
REPO = HERE.parents[1]
CACHE = Path.home() / ".cache" / "taphoa-ml"
MODEL_REPO = "datamonsterr/taphoa-vn-recognition-models"
HELD_OUT_SPLITS = ("val_dev", "locked_test", "unseen_index_test")
# V3 checkpoints were fit on Banana families that belong to val_dev, locked_test
# and unseen_index_test, so they must never seed an autoresearch model.
LEAKY_CHECKPOINTS = (
    "D1_v3_yolo11n_photoreal",
    "D2_v3_yolo11s_photoreal",
    "E10_v3_siglip2_b16_224_photoreal",
    "E11_v3_siglip2_b16_384_photoreal",
)
# eval_harness._enroll composites reference cutouts on this colour before it
# letterboxes them with the embedder mean (128 for SigLIP2), as it does for
# scene crops. Training reference crops use the same two steps.
GALLERY_BACKGROUND = (240, 240, 240, 255)
CROP_MODES = ("tight", "partial", "context")


def assert_no_eval_leakage(manifest: dict, family_ids) -> None:
    """Fail when any training family belongs to an evaluation split."""
    held_out = {
        family
        for split in HELD_OUT_SPLITS
        for family in manifest["splits"][split]["family_ids"]
    }
    leaked = sorted(set(family_ids) & held_out)
    if leaked:
        raise AssertionError(f"Evaluation families in training data: {leaked}")


def resolve_weights(spec: str) -> str:
    """Return a local checkpoint for `hf:<path in MODEL_REPO>`, a path, or a hub name."""
    if any(name in spec for name in LEAKY_CHECKPOINTS):
        raise AssertionError(f"Checkpoint was trained on evaluation families: {spec}")
    if spec.startswith("hf:"):
        from huggingface_hub import hf_hub_download

        return hf_hub_download(MODEL_REPO, spec[3:], repo_type="model")
    return spec


def path_under(root: Path, relative: str) -> Path:
    path = root / relative
    if not path.resolve().is_relative_to(root.resolve()):
        raise ValueError(f"Path escapes {root}: {relative}")
    return path


def filter_references(source: Path, destination: Path | None, seen: set[str]) -> dict:
    index = json.loads((source / "references_index.json").read_text())
    skus = {sku["id"]: sku for sku in index["skus"] if sku["id"] in seen}
    if skus.keys() != seen:
        raise ValueError("Reference index is missing seen SKU metadata")
    references = [ref for ref in index["references"] if ref["sku_id"] in seen]
    if {ref["sku_id"] for ref in references} != seen:
        raise ValueError("Every seen SKU needs at least one synthesis reference")

    for ref in references:
        for field, kind in (("raw_path", "raw"), ("cutout_path", "cutouts")):
            relative = Path(ref[field])
            sku_directory = (kind, ref["sku_id"])
            if relative.parts[:2] != sku_directory:
                raise ValueError(
                    f"Reference does not belong to {ref['sku_id']}: {relative}"
                )
            source_path = path_under(source, str(relative)).resolve(strict=True)
            if not source_path.is_relative_to(source.resolve().joinpath(*sku_directory)):
                raise ValueError(f"Reference does not belong to {ref['sku_id']}: {relative}")
            if destination is None:
                continue
            destination_path = path_under(destination, str(relative))
            destination_path.parent.mkdir(parents=True, exist_ok=True)
            if not destination_path.is_symlink():
                destination_path.symlink_to(source_path)
    if destination is not None:
        filtered = {"skus": list(skus.values()), "references": references}
        (destination / "references_index.json").write_text(
            json.dumps(filtered, ensure_ascii=False)
        )
    return skus


def source_sample(
    rows: list[dict], size: int, group: str, rng: random.Random
) -> list[dict]:
    """Sample without replacement, taking one row per group before filling the rest."""
    indices = rng.sample(range(len(rows)), len(rows))
    first_by_group = {}
    for index in indices:
        first_by_group.setdefault(rows[index][group], index)
    first = list(first_by_group.values())
    first_set = set(first)
    return [
        rows[index]
        for index in (first + [i for i in indices if i not in first_set])[:size]
    ]


def write_yolo_label(items: list[dict], size: tuple[int, int], path: Path) -> None:
    width, height = size
    lines = []
    for item in items:
        x1, y1, x2, y2 = item["bbox"]
        box = ((x1 + x2) / (2 * width), (y1 + y2) / (2 * height), (x2 - x1) / width, (y2 - y1) / height)
        lines.append("0 " + " ".join(f"{v:.8f}" for v in box))
    path.write_text("\n".join(lines) + "\n")


def link_scene(root: Path, split: str, name: str, image: Path, label: Path) -> None:
    (root / "images" / split / f"{name}{image.suffix}").symlink_to(image.resolve())
    (root / "labels" / split / f"{name}.txt").symlink_to(label.resolve())


def add_scene_crops(
    image: Image.Image,
    items: list[dict],
    source: str,
    scene_number: int,
    family: str,
    skus: dict,
    dataset: Path,
    pad: float,
    *,
    jitter: tuple[random.Random, list[float]] | None = None,
) -> list[dict]:
    width, height = image.size
    rows = []
    for item_number, item in enumerate(items):
        sku = item["sku_id"]
        if sku not in skus:
            raise ValueError(f"Training family {family} contains a non-seen SKU: {sku}")
        x1, y1, x2, y2 = item["bbox"]
        if not (0 <= x1 < x2 <= width and 0 <= y1 < y2 <= height):
            raise ValueError(f"Invalid training box in {family}: {item['bbox']}")
        dx, dy = pad * (x2 - x1), pad * (y2 - y1)
        crop_box = (
            max(0, x1 - dx),
            max(0, y1 - dy),
            min(width, x2 + dx),
            min(height, y2 + dy),
        )
        rel = f"crops/{source}_{scene_number:05d}_{item_number:02d}.jpg"
        if jitter is None:
            crop = image.crop(crop_box)
        else:
            rng, weights = jitter
            mode = rng.choices(CROP_MODES, weights=weights)[0]
            crop = detector_crop(image, item["bbox"], mode, rng)
        crop.save(dataset / rel, quality=95)
        rows.append(
            {
                "sku_id": sku,
                "lookalike_group": skus[sku].get("lookalike_group", ""),
                "family_id": family,
                "source": source,
                "weight": 1.0,
                "rel_path": rel,
            }
        )
    return rows


def add_reference_crops(refs: Path, skus: dict, dataset: Path) -> list[dict]:
    """Add each seen SKU's gallery views, composited exactly like eval enrollment."""
    index = json.loads((refs / "references_index.json").read_text())
    by_sku: dict[str, list[dict]] = {sku: [] for sku in sorted(skus)}
    for ref in index["references"]:
        if ref["sku_id"] in by_sku:
            by_sku[ref["sku_id"]].append(ref)
    rows = []
    for sku, references in by_sku.items():
        references.sort(key=lambda ref: ref["source"] == "procedural_fallback")
        count = 0
        for ref in references:
            path = path_under(refs, ref["cutout_path"])
            if not path.is_file():
                path = path_under(refs, ref["raw_path"])
            if not path.is_file():
                continue
            with Image.open(path) as image:
                canvas = Image.new("RGBA", image.size, GALLERY_BACKGROUND)
                canvas.alpha_composite(image.convert("RGBA"))
            rel = f"crops/reference_{len(rows):05d}.png"
            canvas.convert("RGB").save(dataset / rel)
            rows.append(
                {
                    "sku_id": sku,
                    "lookalike_group": skus[sku].get("lookalike_group", ""),
                    "family_id": f"reference:{sku}",
                    "source": "reference",
                    "weight": 1.0,
                    "rel_path": rel,
                }
            )
            count += 1
            if count == 4:
                break
    return rows


def legacy_scenes(
    synth: dict, seed: int, refs: Path, synthetic: Path, num_standard: int, num_val: int
) -> list[dict]:
    total = num_standard + num_val + 1  # The synthesizer also requires a test fold.
    command = [
        sys.executable,
        str(REPO / "ml/scripts/synthesize_dataset.py"),
        "--references-dir",
        str(refs),
        "--output-dir",
        str(synthetic),
        "--num-scenes",
        str(total),
        "--train-ratio",
        str(num_standard / total),
        "--val-ratio",
        str(num_val / total),
        "--seed",
        str(seed),
        "--class-agnostic",
    ]
    for key in (
        "min_items",
        "max_items",
        "img_width",
        "img_height",
        "max_iou",
        "lookalike_prob",
    ):
        command.extend([f"--{key.replace('_', '-')}", str(synth[key])])
    if synth.get("background_dir"):
        bg = Path(synth["background_dir"]).expanduser().resolve(strict=True)
        command.extend(["--bg-dir", str(bg)])
    subprocess.run(command, cwd=REPO, check=True)

    metadata = json.loads((synthetic / "metadata.json").read_text())
    if (
        metadata["split_counts"]["train"] != num_standard
        or metadata["split_counts"]["val"] != num_val
    ):
        raise ValueError(
            "Synthetic compositor did not produce every requested train and validation scene"
        )

    scenes = []
    for number, scene in enumerate(metadata["scenes"]):
        split = scene["split"]
        if split not in ("train", "val"):
            continue
        items = []
        for item in scene["items"]:
            x, y, width, height = item["bbox_xywh"]
            items.append({"sku_id": item["sku_id"], "bbox": (x, y, x + width, y + height)})
        scenes.append({
            "number": number, "split": split, "family_id": scene["scene_id"], "items": items,
            "image": f"yolo/{scene['image_rel']}", "labels": f"yolo/{scene['label_rel']}",
        })
    return scenes


def prepare_hybrid_dataset(
    root: Path, gallery: Path, manifest: dict, config: dict, work_dir: Path
) -> tuple[Path, list[dict]]:
    synth = config["synthesis"]
    seed = config["seed"]
    curriculum = config.get("hard_negatives", {})
    generator = synth.get("generator", "legacy")
    if generator not in ("legacy", "phase3"):
        raise ValueError("synthesis.generator must be legacy or phase3")
    phase3 = generator == "phase3"
    fraction = float(synth["photoreal_fraction"])
    if phase3:
        if not 0 <= fraction <= 0.20:
            raise ValueError("Phase 3 photoreal_fraction must be between 0 and 0.20")
        if config["detector"].get("select_on_val_dev"):
            raise ValueError("Phase 3 detector selection requires synthetic validation scenes")
        if synth.get("background_dir"):
            directory = Path(synth["background_dir"]).expanduser().resolve(strict=True)
            benchmark = root.resolve()
            if directory.is_relative_to(benchmark) or any(
                path.resolve().is_relative_to(benchmark) for path in directory.iterdir()
            ):
                raise ValueError("Backgrounds must be outside the benchmark")
    else:
        if not 0.10 <= fraction <= 0.15:
            raise ValueError("photoreal_fraction must be between 0.10 and 0.15")
        if not 1 <= synth["min_items"] <= synth["max_items"] <= 5:
            raise ValueError("Synthetic basket sizes must be in 1..5")
    crop_pad = float(synth["crop_padding"])
    if not 0 <= crop_pad <= 1:
        raise ValueError("crop_padding must be between 0 and 1")
    seen = set(manifest["seen_skus"])
    if seen.intersection(manifest["unseen_skus"]):
        raise ValueError("Seen and unseen SKU sets overlap")

    if curriculum and (config["detector"].get("select_on_val_dev") or synth.get("background_dir")):
        raise ValueError("Hard-negative curriculum requires synthetic validation and procedural backgrounds")
    pairs = seen_confusion_pairs(curriculum.get("confusion_pairs", []), seen)
    jitter = None
    if weights := curriculum.get("crop_weights"):
        if set(weights) != set(CROP_MODES) or any(not 0 <= value <= 1 for value in weights.values()) or not sum(weights.values()):
            raise ValueError("Crop weights must cover tight, partial, and context modes")
        jitter = random.Random(seed + 1), [weights[mode] for mode in CROP_MODES]

    photos = []
    if fraction:
        assert_no_eval_leakage(manifest, manifest["splits"]["photoreal_train"]["family_ids"])
        photos = load_split(root, manifest, "photoreal_train")
        for scene in photos:
            if not scene["items"]:
                raise ValueError(f"Empty training scene: {scene['scene_id']}")
            image = path_under(root, scene["image_path"])
            if sha256_file(image) != scene["image_sha256"]:
                raise ValueError(f"Photoreal training image SHA-256 mismatch: {image}")

    num_val = int(synth["synthetic_validation_scenes"])
    if num_val < 1:
        raise ValueError("synthetic_validation_scenes must be positive")
    synthetic = work_dir / "synthetic"
    rng = random.Random(seed)
    if phase3:
        total = synth.get("training_scenes")
        if type(total) is not int or total < 1:
            raise ValueError("Phase 3 training_scenes must be a positive integer")
        num_photos = round(total * fraction)
        if fraction and not num_photos:
            raise ValueError("Phase 3 training_scenes is too small for the requested photoreal fraction")
        num_cutpaste = total - num_photos
    else:
        num_photos = len(photos)
        num_cutpaste = round(num_photos / fraction) - num_photos

    hard_fraction = curriculum.get("scene_fraction", 0)
    empty_fraction = curriculum.get("empty_fraction", 0)
    if not (0 <= hard_fraction < 1 and 0 <= empty_fraction < 1):
        raise ValueError("Hard and empty scene fractions must be in [0, 1)")
    num_hard = round(num_cutpaste * hard_fraction)
    num_empty = round(num_hard * empty_fraction)
    num_standard = num_cutpaste - num_hard
    if phase3:
        from ml.autoresearch.synth_scene_generator import generate_scenes

        skus = filter_references(gallery, None, seen)
        scenes = generate_scenes(synth, seed, num_standard, synthetic, gallery, manifest,
                                 reuse_catalog_cutouts=True) if num_standard else []
        # Use the same independent validation draw when ablations change train counts.
        validation = generate_scenes(synth, seed + 1, num_val, synthetic / "validation",
                                     gallery, manifest, reuse_catalog_cutouts=True)
        if len(scenes) != num_standard or len(validation) != num_val:
            raise ValueError("Phase 3 compositor did not produce every requested scene")
        for number, scene in enumerate(scenes + validation):
            is_train = number < num_standard
            scene.update(number=number, split="train" if is_train else "val",
                         family_id=f"phase3:{seed if is_train else seed + 1}:{Path(scene['image']).stem}")
            if not is_train:
                for field in ("image", "labels"):
                    scene[field] = f"validation/{scene[field]}"
        scenes += validation
    else:
        refs = work_dir / "seen_references"
        skus = filter_references(gallery, refs, seen)
        scenes = legacy_scenes(synth, seed, refs, synthetic, num_standard, num_val)

    assert_no_eval_leakage(manifest, (scene["family_id"] for scene in scenes))
    dataset = work_dir / "hybrid"
    for split in ("train", "val"):
        for kind in ("images", "labels"):
            (dataset / kind / split).mkdir(parents=True)
    (dataset / "crops").mkdir()
    (dataset / "photo_labels").mkdir()
    synth_crops = []
    for scene in scenes:
        number, split, items = scene["number"], scene["split"], scene["items"]
        if not items or any(item["sku_id"] not in seen for item in items):
            raise ValueError(f"Empty or unseen-SKU synthetic scene: {scene['family_id']}")
        image_path = path_under(synthetic, scene["image"])
        label_path = path_under(synthetic, scene["labels"])
        link_scene(dataset, split, f"cutpaste_{number:05d}", image_path, label_path)
        if split == "train":
            with Image.open(image_path) as image:
                synth_crops.extend(
                    add_scene_crops(
                        image.convert("RGB"),
                        items,
                        "cutpaste",
                        number,
                        scene["family_id"],
                        skus,
                        dataset,
                        crop_pad,
                        jitter=jitter,
                    )
                )

    backgrounds = []
    if num_hard:
        from ml.autoresearch.synth_scene_generator import generate

        hard_root = work_dir / "hard_scenes"
        split_path = work_dir / "synthesis_split.json"
        split_path.write_text(json.dumps({key: manifest[key] for key in ("seen_skus", "unseen_skus")}))
        hard_config = work_dir / "hard_scenes.yaml"
        scene_options = {
            **curriculum.get("scene_options", {}),
            "img_width": synth["img_width"],
            "img_height": synth["img_height"],
            "references_dir": str(gallery.resolve()),
            "split_manifest": str(split_path.resolve()),
            "background_dir": None,
            "background_cache_dir": str(work_dir / "textures"),
            "min_items": 3,
            "max_items": 6,
            "empty_scenes": num_empty,
            "confusion_pairs": [list(pair) for pair in pairs],
        }
        hard_config.write_text(yaml.safe_dump({"synthesis": scene_options}))
        scenes = generate(hard_config, seed + 2, num_hard, hard_root, reuse_catalog_cutouts=True)
        for number, scene in enumerate(scenes):
            name = f"hard_{number:05d}"
            image_path = hard_root / scene["image"]
            link_scene(dataset, "train", name, image_path, hard_root / scene["labels"])
            with Image.open(image_path) as source:
                image = source.convert("RGB")
                if scene["items"]:
                    synth_crops.extend(add_scene_crops(
                        image, scene["items"], "hard", number, name, skus, dataset, crop_pad,
                        jitter=jitter,
                    ))
                else:
                    box = scene["distractors"][0]["bbox"]
                    rel = f"crops/{name}_background.jpg"
                    detector_crop(image, box, "context", random.Random(seed + number)).save(dataset / rel, quality=92)
                    backgrounds.append({
                        "sku_id": BACKGROUND_SKU,
                        "rel_path": rel,
                        "family_id": name,
                        "source": "synthetic_background",
                    })

    if phase3 and photos:
        photos = source_sample(photos, min(len(photos), num_photos), "family_id", rng)
    photo_crops = []
    for number, scene in enumerate(photos):
        name = f"photoreal_{number:05d}"
        image_path = path_under(root, scene["image_path"])
        label_path = dataset / "photo_labels" / f"{name}.txt"
        with Image.open(image_path) as image:
            photo_crops.extend(
                add_scene_crops(
                    image.convert("RGB"),
                    scene["items"],
                    "photoreal",
                    number,
                    scene["family_id"],
                    skus,
                    dataset,
                    crop_pad,
                    jitter=jitter,
                )
            )
            size = image.size
        write_yolo_label(scene["items"], size, label_path)
        link_scene(dataset, "train", name, image_path, label_path)
    # Repeat clean scene entries to reach the requested ratio at scale. Their
    # source families and files stay fixed, and YOLO augments each draw online.
    for number in range(len(photos), num_photos):
        original = f"photoreal_{number % len(photos):05d}"
        image_path = path_under(root, photos[number % len(photos)]["image_path"])
        link_scene(dataset, "train", f"photoreal_{number:05d}", image_path,
                   dataset / "photo_labels" / f"{original}.txt")

    if config["detector"].get("select_on_val_dev"):
        # val_dev boxes only pick the detector checkpoint; no gradient sees them.
        for kind in ("images", "labels"):
            shutil.rmtree(dataset / kind / "val")
            (dataset / kind / "val").mkdir()
        for number, scene in enumerate(load_split(root, manifest, "val_dev")):
            name = f"valdev_{number:05d}"
            image_path = path_under(root, scene["image_path"])
            label_path = dataset / "photo_labels" / f"{name}.txt"
            with Image.open(image_path) as image:
                size = image.size
            write_yolo_label(scene["items"], size, label_path)
            link_scene(dataset, "val", name, image_path, label_path)

    reference_crops = (
        add_reference_crops(gallery, skus, dataset) if synth.get("reference_crops") else []
    )
    if phase3:
        num_synth_crops = len(synth_crops)
        num_photo_crops = round((num_synth_crops + len(reference_crops)) * fraction / (1 - fraction))
        photo_order = source_sample(photo_crops, len(photo_crops), "family_id", rng)
        embed_rows = reference_crops + synth_crops + list(islice(cycle(photo_order), num_photo_crops))
    else:
        num_synth_crops = min(
            len(synth_crops),
            round(len(photo_crops) / fraction) - len(photo_crops) - len(reference_crops),
        )
        num_photo_crops = min(
            len(photo_crops),
            round((num_synth_crops + len(reference_crops)) * fraction / (1 - fraction)),
        )
        embed_rows = reference_crops + source_sample(synth_crops, num_synth_crops, "sku_id", rng)
        embed_rows += source_sample(photo_crops, num_photo_crops, "family_id", rng)
    assert_no_eval_leakage(manifest, {row["family_id"] for row in embed_rows})
    scene_fraction = num_photos / (num_cutpaste + num_photos)
    crop_fraction = num_photo_crops / len(embed_rows)
    if not phase3 and not (0.10 <= scene_fraction <= 0.15 and 0.10 <= crop_fraction <= 0.15):
        raise ValueError(
            "Hybrid scene or crop split could not satisfy the 10–15% photoreal fraction"
        )

    embed_rows.extend(backgrounds)
    if pairs:
        available = {row["sku_id"] for row in embed_rows}
        seen_confusion_pairs(pairs, available)
    (dataset / "detector.yaml").write_text(
        yaml.safe_dump(
            {
                "path": str(dataset),
                "train": "images/train",
                "val": "images/val",
                "names": {0: "product"},
            }
        )
    )
    (dataset / "embedder_train.jsonl").write_text(
        "".join(json.dumps(row) + "\n" for row in embed_rows)
    )
    mix = {
        "seed": seed,
        "cutpaste_scenes": num_cutpaste,
        "photoreal_scenes": num_photos,
        "synthetic_validation_scenes": num_val,
        "photoreal_scene_fraction": scene_fraction,
        "reference_crops": len(reference_crops),
        "cutpaste_crops": num_synth_crops,
        "photoreal_crops": num_photo_crops,
        "photoreal_crop_fraction": crop_fraction,
    }
    if phase3:
        mix.update(generator=generator, unique_photoreal_scenes=len(photos),
                   unique_photoreal_crops=len({row["rel_path"] for row in embed_rows
                                               if row["source"] == "photoreal"}))
    if curriculum:
        mix.update(
            hard_scenes=num_hard,
            background_scenes=num_empty,
            hard_product_crops=sum(row["source"] == "hard" for row in embed_rows),
            background_crops=len(backgrounds),
            confusion_pairs=len(pairs),
        )
    (dataset / "training_mix.json").write_text(json.dumps(mix, indent=2) + "\n")
    print(json.dumps(mix), flush=True)
    return dataset, embed_rows


def train_detector(
    dataset: Path, work_dir: Path, config: dict, cuda: bool, seed: int
) -> Path:
    """Fine-tune a clean warm start with the V3 recipe and export raw ONNX."""
    from ultralytics import YOLO

    model = YOLO(resolve_weights(config["model"]))
    result = model.train(
        data=str(dataset / "detector.yaml"),
        epochs=config["epochs"],
        imgsz=config["imgsz"],
        batch=config["batch"],
        seed=seed,
        deterministic=False,
        device=0 if cuda else "cpu",
        project=str(work_dir),
        name="detector_training",
        exist_ok=True,
        workers=config["workers"],
        verbose=False,
        plots=False,
        **config.get("train_args", {}),
    )
    checkpoint = Path(result.save_dir) / "weights" / "best.pt"
    exported = YOLO(str(checkpoint)).export(
        format="onnx",
        imgsz=config["imgsz"],
        opset=17,
        dynamic=False,
        nms=False,
        simplify=False,
        device="cpu",
    )
    detector = work_dir / "detector.onnx"
    shutil.move(exported, detector)
    return detector


def build_embedder(config: dict, device):
    from ml.train.run_v3_embedder import build_siglip2_v3_model

    backbone = config["backbone"]
    if backbone == "convnext_tiny.fb_in22k_ft_in1k":
        from ml.train.run_v2_embedder import ConvNeXtTinyGeMEmbedder

        if config["side"] != 224:
            raise ValueError("ConvNeXt-Tiny expects 224 px crops")
        model = ConvNeXtTinyGeMEmbedder().to(device)
        return model, [
            {"params": model.backbone.parameters(), "lr": config["block_lr"]},
            {"params": [*model.gem.parameters(), *model.head.parameters()], "lr": config["head_lr"]},
        ], model.head[-1].out_features

    if any(name in backbone for name in LEAKY_CHECKPOINTS):
        raise AssertionError(f"Backbone was trained on evaluation families: {backbone}")
    if backbone not in {
        "google/siglip2-base-patch16-224",
        "google/siglip2-base-patch16-256",
        "google/siglip2-base-patch16-384",
        "google/siglip2-so400m-patch14-384",
    }:
        raise ValueError(f"Unsupported public embedder backbone: {backbone}")
    side = int(backbone.rsplit("-", 1)[-1])
    if config["side"] != side:
        raise ValueError(f"{backbone} expects {side} px crops")
    model, param_groups, _ = build_siglip2_v3_model(
        model_name=backbone,
        lora_r=config["lora_rank"],
        lora_alpha=config["lora_alpha"],
        unfreeze_last2=config["unfreeze_last2"],
        lora_lr=config["lora_lr"],
        head_lr=config["head_lr"],
        block_lr=config["block_lr"],
        device=device,
        gradient_checkpointing=config.get("gradient_checkpointing", False),
    )
    return model, param_groups, model.vision_model.config.hidden_size


def embedder_preprocessing(config: dict) -> dict:
    from ml.train.common import IMAGENET_MEAN, IMAGENET_STD, SIGLIP2_MEAN, SIGLIP2_STD

    imagenet = config.get("backbone") == "convnext_tiny.fb_in22k_ft_in1k"
    return {
        "embedder_size": config["side"],
        "embedder_mean": list(IMAGENET_MEAN if imagenet else SIGLIP2_MEAN),
        "embedder_std": list(IMAGENET_STD if imagenet else SIGLIP2_STD),
        "embedder_letterbox": True,
    }


def export_iteration_embedder(model, rows, work_dir, config, dim):
    from ml.train.run_v3_embedder import Siglip2VisionWrapper, export_embedder_onnx_and_verify

    prep = embedder_preprocessing(config)
    if isinstance(model, Siglip2VisionWrapper):
        model = Siglip2VisionWrapper(model.vision_model.merge_and_unload())
    parity_images = []
    for row in rows[:16]:
        with Image.open(row["_abs_path"]) as image:
            parity_images.append(image.convert("RGB"))
    output = work_dir / "embedder.onnx"
    parity = export_embedder_onnx_and_verify(
        model, output, parity_images, prep["embedder_size"],
        tuple(prep["embedder_mean"]), tuple(prep["embedder_std"]), prep["embedder_letterbox"],
        expected_dim=dim,
    )
    (work_dir / "onnx_parity.json").write_text(json.dumps(parity, indent=2) + "\n")
    if not parity["parity_gate_passed"]:
        raise RuntimeError(f"Embedder ONNX parity failed: {parity}")
    (work_dir / "embedding_config.json").write_text(json.dumps(prep, indent=2) + "\n")
    return output


def train_embedder(
    dataset: Path, rows: list[dict], work_dir: Path, config: dict, cuda: bool, seed: int,
    *, curriculum: dict | None = None,
) -> Path:
    """Train a public backbone with Sub-Center ArcFace and optional pair loss."""
    import math

    import torch
    import torch.nn.functional as F
    from pytorch_metric_learning import losses, miners
    from torch.utils.data import DataLoader

    from ml.train.run_v3_embedder import (
        BrandFamilyPKSampler,
        LabelSmoothedSubCenterArcFaceLoss,
        ModelEMA,
        V3PhotorealBridgeDataset,
        set_seed,
    )

    set_seed(seed)
    device = torch.device("cuda" if cuda else "cpu")
    model, param_groups, dim = build_embedder(config, device)
    ema = ModelEMA(model, decay=config["ema_decay"])

    curriculum = curriculum or {}
    product_rows = [row for row in rows if row["sku_id"] != BACKGROUND_SKU]
    background_rows = [row for row in rows if row["sku_id"] == BACKGROUND_SKU]
    product_skus = {row["sku_id"] for row in product_rows}
    sku_to_label = {sku: label for label, sku in enumerate(sorted(product_skus))}
    if len(sku_to_label) < 2:
        raise ValueError(
            "Metric learning requires crop samples for at least two seen SKUs"
        )
    background_count = curriculum.get("background_per_batch", 0)
    background_weight = curriculum.get("background_push_weight", 0)
    background_margin = curriculum.get("background_cosine_margin", .4)
    if background_count and not (background_weight > 0 and -1 <= background_margin <= 1):
        raise ValueError("Background sampling needs a positive loss weight and a valid cosine margin")
    rows = [row | {"_abs_path": str(dataset / row["rel_path"])} for row in product_rows + background_rows]
    prep = embedder_preprocessing(config)
    images = V3PhotorealBridgeDataset(
        rows, sku_to_label | {BACKGROUND_SKU: -1}, prep["embedder_size"], tuple(prep["embedder_mean"]),
        tuple(prep["embedder_std"]), prep["embedder_letterbox"],
    )
    sampler = BrandFamilyPKSampler(
        product_rows,
        p_classes=min(config["classes_per_batch"], len(sku_to_label)),
        k_instances=config["instances_per_class"],
        batches_per_epoch=config["batches_per_epoch"],
        seed=seed,
        reference_views=config.get("reference_views", 0),
        background_indices=list(range(len(product_rows), len(rows))),
        background_per_batch=background_count,
    )
    sampler.update_confused_pairs(seen_confusion_pairs(curriculum.get("confusion_pairs", []), product_skus))
    batches = DataLoader(
        images,
        batch_sampler=sampler,
        num_workers=config["workers"],
        pin_memory=cuda,
        persistent_workers=config["workers"] > 0,
    )

    arcface = LabelSmoothedSubCenterArcFaceLoss(
        len(sku_to_label), dim, sub_centers=3, margin_deg=20.0, scale=32.0,
        label_smoothing=config["label_smoothing"],
    ).to(device)
    ms_loss = losses.MultiSimilarityLoss(alpha=2.0, beta=50.0, base=0.5).to(device)
    ms_miner = miners.MultiSimilarityMiner(epsilon=0.15)
    ms_weight = config.get("multi_similarity_weight", 0.0)
    supcon_weight = config.get("supcon_weight", 0.0)
    supcon = losses.SupConLoss(temperature=0.1).to(device)
    optimizer = torch.optim.AdamW(
        [*param_groups, {"params": arcface.parameters(), "lr": 1e-3}], weight_decay=1e-2
    )
    total_steps = config["epochs"] * config["batches_per_epoch"]
    warmup_steps = max(1, int(0.10 * total_steps))

    def lr_lambda(step: int) -> float:
        if step < warmup_steps:
            return (step + 1) / warmup_steps
        progress = (step - warmup_steps) / max(1, total_steps - warmup_steps)
        return 0.05 + 0.95 * 0.5 * (1.0 + math.cos(math.pi * progress))

    scheduler = torch.optim.lr_scheduler.LambdaLR(optimizer, lr_lambda)
    amp_type = (
        torch.bfloat16 if cuda and torch.cuda.is_bf16_supported(including_emulation=False) else torch.float16
    )
    scaler = torch.amp.GradScaler("cuda", enabled=cuda and amp_type == torch.float16)

    checkpoint_epochs = set(config.get("checkpoint_epochs", []))
    for epoch in range(1, config["epochs"] + 1):
        model.train()
        total_loss = 0.0
        total_background_loss = 0.0
        for pixels, labels in batches:
            pixels = pixels.to(device, non_blocking=cuda)
            labels = labels.to(device, non_blocking=cuda)
            optimizer.zero_grad(set_to_none=True)
            with torch.amp.autocast("cuda", enabled=cuda, dtype=amp_type):
                features = model(pixels)
            embeddings = F.normalize(features.float(), dim=-1)
            push = 0.0
            if background_count:
                products, backgrounds = embeddings[:-background_count], embeddings[-background_count:]
                push = background_weight * background_push_loss(backgrounds, products, background_margin)
                embeddings, labels = products, labels[:-background_count]
            loss = arcface(embeddings, labels) + push
            if ms_weight:
                loss = loss + ms_weight * ms_loss(
                    embeddings, labels, ms_miner(embeddings, labels)
                )
            if supcon_weight:
                loss = loss + supcon_weight * supcon(embeddings, labels)
            scaler.scale(loss).backward()
            scaler.unscale_(optimizer)
            torch.nn.utils.clip_grad_norm_(model.parameters(), 1.0)
            scaler.step(optimizer)
            scaler.update()
            scheduler.step()
            ema.update(model)
            total_loss += loss.item()
            if background_count:
                total_background_loss += push.item()
        background_summary = (
            f", weighted background loss {total_background_loss / len(batches):.4f}"
            if background_count else ""
        )
        print(
            f"Embedder epoch {epoch} mean loss {total_loss / len(batches):.4f}{background_summary}",
            flush=True,
        )
        if epoch in checkpoint_epochs:
            # Rebuild the public backbone and load these EMA weights over its trainable parameters.
            torch.save(
                {"epoch": epoch, "config": config, "ema": ema.shadow},
                work_dir / f"checkpoint_epoch_{epoch:02d}.pt",
            )

    ema.copy_to(model)
    return export_iteration_embedder(model.eval(), rows, work_dir, config, dim)


def shrink_for_smoke(config: dict) -> None:
    """Cut training to a few steps so the pipeline can be checked end to end."""
    config["detector"]["epochs"] = 1
    config["detector"].setdefault("train_args", {})["close_mosaic"] = 0
    config["embedder"]["epochs"] = 1
    config["embedder"]["batches_per_epoch"] = 3
    config["embedder"]["classes_per_batch"] = 4  # Fits a 6 GB GPU.


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--backend", choices=("colab", "local"), default="colab")
    parser.add_argument(
        "--track",
        choices=("detector", "embedder", "both", "postprocess"),
        default="both",
    )
    parser.add_argument(
        "--work-dir", required=True, type=Path, help="New directory for this iteration"
    )
    parser.add_argument(
        "--manifest", default=HERE / "benchmark_manifest.json", type=Path
    )
    parser.add_argument(
        "--benchmark-root", default=CACHE / "autoresearch_benchmark", type=Path
    )
    parser.add_argument(
        "--gallery", type=Path, help="Reference root with references_index.json"
    )
    parser.add_argument("--synth-config", default=HERE / "synth_config.yaml", type=Path)
    parser.add_argument("--inference-config", type=Path)
    parser.add_argument(
        "--detector",
        type=Path,
        help="Existing detector ONNX for embedder or postprocess track",
    )
    parser.add_argument(
        "--embedder",
        type=Path,
        help="Existing embedder ONNX for detector or postprocess track",
    )
    parser.add_argument(
        "--prepare-only",
        action="store_true",
        help="Build the hybrid data and stop before training",
    )
    parser.add_argument(
        "--skip-eval",
        action="store_true",
        help="Stop after exporting ONNX; evaluate later with the postprocess track",
    )
    parser.add_argument(
        "--smoke", action="store_true", help="Train for a few steps to check the pipeline"
    )
    args = parser.parse_args()

    manifest = verify_integrity(
        manifest_path=args.manifest, benchmark_root=args.benchmark_root
    )
    gallery = args.gallery
    if gallery is None:
        gallery = args.benchmark_root / "references"
        if not gallery.is_dir():
            gallery = CACHE / "references_100_v2"
    work_dir = args.work_dir.resolve()
    detector, embedder = args.detector, args.embedder
    train_det = args.track in ("detector", "both")
    train_emb = args.track in ("embedder", "both")

    if args.prepare_only and args.track == "postprocess":
        parser.error("--prepare-only requires a training track")
    if args.skip_eval and args.track == "postprocess":
        parser.error("--skip-eval requires a training track")
    if not (args.prepare_only or args.skip_eval):
        for flag, train, artifact in (
            ("--detector", train_det, detector),
            ("--embedder", train_emb, embedder),
        ):
            if not train and (artifact is None or not artifact.is_file()):
                parser.error(
                    f"{flag} must supply an existing ONNX for the {args.track} track"
                )

    cuda = False
    if args.track != "postprocess" and not args.prepare_only:
        import torch

        cuda = torch.cuda.is_available()
        if args.backend == "colab" and not cuda:
            parser.error(
                "--backend colab requires a CUDA-enabled runtime; select a Colab GPU or use --backend local"
            )

    work_dir.mkdir(parents=True, exist_ok=False)
    if args.track != "postprocess":
        config = yaml.safe_load(args.synth_config.read_text())
        if args.smoke:
            shrink_for_smoke(config)
        (work_dir / "synth_config.yaml").write_text(yaml.safe_dump(config, sort_keys=False))
        dataset, rows = prepare_hybrid_dataset(
            args.benchmark_root, gallery, manifest, config, work_dir
        )
        if args.prepare_only:
            return 0
        if train_det:
            detector = train_detector(
                dataset, work_dir, config["detector"], cuda, config["seed"]
            )
        if train_emb:
            embedder = train_embedder(
                dataset, rows, work_dir, config["embedder"], cuda, config["seed"],
                curriculum=config.get("hard_negatives"),
            )
        if args.skip_eval:
            return 0

    command = [
        sys.executable,
        str(HERE / "eval_harness.py"),
        "--detector",
        str(detector),
        "--embedder",
        str(embedder),
        "--gallery",
        str(gallery),
        "--manifest",
        str(args.manifest),
        "--benchmark-root",
        str(args.benchmark_root),
        "--include-index-test",
        "--output",
        str(work_dir / "metrics.json"),
    ]
    inference_config = args.inference_config or (work_dir / "embedding_config.json" if train_emb else None)
    if inference_config:
        command.extend(["--config", str(inference_config)])
    return subprocess.run(command, check=False).returncode


if __name__ == "__main__":
    raise SystemExit(main())
