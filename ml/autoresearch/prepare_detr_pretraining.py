"""Prepare checksum-bound W3 training bundles without evaluation labels."""

import argparse
import hashlib
import io
import json
import math
import random
import shutil
from collections import Counter
from pathlib import Path
from tempfile import TemporaryDirectory

import yaml
from PIL import Image, ImageDraw

from ml.autoresearch import eval_harness as eh
from ml.autoresearch.detr_data import PHASH_RADIUS, STORAGE, LeakageIndex, RetailScene
from ml.autoresearch.synth_scene_generator import generate_scenes

CAPS = (.20, .30, .40, .50, .60)
STAGE_A_SOURCE = "https://www.kaggle.com/datasets/halfbloodhamed/iranian-snack-and-chips-detection-yolo-format"


def write_json(path: Path, value) -> None:
    path.write_text(json.dumps(value, indent=2, allow_nan=False) + "\n", encoding="utf-8")


def bundle_record(root: Path, relative: str, boxes, source: str) -> dict:
    return {"image": relative, "sha256": eh.sha256_file(root / relative), "boxes": boxes, "source": source}


def yolo_box(coords: list[float], width: int, height: int) -> tuple:
    if len(coords) == 4:
        x, y, w, h = coords
        x1, y1, x2, y2 = x - w / 2, y - h / 2, x + w / 2, y + h / 2
    elif len(coords) >= 6 and len(coords) % 2 == 0:
        xs, ys = coords[::2], coords[1::2]
        x1, y1, x2, y2 = min(xs), min(ys), max(xs), max(ys)
    else:
        raise ValueError("Expected a YOLO box or polygon")
    return max(0., x1 * width), max(0., y1 * height), min(width, x2 * width), min(height, y2 * height)


def stage_a(output: Path, source: Path, review: Path, benchmark: Path, gallery: Path) -> None:
    """Use reviewed train frames from the brand-labeled Iranian snack set."""
    protected = LeakageIndex.from_benchmark(benchmark, gallery)
    reviewed_digests = set(json.loads(review.read_text())["reviewed_image_sha256"])
    source_config = yaml.safe_load((source / "data.yaml").read_text())
    if source_config["roboflow"]["license"] != "CC BY 4.0":
        raise ValueError("Unexpected Stage A source license")
    classes = source_config["names"]
    records = []
    outcomes = Counter()
    decisions = []
    (output / "images").mkdir()
    seen_reviewed = set()
    seen_training = set()
    for path in sorted((source / "train/images").iterdir()):
        if not path.is_file() or path.suffix.lower() not in {".jpg", ".jpeg", ".png"}:
            continue
        raw = path.read_bytes()
        digest = hashlib.sha256(raw).hexdigest()
        if digest not in reviewed_digests:
            outcomes["unreviewed frame"] += 1
            continue
        seen_reviewed.add(digest)
        with Image.open(io.BytesIO(raw)) as original:
            image = original.convert("RGB")
        width, height = image.size
        boxes, brands, polygons = [], [], []
        for line in (source / "train/labels" / path.with_suffix(".txt").name).read_text().splitlines():
            label, *coordinates = line.split()
            coords = list(map(float, coordinates))
            index = int(label)
            if not 0 <= index < len(classes):
                raise ValueError(f"Out-of-range class evidence: {path}")
            if not all(math.isfinite(v) for v in coords):
                raise ValueError(f"Non-finite annotation: {path}")
            boxes.append(yolo_box(coords, width, height))
            brands.append(classes[index])
            if len(coords) >= 6 and all(0 <= v <= 1 for v in coords):
                polygons.append([(x * width, y * height) for x, y in zip(coords[::2], coords[1::2], strict=True)])
        if len(polygons) != len(boxes) or not boxes:
            outcomes["missing product mask"] += 1
            decisions.append({"source_sha256": digest, "brands": brands, "outcome": "missing product mask"})
            continue
        scene = RetailScene(path, tuple(boxes), tuple(brands), brand_reviewed=True)
        reason = protected.rejection(scene, raw)
        encoded = b""
        if reason is None:
            # The original frames show stock beneath a glass counter. Expose only
            # reviewed product polygons, with all other pixels replaced by gray.
            mask = Image.new("L", image.size)
            draw = ImageDraw.Draw(mask)
            for polygon in polygons:
                draw.polygon(polygon, fill=255)
            sanitized = Image.new("RGB", image.size, (114, 114, 114))
            sanitized.paste(image, mask=mask)
            with io.BytesIO() as buffer:
                sanitized.save(buffer, format="PNG", compress_level=1)
                encoded = buffer.getvalue()
            reason = protected.rejection(scene, encoded)
        training_sha = hashlib.sha256(encoded).hexdigest()
        if reason is None and training_sha in seen_training:
            reason = "same sanitized frame"
        outcome = reason or "approved"
        outcomes[outcome] += 1
        decisions.append({"source_sha256": digest, "brands": brands, "outcome": outcome})
        if reason:
            continue
        seen_training.add(training_sha)
        decisions[-1]["training_sha256"] = training_sha
        relative = f"images/{training_sha}.png"
        (output / relative).write_bytes(encoded)
        records.append(bundle_record(output, relative, boxes, "stage_a"))
    if seen_reviewed != reviewed_digests:
        raise ValueError("Review lists image digests absent from the Stage A source")
    if not records:
        raise ValueError(f"No verified Stage A images: {dict(outcomes)}")
    write_json(output / "stage_a.json", {"schema": 1, "stage": "a", "records": records, "audit": {
        "benchmark_manifest_sha256": eh.sha256_file(eh.MANIFEST), "protected_images": len(protected.digests),
        "protected_phashes": len(protected.hashes), "phash_radius": PHASH_RADIUS, "outcomes": dict(outcomes),
        "source": STAGE_A_SOURCE, "license": source_config["roboflow"]["license"],
        "review_sha256": eh.sha256_file(review), "decisions": decisions,
    }})


def synthetic_bin(output: Path, benchmark: Path, gallery: Path, config: dict,
                  seed: int, cap: float, count: int) -> None:
    if cap not in CAPS:
        raise ValueError(f"Unexpected curriculum cap: {cap}")
    manifest = eh.verify_integrity(benchmark_root=benchmark)
    config = config | {
        "img_width": 640, "img_height": 480, "min_items": 2, "max_occlusion": cap,
        "target_occlusion": round(cap - .10, 2), "min_visible": .25,
        "background_dir": None, "background_cache_dir": str(STORAGE / "phase3_surfaces"),
        "matting": config.get("matting", {}) | {"cache_dir": str(STORAGE / "matting")},
        "gemini_enabled": False,
    }
    rows = generate_scenes(config, seed, count, output, gallery, manifest, reuse_catalog_cutouts=True)
    seen = set(manifest["seen_skus"])
    if any(item["sku_id"] not in seen or item["occlusion"] > min(.75, cap + 1e-6)
           for row in rows for item in row["items"]):
        raise ValueError("Phase-3 scenes violated SKU or modal visibility bounds")
    hard = sum(any(item["occlusion"] >= cap - .100001 for item in row["items"]) for row in rows)
    if not hard:
        raise ValueError(f"No Phase-3 scenes reached the occlusion interval for {cap}")
    records = [bundle_record(output, row["image"], [item["bbox"] for item in row["items"]], "phase3")
               for row in rows]
    write_json(output / "phase3.json", {
        "schema": 1, "stage": "b", "cap": cap, "seed": seed, "at_target": hard, "records": records,
        "benchmark_manifest_sha256": eh.sha256_file(eh.MANIFEST),
    })


def stage_c(output: Path, benchmark: Path) -> None:
    manifest = eh.verify_integrity(benchmark_root=benchmark)
    rows = eh.load_split(benchmark, manifest, "photoreal_train")
    seen = set(manifest["seen_skus"])
    (output / "images").mkdir()
    records = []
    for row in rows:
        original = eh._relative_path(benchmark, row["image_path"])
        eh.read_scene(benchmark, row)
        if any(item["sku_id"] not in seen for item in row["items"]):
            raise ValueError("Photoreal bundle contains a held-out SKU")
        relative = f"images/{row['image_sha256']}{original.suffix.lower()}"
        shutil.copyfile(original, output / relative)
        record = bundle_record(output, relative, [item["bbox"] for item in row["items"]], "photoreal_train")
        if record["sha256"] != row["image_sha256"]:
            raise ValueError(f"Photoreal training image changed during copy: {original}")
        records.append(record)
    write_json(output / "photoreal.json", {
        "schema": 1, "stage": "c", "records": records,
        "benchmark_manifest_sha256": eh.sha256_file(eh.MANIFEST),
    })


def with_replay(primary: list, replay: list, seed: int) -> list:
    if not primary or not replay:
        raise ValueError("Training and replay pools must be nonempty")
    rng = random.Random(seed)
    count = round(len(primary) / 4)
    if count <= len(replay):
        mixed = primary + rng.sample(replay, count)
    else:
        mixed = primary + replay + rng.choices(replay, k=count - len(replay))
    rng.shuffle(mixed)
    return mixed


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--benchmark", type=Path, default=eh.BENCHMARK_ROOT)
    parser.add_argument("--gallery", type=Path, default=eh.REFERENCES)
    modes = parser.add_subparsers(dest="mode", required=True)
    a = modes.add_parser("stage-a")
    a.add_argument("--source", type=Path, required=True)
    a.add_argument("--review", type=Path, required=True, help="SHA-256 list of images with reviewed product polygons")
    b = modes.add_parser("phase3")
    b.add_argument("--cap", type=float, required=True, choices=CAPS)
    b.add_argument("--count", type=int, default=600)
    b.add_argument("--seed", type=int, default=5050)
    modes.add_parser("photoreal")
    args = parser.parse_args()
    destination = STORAGE / {
        "stage-a": "retail_pretrain/stage_a", "phase3": f"phase3/{getattr(args, 'cap', 0):.2f}",
        "photoreal": "photoreal_train",
    }[args.mode]
    if destination.exists():
        parser.error(f"Bundle already exists: {destination}")
    destination.parent.mkdir(parents=True, exist_ok=True)
    with TemporaryDirectory(dir=destination.parent) as temporary:
        bundle = Path(temporary) / "bundle"
        bundle.mkdir()
        if args.mode == "stage-a":
            stage_a(bundle, args.source, args.review, args.benchmark, args.gallery)
        elif args.mode == "phase3":
            config = yaml.safe_load(Path(__file__).with_name("synth_config.yaml").read_text())["synthesis"]
            synthetic_bin(bundle, args.benchmark, args.gallery, config, args.seed + round(args.cap * 100),
                          args.cap, args.count)
        else:
            stage_c(bundle, args.benchmark)
        bundle.rename(destination)
    print(destination)


if __name__ == "__main__":
    main()
