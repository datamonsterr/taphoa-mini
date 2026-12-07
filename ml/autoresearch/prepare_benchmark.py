#!/usr/bin/env python3
"""Annotate generated images, partition families, and lock the benchmark."""
from __future__ import annotations

import argparse
from collections import Counter, defaultdict
import hashlib
import json
from pathlib import Path
import random
import re
import sys
import tarfile

from PIL import Image

if not __package__:
    sys.path.insert(0, str(Path(__file__).resolve().parents[2]))

from ml.autoresearch.generate_lite_100 import (
    BANANA, REFERENCES, ROOT, build_plan, read_json, write_bytes, write_json,
)
from ml.scripts import compare_banana_vs_lite as v3

from ml.autoresearch.annotate_scenes import ANNOTATION_VERSION, ANNOTATOR, LocalAnnotator

HF_REPO = "datamonsterr/taphoa-vn-100sku-dataset"
HF_DIR = "v4_autoresearch_benchmark"
MANIFEST = Path(__file__).with_name("benchmark_manifest.json")
SPLITS = ("photoreal_train", "val_dev", "locked_test", "unseen_index_test")


def sha256(path):
    with path.open("rb") as data:
        return hashlib.file_digest(data, "sha256").hexdigest()


def source_scenes(plan_path, images, source):
    result = []
    for scene in read_json(plan_path)["scenes"]:
        scene_id = scene["scene_id"]
        family_id = scene.get("family_id", scene_id)
        for identifier in (scene_id, family_id):
            if not re.fullmatch(r"[A-Za-z0-9_-]+", identifier):
                raise ValueError(f"Invalid source identifier: {identifier!r}")
        path = images / f"{scene_id}.jpg"
        result.append((dict(scene, family_id=family_id, source=source), path))
    return result


def annotate(sources, root, catalog, unseen, references, threads):
    annotator = None
    for i, (scene, image_path) in enumerate(sources, 1):
        path = root / "annotations" / f"{scene['scene_id']}.json"
        digest = sha256(image_path)
        old = read_json(path) if path.exists() else {}
        if (old.get("image_sha256"), old.get("annotation_version")) != (digest, ANNOTATION_VERSION):
            if annotator is None:
                annotator = LocalAnnotator(catalog, references, threads)
            with Image.open(image_path) as image:
                items = annotator.label(image.convert("RGB"), scene["skus"], unseen)
            write_json(path, {
                "annotation_version": ANNOTATION_VERSION, "model": ANNOTATOR,
                "image_sha256": digest, "items": items,
            })
        if i % 10 == 0 or i == len(sources):
            print(f"{i}/{len(sources)} image annotations cached", flush=True)


def partition_families(rows, seen, unseen, seed=42):
    """Group every sibling together and reserve any planned or annotated unseen SKU."""
    families = defaultdict(list)
    ids = set()
    image_families = {}
    for row in rows:
        scene_id, family_id = row["scene_id"], row["family_id"]
        if scene_id in ids:
            raise ValueError(f"Duplicate scene ID: {scene_id}")
        ids.add(scene_id)
        if digest := row.get("image_sha256"):
            if image_families.setdefault(digest, family_id) != family_id:
                raise ValueError(f"Identical image assigned to multiple families: {scene_id}")
        families[family_id].append(row)
    result = {split: [] for split in SPLITS}
    buckets = defaultdict(list)
    for family_id, siblings in sorted(families.items()):
        family_skus = {
            sku for row in siblings
            for sku in [*row.get("planned_skus", []), *(item["sku_id"] for item in row["items"])]
        }
        if family_skus - (seen | unseen):
            raise ValueError(f"Unrecognized SKUs in family: {family_id}")
        if family_skus & unseen:
            result["unseen_index_test"].extend(siblings)
        else:
            # Siblings can have different visible counts. Stratify by the first source scene.
            buckets[len(min(siblings, key=lambda row: row["scene_id"])["items"])].append(siblings)
    rng = random.Random(seed)
    for bucket in buckets.values():
        rng.shuffle(bucket)
    # Reserve enough families for training before sharing eligible counts across both eval splits.
    n_seen = sum(map(len, buckets.values()))
    remaining = max(0, n_seen - min(35, max(0, n_seen - 2)))
    targets = {"val_dev": round(remaining * 0.625), "locked_test": remaining - round(remaining * 0.625)}
    allocated = Counter()
    while any(buckets[n] for n in range(1, 6)) and any(targets.values()):
        split, count = min(
            ((split, n) for split in targets if targets[split] for n in range(1, 6) if buckets[n]),
            key=lambda pair: (
                allocated[pair] / (5 if pair[0] == "locked_test" else 8), -len(buckets[pair[1]]), pair,
            ),
        )
        result[split].extend(buckets[count].pop())
        allocated[split, count] += 1
        targets[split] -= 1
    for families_in_count in buckets.values():
        for siblings in families_in_count:
            result["photoreal_train"].extend(siblings)
    return {key: sorted(items, key=lambda row: row["scene_id"]) for key, items in result.items()}


def copy_asset(src, dst):
    if dst.exists() and sha256(src) == sha256(dst):
        return
    write_bytes(dst, src.read_bytes())


def load_rows(sources, root):
    rows = []
    for scene, original in sources:
        annotation = read_json(root / "annotations" / f"{scene['scene_id']}.json")
        digest = sha256(original)
        if annotation["image_sha256"] != digest or annotation["annotation_version"] != ANNOTATION_VERSION:
            raise ValueError(f"Stale annotation for {scene['scene_id']}")
        path = Path("images") / scene["source"] / original.name
        copy_asset(original, root / path)
        rows.append({
            **{field: scene[field] for field in ("scene_id", "family_id", "source", "background", "angle_deg")},
            "image_path": path.as_posix(), "image_sha256": digest,
            "planned_skus": scene["skus"], "items": annotation["items"],
        })
    return rows


def build_benchmark(sources, root, manifest_path, references, seen, unseen):
    rows = load_rows(sources, root)
    partition = partition_families(rows, seen, unseen)
    if len({row["family_id"] for row in rows}) != 145 or Counter(row["source"] for row in rows) != {
        "banana": 45, "lite": 100,
    }:
        raise ValueError("Expected 145 unique source families (45 Banana and 100 Lite)")
    open_coverage = {item["sku_id"] for row in partition["unseen_index_test"] for item in row["items"]} & unseen
    if open_coverage != unseen:
        raise ValueError(f"Missing visible unseen products: {sorted(unseen - open_coverage)}")
    splits = {}
    for name, members in partition.items():
        relative = Path("splits") / f"{name}.json"
        write_json(root / relative, members)
        splits[name] = {
            "path": relative.as_posix(),
            "sha256": sha256(root / relative),
            "family_ids": sorted({row["family_id"] for row in members}),
            "item_count_histogram": {str(k): n for k, n in sorted(Counter(len(r["items"]) for r in members).items())},
        }
    if references.resolve() != (root / "references").resolve():
        index = read_json(references / "references_index.json")
        copy_asset(references / "references_index.json", root / "references/references_index.json")
        for record in index["references"]:
            for field in ("raw_path", "cutout_path"):
                relative = Path(record[field])
                if not relative.is_absolute() and ".." not in relative.parts and (references / relative).is_file():
                    copy_asset(references / relative, root / "references" / relative)
    manifest = {
        "schema_version": 1, "split_seed": 42, "seen_skus": sorted(seen), "unseen_skus": sorted(unseen),
        "family_count": 145, "eval_harness_sha256": sha256(Path(__file__).with_name("eval_harness.py")),
        "annotation": {
            "model": ANNOTATOR, "version": ANNOTATION_VERSION,
            "method": "Independent machine-generated labels using Florence-2 boxes and CLIP reference matching against the scene plan. Labels are not human-verified.",
        },
        "splits": splits,
    }
    write_json(manifest_path, manifest)
    lock = manifest_path.with_suffix(".sha256")
    write_bytes(lock, f"{sha256(manifest_path)}  {manifest_path.name}\n".encode())
    return manifest


def upload(root, manifest):
    from huggingface_hub import CommitOperationAdd, HfApi

    archive = root / "autoresearch_benchmark.tar.gz"
    with tarfile.open(archive, "w:gz", compresslevel=5) as tar:
        for directory in ("splits", "images", "references", "annotations"):
            tar.add(root / directory, arcname=directory)
        for file in (manifest, manifest.with_suffix(".sha256")):
            tar.add(file, arcname=file.name)
    api = HfApi()
    try:
        receipt = api.create_commit(
            repo_id=HF_REPO, repo_type="dataset", commit_message="Publish v4 vision autoresearch benchmark",
            operations=[CommitOperationAdd(path_in_repo=f"{HF_DIR}/{p.name}", path_or_fileobj=p)
                        for p in (archive, manifest, manifest.with_suffix(".sha256"))],
        )
    except Exception as exc:
        print(f"HF upload unavailable: {type(exc).__name__}: {exc}", file=sys.stderr)
        return
    info = {"revision": receipt.oid, "commit_url": receipt.commit_url,
            "archive_url": f"https://huggingface.co/datasets/{HF_REPO}/resolve/{receipt.oid}/{HF_DIR}/{archive.name}"}
    write_json(root / "upload_receipt.json", info)
    print(json.dumps(info, indent=2))


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--root", type=Path, default=ROOT)
    parser.add_argument("--banana", type=Path, default=BANANA)
    parser.add_argument("--references", type=Path, default=REFERENCES)
    parser.add_argument("--manifest", type=Path, default=MANIFEST)
    parser.add_argument("--annotate", action="store_true", help="Fill missing annotations with independent local models.")
    parser.add_argument("--banana-only", action="store_true", help="Annotate legacy sources while Lite generates.")
    parser.add_argument("--annotation-threads", type=int, default=6)
    parser.add_argument("--upload", action="store_true")
    args = parser.parse_args()
    if args.banana_only and (not args.annotate or args.upload):
        parser.error("--banana-only requires --annotate and cannot be uploaded")
    from ml.autoresearch.eval_harness import verify_integrity

    if args.manifest.exists() and not args.banana_only:
        verify_integrity(args.manifest, args.root)
        if args.upload:
            upload(args.root, args.manifest)
        return
    lite = args.root / "lite_100"
    plan = read_json(lite / "scene_plan.json")
    catalog, _ = v3.load_catalog()
    seen, unseen = set(plan["seen_skus"]), set(plan["unseen_skus"])
    if plan["scenes"] != build_plan(seen, unseen):
        raise ValueError("Lite source plan differs from the deterministic submission plan")
    banana = source_scenes(args.banana / "scene_plan.json", args.banana / "raw", "banana")
    sources = banana if args.banana_only else banana + source_scenes(lite / "scene_plan.json", lite, "lite")
    if missing := [s["scene_id"] for s, path in sources if not path.is_file()]:
        raise FileNotFoundError(f"Missing source images: {', '.join(missing)}")
    if args.annotate:
        annotate(sources, args.root, catalog, unseen, args.references, args.annotation_threads)
    if not args.banana_only:
        manifest = build_benchmark(sources, args.root, args.manifest, args.references, seen, unseen)
        verify_integrity(args.manifest, args.root)
        print(json.dumps({k: v["item_count_histogram"] for k, v in manifest["splits"].items()}, indent=2))
        if args.upload:
            upload(args.root, args.manifest)


if __name__ == "__main__":
    main()
