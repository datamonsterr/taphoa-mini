"""Prepare verified W3 COCO data, train RF-DETR, and export a CPU-verified detector."""

import argparse
import json
import math
import random
import shutil
from pathlib import Path
from tempfile import TemporaryDirectory

from PIL import Image

from ml.autoresearch import eval_harness as eh

CACHE = Path("/media/storage/cache/taphoa-ml")
SOURCE = CACHE / "opus_w3_detr_pretrained"
ARTIFACTS = CACHE / "pretrained_detectors/D6_rfdetr_retail_agnostic"
CAPS = (0.20, 0.30, 0.40, 0.50, 0.60)
SPLITS = ("train", "valid", "test")
PROTECTED_SPLITS = tuple(name for name in eh.SPLITS if name != "photoreal_train")
STAGE_B_EPOCHS = (2, 2, 2, 3, 3)


def split_pool(rows: list, seed: int, holdout: int | None = None) -> dict:
    ordered = list(rows)
    random.Random(seed).shuffle(ordered)
    count = max(1, round(len(ordered) * 0.05)) if holdout is None else holdout
    if count < 1 or 2 * count >= len(ordered):
        raise ValueError("Need nonempty train, valid, and test partitions")
    return {
        "train": ordered[2 * count :],
        "valid": ordered[:count],
        "test": ordered[count : 2 * count],
    }


def write_coco(
    root: Path, splits: dict, protected: set[str], *, link_from: Path | None = None
) -> dict:
    """Copy verified W3 scene bytes and project modal xyxy boxes to COCO xywh."""
    if set(splits) != set(SPLITS) or any(not splits[name] for name in SPLITS):
        raise ValueError("Expected three nonempty COCO splits")
    seen = set()
    documents = {}
    files = {}
    for name in SPLITS:
        images, annotations, files[name] = [], [], []
        for image_id, (path, boxes, _) in enumerate(splits[name], start=1):
            digest = eh.sha256_file(path)
            if digest in protected:
                raise ValueError(
                    f"Training data contains a protected benchmark image: {path}"
                )
            if digest in seen:
                raise ValueError(
                    f"Duplicate image within or across COCO splits: {path}"
                )
            seen.add(digest)
            with Image.open(path) as image:
                width, height = image.size
            file_name = f"{digest}{path.suffix.lower()}"
            files[name].append((path, file_name))
            images.append(
                {
                    "id": image_id,
                    "file_name": file_name,
                    "width": width,
                    "height": height,
                }
            )
            for x1, y1, x2, y2 in boxes:
                if not (0 <= x1 < x2 <= width and 0 <= y1 < y2 <= height):
                    raise ValueError(
                        f"Invalid modal bounding box in {path}: {(x1, y1, x2, y2)}"
                    )
                w, h = x2 - x1, y2 - y1
                annotations.append(
                    {
                        "id": len(annotations) + 1,
                        "image_id": image_id,
                        "category_id": 1,
                        "bbox": [x1, y1, w, h],
                        "area": w * h,
                        "iscrowd": 0,
                    }
                )
        documents[name] = {
            "info": {},
            "licenses": [],
            "categories": [{"id": 1, "name": "product"}],
            "images": images,
            "annotations": annotations,
        }

    for name in SPLITS:
        folder = root / name
        folder.mkdir(parents=True)
        for path, file_name in files[name]:
            destination = folder / file_name
            if link_from is None:
                shutil.copyfile(path, destination)
            else:
                destination.hardlink_to(link_from / name / file_name)
        (folder / "_annotations.coco.json").write_text(
            json.dumps(documents[name], allow_nan=False) + "\n"
        )
    return {
        name: {key: len(doc[key]) for key in ("images", "annotations")}
        for name, doc in documents.items()
    }


def prepare(root: Path, source: Path, benchmark: Path, seed: int) -> None:
    from ml.autoresearch.train_detr_pretraining import load_bundle

    manifest = eh.verify_integrity(benchmark_root=benchmark)
    manifest_sha = eh.sha256_file(eh.MANIFEST)
    bench = {
        name: eh.load_split(benchmark, manifest, name, unlock_test=True)
        for name in eh.SPLITS
    }
    protected = {
        row["image_sha256"]
        for name, scenes in bench.items()
        if name in PROTECTED_SPLITS
        for row in scenes
    }
    stage_a, _ = load_bundle(
        source / "retail_pretrain/stage_a/stage_a.json", "a", manifest_sha
    )
    photoreal, _ = load_bundle(
        source / "photoreal_train/photoreal.json", "c", manifest_sha
    )
    approved_photo = {
        row["image_sha256"]: [item["bbox"] for item in row["items"]]
        for row in bench["photoreal_train"]
    }
    if {eh.sha256_file(path): boxes for path, boxes, _ in photoreal} != approved_photo:
        raise ValueError("Photoreal data and boxes must exactly match photoreal_train")

    safe_skus = set(manifest["seen_skus"])
    training_skus = scene_skus(bench["photoreal_train"])
    phase3 = []
    for index, cap in enumerate(CAPS):
        folder = source / "phase3" / f"{cap:.2f}"
        pool, bundle = load_bundle(folder / "phase3.json", "b", manifest_sha)
        metadata = json.loads((folder / "metadata.json").read_text())
        scenes = {row["image"]: row["items"] for row in metadata["scenes"]}
        if (
            bundle["cap"] != cap
            or metadata["seed"] != bundle["seed"]
            or len(scenes) != len(pool)
            or any(
                not (items := scenes.get(path.relative_to(folder).as_posix()))
                or boxes != [item["bbox"] for item in items]
                or any(
                    item["sku_id"] not in safe_skus
                    or not 0 <= item["occlusion"] <= cap + 1e-6
                    for item in items
                )
                for path, boxes, _ in pool
            )
        ):
            raise ValueError(
                f"Phase-3 metadata differs from approved boxes, occlusion, or SKU scope: {folder}"
            )
        training_skus.update(
            item["sku_id"] for items in scenes.values() for item in items
        )
        phase3.append(split_pool(pool, seed + index))

    sku_scope = {
        name: sorted(scene_skus(scenes) & training_skus)
        for name, scenes in bench.items()
        if name in PROTECTED_SPLITS
    }
    sku_scope["training_skus"] = sorted(training_skus)

    stage_a_splits = split_pool(stage_a, seed)
    stage_b = {
        name: stage_a_splits[name] + [row for pool in phase3 for row in pool[name]]
        for name in SPLITS
    }
    stage_c = split_pool(photoreal, seed, holdout=4)
    for name in SPLITS:
        count = math.ceil(len(stage_c[name]) / len(phase3))
        for pool in phase3:
            stage_c[name].extend(pool[name][:count])

    root.mkdir(parents=True, exist_ok=True)
    if (root / "datasets").exists():
        raise FileExistsError(root / "datasets")
    with TemporaryDirectory(dir=root) as temporary:
        datasets = Path(temporary) / "datasets"
        summary = {
            "stage_b": write_coco(datasets / "stage_b", stage_b, protected),
            "stage_c": write_coco(datasets / "stage_c", stage_c, protected),
        }
        for cap, pool in zip(CAPS, phase3, strict=True):
            band = {name: stage_a_splits[name] + pool[name] for name in SPLITS}
            write_coco(
                datasets / "stage_b" / f"{cap:.2f}",
                band,
                protected,
                link_from=datasets / "stage_b",
            )
        probes = datasets / "parity_val_dev"
        probes.mkdir()
        for row in {len(row["items"]): row for row in bench["val_dev"]}.values():
            eh.read_scene(benchmark, row)
            image = eh._relative_path(benchmark, row["image_path"])
            shutil.copyfile(image, probes / f"{row['image_sha256']}{image.suffix}")
        (datasets / "summary.json").write_text(json.dumps(summary, indent=2) + "\n")
        (datasets / "sku_scope.json").write_text(json.dumps(sku_scope, indent=2) + "\n")
        datasets.rename(root / "datasets")

    (root / "DATA_CARD.md").write_text(
        "# D6 RF-DETR retail-agnostic data\n\n"
        f"W3 bundles at `{source}`. Benchmark SHA-256 `{manifest_sha}`. Seed {seed}.\n\n"
        "Stage B progresses through the five Phase-3 occlusion caps in ascending order with reviewed Stage A "
        "retail images in each band. Stage C uses the "
        "manifest-verified photoreal training pool with replay from each Phase-3 bin, preserving the Stage B "
        "train, validation, and test assignments. COCO category 1 is `product` and maps to model label 0.\n\n"
        "The preparation verifies source image digests, matches photoreal annotations to the benchmark, "
        "checks Phase-3 annotations and seen-SKU membership, and rejects protected digests in every COCO split. "
        "Stage A inherits the audited W3 brand and perceptual-hash screening. The parity probes are kept "
        "separately from both training stages.\n\n"
        "The training command rejects any overlap with manifest unseen SKUs or protected image SHA-256 digests. "
        "Known SKU memberships and their evaluation intersections are recorded in `datasets/sku_scope.json`.\n\n"
        "Stage A imagery uses CC BY 4.0. W3 masked the scene exterior. Phase-3 assets and photoreal scenes retain "
        "their source terms. [Iranian Snack and Chips Detection dataset]"
        "(https://www.kaggle.com/datasets/halfbloodhamed/iranian-snack-and-chips-detection-yolo-format)\n\n"
        "| Stage | Split | Images | Boxes |\n| --- | --- | ---: | ---: |\n"
        + "".join(
            f"| {stage} | {split} | {counts['images']} | {counts['annotations']} |\n"
            for stage, partitions in summary.items()
            for split, counts in partitions.items()
        )
    )
    print(json.dumps(summary, indent=2))


def scene_skus(scenes: list[dict]) -> set[str]:
    return {item["sku_id"] for scene in scenes for item in scene["items"]} | {
        sku for scene in scenes for sku in scene.get("planned_skus", [])
    }


def require_training_scope(
    root: Path, phases: tuple[Path, ...], benchmark: Path
) -> None:
    manifest = eh.verify_integrity(benchmark_root=benchmark)
    unseen = set(manifest["unseen_skus"])
    protected = [
        scene
        for name in PROTECTED_SPLITS
        for scene in eh.load_split(benchmark, manifest, name, unlock_test=True)
    ]
    scope = json.loads((root / "datasets/sku_scope.json").read_text())
    if (
        not isinstance(scope, dict)
        or set(scope) - {"training_skus", *PROTECTED_SPLITS}
        or set(PROTECTED_SPLITS) - scope.keys()
        or any(
            not isinstance(skus, list) or any(not isinstance(sku, str) for sku in skus)
            for skus in scope.values()
        )
    ):
        raise ValueError(
            "Training requires a valid SKU audit for all evaluation splits"
        )
    # Older audits only recorded intersections with evaluation splits.
    if "training_skus" not in scope and unseen - scene_skus(protected):
        raise ValueError("Legacy SKU audit does not cover all manifest unseen SKUs")
    shared = unseen.intersection(sku for skus in scope.values() for sku in skus)
    if shared:
        raise ValueError(
            f"Training data contains manifest unseen SKUs: {sorted(shared)}"
        )

    protected_digests = {row["image_sha256"] for row in protected}
    for phase in phases:
        for name in SPLITS:
            folder = root / "datasets" / phase / name
            images = json.loads((folder / "_annotations.coco.json").read_text())[
                "images"
            ]
            for row in images:
                path = eh._relative_path(folder, row["file_name"])
                digest = eh.sha256_file(path)
                if digest in protected_digests:
                    raise ValueError(
                        f"Training data contains a protected benchmark image: {path}"
                    )
                if digest != path.stem:
                    raise ValueError(f"COCO image digest mismatch: {path}")


def train(args) -> None:
    bands = [
        (index, Path("stage_b") / f"{cap:.2f}", epochs)
        for index, (cap, epochs) in enumerate(zip(CAPS, STAGE_B_EPOCHS, strict=True))
        if args.cap is None or cap == args.cap
    ]
    phases = (
        (Path("stage_c"),)
        if args.stage == "c"
        else tuple(phase for _, phase, _ in bands)
    )
    require_training_scope(args.root, phases, args.benchmark)
    from rfdetr import RFDETRBase, RFDETRMedium

    root = args.root
    model_class = {"medium": RFDETRMedium, "base": RFDETRBase}[args.variant]
    if args.stage == "c":
        fit_phase(
            args,
            model_class,
            Path("stage_c"),
            root / "rfdetr_retail_stage_b.pt",
            args.epochs or 10,
        )
        return
    for index, phase, epochs in bands:
        previous = (
            root / "stage_b" / f"{CAPS[index - 1]:.2f}" / "complete.pt"
            if index
            else None
        )
        fit_phase(
            args,
            model_class,
            phase,
            previous,
            args.epochs or epochs,
        )


def fit_phase(
    args, model_class, phase: Path, previous: Path | None, epochs: int
) -> None:
    root = args.root
    output = root / phase
    destination = (
        output / "complete.pt"
        if args.stage == "b"
        else root / "rfdetr_retail_stage_c.pt"
    )
    if not destination.is_file():
        fit_checkpoint(args, model_class, phase, previous, epochs)
        temporary = destination.with_suffix(".tmp")
        shutil.copyfile(output / "checkpoint_best_total.pth", temporary)
        temporary.replace(destination)
    if phase == Path("stage_b/0.60"):
        final = root / "rfdetr_retail_stage_b.pt"
        temporary = final.with_suffix(".tmp")
        shutil.copyfile(destination, temporary)
        temporary.replace(final)


def fit_checkpoint(
    args, model_class, phase: Path, previous: Path | None, epochs: int
) -> None:
    root = args.root
    output = root / phase
    init = {"resolution": args.resolution} if args.resolution else {}
    if previous is not None:
        if not previous.is_file():
            raise FileNotFoundError(previous)
        init["pretrain_weights"] = str(previous)
    model = model_class(
        num_classes=1, device="cpu", freeze_encoder=args.freeze_encoder, **init
    )
    resume = output / "last.ckpt"
    model.train(
        dataset_dir=str(root / "datasets" / phase),
        output_dir=str(output),
        device="cuda",
        epochs=epochs,
        batch_size=args.batch_size,
        grad_accum_steps=args.grad_accum_steps,
        num_workers=args.workers,
        lr=1e-4 if args.stage == "b" else 5e-5,
        lr_encoder=1.5e-4 if args.stage == "b" else 3e-5,
        amp_dtype="fp16",
        checkpoint_interval=3,
        multi_scale=False,
        run_test=False,
        seed=args.seed,
        progress_bar="tqdm",
        resume=str(resume) if resume.is_file() else None,
        notes={
            "experiment": "D6_rfdetr_retail_agnostic",
            "phase": str(phase),
            "variant": args.variant,
        },
    )


def export(root: Path, threads: int, score_floor: float = 0.0) -> None:
    import torch
    from rfdetr import RFDETR

    from ml.autoresearch.rfdetr_detector_onnx import (
        RFDETRDetectorONNX,
        export_detector,
        verify_export,
    )

    torch.set_num_threads(threads)
    checkpoint = root / "rfdetr_retail_stage_c.pt"
    model = RFDETR.from_checkpoint(checkpoint, device="cpu")
    wrapper = RFDETRDetectorONNX(
        model.model.model, model.model_config.resolution, score_floor=score_floor
    )
    probes = sorted((root / "datasets/parity_val_dev").iterdir())

    def images():
        for path in probes:
            if path.stem != eh.sha256_file(path):
                raise ValueError(f"Parity probe digest mismatch: {path}")
            with Image.open(path) as image:
                yield image.convert("RGB")

    with TemporaryDirectory(dir=root) as temporary:
        path = Path(temporary) / "detector.onnx"
        export_detector(wrapper, path)
        parity = verify_export(wrapper, path, images(), threads=threads)
        parity.update(
            probe_sha256=[path.stem for path in probes], detector_size=wrapper.size
        )
        path.replace(root / path.name)
    (root / "detector.parity.json").write_text(json.dumps(parity, indent=2) + "\n")
    print(json.dumps(parity, indent=2))


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--root", type=Path, default=ARTIFACTS)
    commands = parser.add_subparsers(dest="command", required=True)
    convert = commands.add_parser("prepare")
    convert.add_argument("--source", type=Path, default=SOURCE)
    convert.add_argument("--benchmark", type=Path, default=eh.BENCHMARK_ROOT)
    convert.add_argument("--seed", type=int, default=5070)
    fit = commands.add_parser("train")
    fit.add_argument("stage", choices=["b", "c"])
    fit.add_argument("--benchmark", type=Path, default=eh.BENCHMARK_ROOT)
    fit.add_argument(
        "--cap",
        type=float,
        choices=CAPS,
        help="Train one Stage B band for lease rotation",
    )
    fit.add_argument("--variant", choices=["base", "medium"], default="medium")
    fit.add_argument("--resolution", type=int)
    fit.add_argument("--epochs", type=int)
    fit.add_argument("--batch-size", type=int, default=4)
    fit.add_argument("--grad-accum-steps", type=int, default=4)
    fit.add_argument("--workers", type=int, default=2)
    fit.add_argument("--seed", type=int, default=5070)
    fit.add_argument("--freeze-encoder", action="store_true")
    emit = commands.add_parser("export")
    emit.add_argument("--threads", type=int, default=4)
    emit.add_argument("--score-floor", type=float, default=0.0)
    args = parser.parse_args()
    if args.command == "prepare":
        prepare(args.root, args.source, args.benchmark, args.seed)
    elif args.command == "train":
        if args.cap is not None and args.stage != "b":
            parser.error("--cap is only valid for Stage B")
        train(args)
    else:
        export(args.root, args.threads, args.score_floor)


if __name__ == "__main__":
    main()
