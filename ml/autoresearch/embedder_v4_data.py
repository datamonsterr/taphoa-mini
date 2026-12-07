"""Build and sample the seen-only W1 training corpus."""

from __future__ import annotations

import argparse
import json
import random
import re
import shutil
import unicodedata
from collections import Counter, defaultdict
from concurrent.futures import ProcessPoolExecutor
from itertools import pairwise
from pathlib import Path

import numpy as np
import yaml
from PIL import Image, ImageOps
from scipy.fft import dctn

from ml.autoresearch import eval_harness as eh
from ml.autoresearch import synth_scene_generator
from ml.autoresearch.synth_surfaces import cached_surfaces
from ml.autoresearch.train_iteration import assert_no_eval_leakage, path_under

CACHE = Path("/media/storage/cache/taphoa-ml/opus_w1_embedder_v4")
SIDE = 256
SEED = 4126
CLUSTERS = (
    ("chinsu-",),
    ("hao-hao-",),
    ("orion-chocopie-", "orion-custas-"),
    ("revive-",),
    ("omachi-",),
    ("number-1-", "compact-", "red-bull-"),
)


def image_tensor(image):
    canvas, _, _ = eh._resize_canvas(
        image.convert("RGB"), SIDE, SIDE, (128,) * 3, Image.Resampling.BICUBIC
    )
    return np.ascontiguousarray(
        ((np.asarray(canvas, dtype=np.float32) / 255 - 0.5) / 0.5).transpose(2, 0, 1)
    )


def composite(image, color=240, texture=None):
    cutout = image.convert("RGBA")
    backdrop = (
        ImageOps.fit(texture, cutout.size).convert("RGBA")
        if texture is not None
        else Image.new("RGBA", cutout.size, (color, color, color, 255))
    )
    backdrop.alpha_composite(cutout)
    return backdrop.convert("RGB")


def gallery_views(root, skus):
    refs = json.loads((root / "references_index.json").read_text())["references"]
    by_sku = {sku: [] for sku in sorted(skus)}
    all_refs = []
    for ref in sorted(refs, key=lambda row: row["source"] == "procedural_fallback"):
        sku = ref["sku_id"]
        if sku not in by_sku:
            continue
        for field in ("cutout_path", "raw_path"):
            path = eh._relative_path(root, ref[field])
            if path.is_file():
                all_refs.append((sku, path, ref["source"]))
                if len(by_sku[sku]) < 4:
                    by_sku[sku].append(path)
                break
    if missing := [sku for sku, paths in by_sku.items() if not paths]:
        raise ValueError(f"Missing gallery references: {missing}")
    return by_sku, all_refs


def normalized(value):
    letters = unicodedata.normalize("NFKD", str(value).casefold().replace("đ", "d"))
    return "-".join(
        re.findall(
            r"[a-z0-9]+", "".join(c for c in letters if not unicodedata.combining(c))
        )
    )


def perceptual_hash(image):
    image = composite(image).convert("L").resize((32, 32), Image.Resampling.LANCZOS)
    frequencies = dctn(np.asarray(image, dtype=np.float32), norm="ortho")[
        :8, :8
    ].ravel()[1:]
    return int.from_bytes(
        np.packbits(frequencies > np.median(frequencies)).tobytes(), "big"
    )


def external_allowed(row, fingerprint, manifest, excluded_brands, blocked_hashes):
    assert_no_eval_leakage(manifest, [row.get("family_id"), row["id"]])
    if row.get("sku_id") in manifest["unseen_skus"]:
        return False
    brand = normalized(row.get("brand") or "")
    names = [
        brand,
        *(normalized(row.get(key, "")) for key in ("original_label", "id", "rel_path")),
    ]
    if not brand or brand.startswith(("rpc-", "freiburg-", "sea-")):
        return False
    for alias in excluded_brands | set(manifest["unseen_skus"]):
        flat = alias.replace("-", "")
        for name in names:
            if f"-{alias}-" in f"-{name}-":
                return False
            if len(flat) >= 3 and flat in name.replace("-", ""):
                return False
    return all((fingerprint ^ known).bit_count() > 6 for known in blocked_hashes)


def external_rows(root, gallery, manifest, output):
    refs, all_unseen = gallery_views(gallery, manifest["unseen_skus"])
    index = json.loads((gallery / "references_index.json").read_text())
    blocked = set()
    for sku in index["skus"]:
        if sku["id"] not in refs:
            continue
        blocked.update(
            normalized(brand)
            for brand in re.split(r"[()/]", sku["brand"])
            if brand.strip()
        )
    if (
        any(not sku.get("brand") for sku in index["skus"] if sku["id"] in refs)
        or not blocked
    ):
        raise ValueError("Missing unseen brand metadata")
    blocked.update({"cool-air", "cosy", "ps", "p-s", "wrigley"})
    fingerprints = []
    for _, path, _ in all_unseen:
        with Image.open(path) as image:
            fingerprints.append(perceptual_hash(image))
    for ref in index["references"]:
        if ref["sku_id"] in refs:
            for field in ("raw_path", "cutout_path"):
                path = eh._relative_path(gallery, ref[field])
                if path.is_file():
                    with Image.open(path) as image:
                        fingerprints.append(perceptual_hash(image))
    rows = []
    accepted_hashes = set()
    for line in (root / "manifest.jsonl").read_text().splitlines():
        row = json.loads(line)
        relative = row["rel_path"]
        if not relative.startswith("embedder_crops/") or row.get("vn_tier") not in {
            "exact_vn_brand",
            "vn_equivalent",
        }:
            continue
        identifier = normalized(row.get("barcode") or row.get("original_label") or "")
        if not identifier or min(row["width"], row["height"]) < 64:
            continue
        path = path_under(root, relative)
        if not path.is_file() or eh.sha256_file(path) != row["sha256"]:
            continue
        with Image.open(path) as source:
            image = ImageOps.exif_transpose(source)
            phash = perceptual_hash(image)
            if phash in accepted_hashes or not external_allowed(
                row, phash, manifest, blocked, fingerprints
            ):
                continue
            name = f"external/{len(rows):05d}.jpg"
            image.thumbnail((512, 512), Image.Resampling.LANCZOS)
            composite(image).save(output / name, quality=92)
        accepted_hashes.add(phash)
        rows.append(
            {
                "path": name,
                "sku": f"world:{normalized(row['brand'])}:{identifier}",
                "source": "external",
                "family_id": row.get("family_id") or f"world:{row['id']}",
                "origin": relative,
                "phash": f"{phash:016x}",
            }
        )
    assert_no_eval_leakage(manifest, [row["family_id"] for row in rows])
    return rows


def paste_budget(visibility):
    limit = min(0.55, visibility - 0.30)
    return limit if limit >= 0.15 else 0.0


def negative_kind(box, truth):
    if not truth:
        return "detector_fp"
    boxes = np.asarray(truth, dtype=np.float64)
    box = np.asarray(box, dtype=np.float64)
    ious = eh._iou_matrix(box[None], boxes)[0]
    overlap = np.maximum(
        0, np.minimum(box[2:], boxes[:, 2:]) - np.maximum(box[:2], boxes[:, :2])
    ).prod(axis=1)
    fractions = overlap / (boxes[:, 2:] - boxes[:, :2]).prod(axis=1)
    if ious.max() < 0.4 and (fractions >= 0.5).sum() >= 2:
        return "merged"
    if 0.15 <= ious.max() <= 0.35 and fractions.max() < 0.30:
        return "fragment"
    if ious.max() < 0.30 and fractions.max() < 0.30:
        return "detector_fp"
    return None


def negative_boxes(image, truth, distractors, rng, detector_boxes):
    for box in detector_boxes:
        if kind := negative_kind(box, truth):
            yield box.tolist(), kind
    for box in distractors:
        if negative_kind(box, truth) == "detector_fp":
            yield box, "clutter"
    if not truth:
        yield [0, 0, image.width, image.height], "empty"
    for _ in range(12):
        w = rng.uniform(0.08, 0.35) * image.width
        h = rng.uniform(0.08, 0.35) * image.height
        x, y = rng.uniform(0, image.width - w), rng.uniform(0, image.height - h)
        box = [x, y, x + w, y + h]
        if (
            not truth
            or eh._iou_matrix(
                np.asarray([box]), np.asarray(truth, dtype=np.float64)
            ).max()
            == 0
        ):
            yield box, "texture"
            break
    for x1, y1, x2, y2 in truth[:2]:
        box = [x1, y1, x1 + (x2 - x1) * rng.uniform(0.17, 0.29), y2]
        if negative_kind(box, truth) == "fragment":
            yield box, "fragment"
    for first, second in pairwise(truth):
        box = [
            min(first[0], second[0]),
            min(first[1], second[1]),
            max(first[2], second[2]),
            max(first[3], second[3]),
        ]
        if negative_kind(box, truth) == "merged":
            yield box, "merged"


def lookalike_groups(skus):
    return [
        tuple(sku for sku in sorted(skus) if sku.startswith(prefixes))
        for prefixes in CLUSTERS
    ]


class PKSampler:
    def __init__(
        self,
        rows,
        clusters,
        classes,
        instances,
        backgrounds,
        seed,
        photoreal_boost=6.0,
    ):
        if photoreal_boost <= 0:
            raise ValueError("photoreal_boost must be positive")
        self.rng = random.Random(seed)
        self.classes = classes
        self.instances = instances
        self.backgrounds = backgrounds
        self.photoreal_boost = float(photoreal_boost)
        self.by_sku = defaultdict(list)
        self.sku_weights = defaultdict(list)
        self.by_background = defaultdict(list)
        self.refs = []
        for index, row in enumerate(rows):
            source = row.get("source")
            if row["sku"] is None:
                self.by_background[source].append(index)
            elif source == "reference":
                self.refs.append(index)
                self.by_sku[row["sku"]].append(index)
                self.sku_weights[row["sku"]].append(1.0)
            else:
                self.by_sku[row["sku"]].append(index)
                self.sku_weights[row["sku"]].append(
                    self.photoreal_boost if source == "photoreal" else 1.0
                )
        self.world = [sku for sku in self.by_sku if sku.startswith("world:")]
        self.seen = [sku for sku in self.by_sku if sku not in self.world]
        self.clusters = [
            tuple(sku for sku in cluster if sku in self.by_sku) for cluster in clusters
        ]
        self.clusters = [cluster for cluster in self.clusters if len(cluster) >= 2]
        self.rng.shuffle(self.refs)
        self.step = 0

    def draw(self):
        group = self.rng.choice(self.clusters) if self.clusters else ()
        skus = self.rng.sample(group, min(self.classes, len(group)))
        if self.world and len(skus) < self.classes:
            skus.append(self.rng.choice(self.world))
        remaining = [sku for sku in self.seen if sku not in skus]
        skus.extend(
            self.rng.sample(remaining, min(len(remaining), self.classes - len(skus)))
        )
        batch = [
            index
            for sku in skus
            for index in self.rng.choices(
                self.by_sku[sku], weights=self.sku_weights[sku], k=self.instances
            )
        ]
        if self.refs:
            batch.append(self.refs[self.step % len(self.refs)])
        pools = tuple(self.by_background.values())
        batch.extend(
            self.rng.choice(pools[(self.step + index) % len(pools)])
            for index in range(self.backgrounds)
        )
        self.step += 1
        return batch

    def __iter__(self):
        while True:
            yield self.draw()


def _generate_shard(args):
    config, shard, scenes, directory, gallery, manifest = args
    return len(
        synth_scene_generator.generate_scenes(
            config,
            SEED + shard,
            scenes,
            directory,
            gallery,
            manifest,
            reuse_catalog_cutouts=True,
        )
    )


def generate_phase3(output, gallery, manifest, count, workers):
    if count < 4 or workers < 1:
        raise ValueError("Synthesis needs at least 4 scenes and one worker")
    config = yaml.safe_load(
        (eh.MANIFEST.parent / "configs/path2_phase3_mixed.yaml").read_text()
    )["synthesis"]
    config.update(
        max_occlusion=0.55,
        img_width=640,
        img_height=480,
        background_cache_dir=str(output / "textures"),
    )
    config["matting"]["cache_dir"] = str(output / "matting")
    cached_surfaces(output / "textures")
    jobs = []
    for shard in range(min(workers, count)):
        n = len(range(shard, count, workers))
        empty = max(1, n // 10)
        directory = output / "phase3" / f"{shard:02d}"
        jobs.append(
            (
                config | {"empty_scenes": empty},
                shard,
                n + empty,
                directory,
                gallery,
                manifest,
            )
        )
    with ProcessPoolExecutor(max_workers=workers) as pool:
        for index, total in enumerate(pool.map(_generate_shard, jobs)):
            print(f"Phase 3 shard {index}: {total} scenes", flush=True)


def build_corpus(output, gallery, benchmark, external, detector_path):
    import onnxruntime as ort

    manifest = eh.verify_integrity(benchmark_root=benchmark)
    seen = set(manifest["seen_skus"])
    training = load_train_scenes(benchmark, manifest)
    by_sku, all_refs = gallery_views(gallery, seen)
    corpus = output / "corpus"
    for subdir in ("references", "scene", "external", "textures"):
        (corpus / subdir).mkdir(parents=True, exist_ok=True)
    refs_copied = {}
    rows = []
    for sku, path, origin in all_refs:
        name = f"references/{len(rows):04d}{path.suffix.lower()}"
        shutil.copyfile(path, corpus / name)
        refs_copied[sku, path] = name
        rows.append(
            {
                "path": name,
                "sku": sku,
                "source": "reference",
                "origin": origin,
                "family_id": f"gallery:{sku}",
            }
        )
    enrolled = {
        sku: [refs_copied[sku, path] for path in paths] for sku, paths in by_sku.items()
    }
    procedural_only = len(
        seen - {sku for sku, _, origin in all_refs if origin != "procedural_fallback"}
    )
    for path in cached_surfaces(output / "textures"):
        shutil.copyfile(path, corpus / "textures" / path.name)
    if external.is_dir():
        rows.extend(external_rows(external, gallery, manifest, corpus))
    for shard in sorted((output / "phase3").glob("*/metadata.json")):
        for item in json.loads(shard.read_text())["scenes"]:
            family = f"w1-phase3:{shard.parent.name}:{Path(item['image']).stem}"
            training.append(
                (
                    shard.parent / item["image"],
                    item["items"],
                    item["distractors"],
                    family,
                    "synthetic",
                )
            )
    assert_no_eval_leakage(manifest, [sample[3] for sample in training])
    options = ort.SessionOptions()
    options.intra_op_num_threads = 3
    detector = ort.InferenceSession(
        str(detector_path), options, providers=["CPUExecutionProvider"]
    )
    config = eh.load_config(None) | {"detector_conf": 0.15}
    rng = random.Random(SEED)
    for i, (path, items, props, family, source) in enumerate(training):
        if any(item["sku_id"] not in seen for item in items):
            raise ValueError(f"Non-seen training SKU in {family}")
        with Image.open(path) as original:
            image = original.convert("RGB")
        truth = [item["bbox"] for item in items]
        if any(
            not (0 <= x1 < x2 <= image.width and 0 <= y1 < y2 <= image.height)
            for x1, y1, x2, y2 in truth
        ):
            raise ValueError(f"Invalid training bounding box in {family}")
        boxes, _ = eh._detect(detector, image, config)
        image_name = f"scene/{i:05d}.jpg"
        image.save(corpus / image_name, quality=90)
        common = {"path": image_name, "family_id": family}
        rows.extend(
            common
            | {
                "sku": item["sku_id"],
                "box": item["bbox"],
                "source": source,
                "visibility": 1 - item.get("occlusion", 0),
            }
            for item in items
            if item.get("occlusion", 0) <= 0.70
        )
        rows.extend(
            common | {"sku": None, "box": box, "source": kind}
            for box, kind in negative_boxes(
                image, truth, [prop["bbox"] for prop in props], rng, boxes
            )
        )
        if (i + 1) % 100 == 0:
            print(f"Mined {i + 1}/{len(training)} train scenes", flush=True)
    assert_no_eval_leakage(manifest, [row["family_id"] for row in rows])
    audit = {
        "source_counts": dict(Counter(row["source"] for row in rows)),
        "procedural_only_skus": procedural_only,
        "gallery_skus": len(enrolled),
        "scene_counts": dict(Counter(sample[4] for sample in training)),
        "benchmark_sha256": eh.sha256_file(eh.MANIFEST),
        "mining_detector_sha256": eh.sha256_file(detector_path),
    }
    temporary = corpus / "dataset.pending.json"
    temporary.write_text(
        json.dumps(
            {
                "enrollment": enrolled,
                "rows": rows,
                "clusters": lookalike_groups(seen),
                "audit": audit,
            }
        )
    )
    temporary.replace(corpus / "dataset.json")
    print(json.dumps(audit), flush=True)


def load_train_scenes(benchmark, manifest):
    scenes = []
    assert_no_eval_leakage(
        manifest, manifest["splits"]["photoreal_train"]["family_ids"]
    )
    for scene in eh.load_split(benchmark, manifest, "photoreal_train"):
        path = path_under(benchmark, scene["image_path"])
        if eh.sha256_file(path) != scene["image_sha256"]:
            raise ValueError(f"Photoreal training image hash mismatch: {path}")
        scenes.append((path, scene["items"], [], scene["family_id"], "photoreal"))
    return scenes


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("phase", choices=("synthesize", "stage"))
    parser.add_argument("--output", type=Path, default=CACHE)
    parser.add_argument("--gallery", type=Path, default=eh.REFERENCES)
    parser.add_argument("--benchmark", type=Path, default=eh.BENCHMARK_ROOT)
    parser.add_argument(
        "--external", type=Path, default=eh.BENCHMARK_ROOT.parent / "world_vn_filtered"
    )
    parser.add_argument("--detector", type=Path)
    parser.add_argument("--scenes", type=int, default=2000)
    parser.add_argument("--workers", type=int, default=6)
    args = parser.parse_args()
    if not args.output.resolve().is_relative_to(CACHE):
        parser.error(f"output must be under {CACHE}")
    if args.phase == "synthesize":
        manifest = eh.verify_integrity(benchmark_root=args.benchmark)
        generate_phase3(args.output, args.gallery, manifest, args.scenes, args.workers)
    else:
        if args.detector is None:
            parser.error("stage requires a clean mining --detector")
        build_corpus(
            args.output, args.gallery, args.benchmark, args.external, args.detector
        )


if __name__ == "__main__":
    main()
