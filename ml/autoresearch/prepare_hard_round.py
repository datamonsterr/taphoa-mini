#!/usr/bin/env python3
"""Lock a cumulative hard-round manifest and split files alongside Round 1."""

from __future__ import annotations

import argparse
import fcntl
import hashlib
import json
import sys
from collections import Counter
from pathlib import Path

from PIL import Image

if not __package__:
    sys.path.insert(0, str(Path(__file__).resolve().parents[2]))

from ml.autoresearch import eval_harness as eh
from ml.autoresearch.annotate_hard_round import ANNOTATION_VERSION, MIN_VISIBLE
from ml.autoresearch.generate_hard_round import (
    ROUND_SIZE,
    ROUNDS,
    round_directory,
    scene_ids,
)
from ml.autoresearch.generate_lite_100 import read_json, write_bytes


def visibility_bucket(fraction):
    if fraction is None:
        return "unknown"
    if type(fraction) not in (int, float) or not 0 <= fraction <= 1:
        raise ValueError(f"Invalid visible fraction: {fraction}")
    if fraction < 0.20:
        return "0-20%"
    if fraction < 0.40:
        return "20-40%"
    return "40-60%" if fraction <= 0.60 else ">60%"


def hard_rows(number, root, allowed_skus):
    directory = round_directory(root, number)
    plan = read_json(directory / "scene_plan.json")
    if plan["benchmark_round"] != number or [
        scene["scene_id"] for scene in plan["scenes"]
    ] != scene_ids(number):
        raise ValueError(f"Unexpected scene IDs in Round {number}")
    for index, scene in enumerate(plan["scenes"]):
        key = scene["scene_id"]
        if scene["family_id"] != key:
            raise ValueError(f"Expected a unique family ID matching {key}")
        image = directory / f"{key}.jpg"
        digest = eh.sha256_file(image)
        label = read_json(directory / "annotations" / f"{key}.json")
        if (
            label["annotation_version"] != ANNOTATION_VERSION
            or label["scene_id"] != key
            or label["image_sha256"] != digest
        ):
            raise ValueError(f"Stale or incompatible annotation for {key}")
        with Image.open(image) as photo:
            width, height = photo.size
        planned = set(scene["skus"])
        if not 3 <= len(planned) == len(scene["skus"]) <= 7 or planned - allowed_skus:
            raise ValueError(f"Invalid planned SKUs for {key}")
        items = []
        seen = set()
        for item in label["items"]:
            x1, y1, x2, y2 = item["bbox"]
            sku, fraction = item["sku_id"], item.get("visible_fraction")
            bucket = visibility_bucket(fraction)
            if (
                sku not in planned
                or sku in seen
                or (fraction is not None and fraction < MIN_VISIBLE)
                or not (0 <= x1 < x2 <= width and 0 <= y1 < y2 <= height)
            ):
                raise ValueError(f"Invalid modal annotation for {key}: {item}")
            seen.add(sku)
            items.append(
                {
                    "sku_id": sku,
                    "bbox": item["bbox"],
                    "visible_fraction": fraction,
                    "visibility_bucket": bucket,
                }
            )
        row = {
            "scene_id": key,
            "family_id": scene["family_id"],
            "source": "lite",
            "benchmark_round": number,
            "background": scene["background"],
            "angle_deg": scene["angle_deg"],
            "image_path": image.relative_to(root).as_posix(),
            "image_sha256": digest,
            "planned_skus": scene["skus"],
            "items": items,
            "qa_flags": label["qa_flags"],
        }
        # The plan cycles through the five basket sizes. Hold out 8 of each size.
        yield "val_dev" if (index // 5) % 5 < 3 else "locked_test", row


def json_bytes(value):
    return (
        json.dumps(value, indent=2, ensure_ascii=False, sort_keys=True) + "\n"
    ).encode()


def build_manifest(number, root, base_manifest, output_dir):
    if number not in ROUNDS:
        raise ValueError("Expected curriculum round 2–5")
    output = output_dir / f"benchmark_manifest_r{number}.json"
    if output.resolve() == base_manifest.resolve():
        raise ValueError("The base manifest must differ from the versioned output")
    base = eh.verify_integrity(base_manifest, root)
    rows = {
        name: list(eh.load_split(root, base, name, unlock_test=(name == "locked_test")))
        for name in eh.SPLITS
    }
    base_rows = [row for members in rows.values() for row in members]
    if {row["scene_id"] for row in base_rows if row["source"] == "lite"} != set(
        scene_ids(1)
    ):
        raise ValueError("Round 1 must contain the original 100 Lite scene IDs")
    families = {row["family_id"] for row in base_rows}
    ids = {row["scene_id"] for row in base_rows}
    image_hashes = {row["image_sha256"] for row in base_rows if "image_sha256" in row}
    new_rows = []
    previous_partitions = {}
    for previous in range(2, number + 1):
        if previous > 2:
            previous_path = output_dir / f"benchmark_manifest_r{previous - 1}.json"
            if previous_path.is_file():
                previous_partitions[previous_path] = {
                    name: list(members) for name, members in rows.items()
                }
        for split, row in hard_rows(previous, root, set(base["seen_skus"])):
            if row["scene_id"] in ids or row["family_id"] in families:
                raise ValueError(f"Duplicate scene or family: {row['scene_id']}")
            if row["image_sha256"] in image_hashes:
                raise ValueError(f"Duplicate benchmark image: {row['scene_id']}")
            ids.add(row["scene_id"])
            families.add(row["family_id"])
            image_hashes.add(row["image_sha256"])
            rows[split].append(row)
            new_rows.append(row)

    payloads = {}
    splits = {}
    for name, members in rows.items():
        members.sort(key=lambda row: row["scene_id"])
        path = Path("splits") / f"r{number}" / f"{name}.json"
        data = json_bytes(members)
        payloads[eh._relative_path(root, path.as_posix())] = data
        splits[name] = {
            "path": path.as_posix(),
            "sha256": hashlib.sha256(data).hexdigest(),
            "family_ids": sorted({row["family_id"] for row in members}),
            "item_count_histogram": dict(
                Counter(str(len(row["items"])) for row in members)
            ),
        }
    dropped_visibility = {
        (row["scene_id"], flag["sku_id"]): visibility_bucket(
            flag.get("visible_fraction")
        )
        for row in new_rows
        for flag in row["qa_flags"]
        if flag["reason"] == "below_visibility_threshold"
    }
    manifest = base | {
        "benchmark_round": number,
        "cumulative_lite_scene_count": number * ROUND_SIZE,
        "scene_count": len(base_rows) + len(new_rows),
        "family_count": len(families),
        "legacy_scene_count": len(base_rows) - ROUND_SIZE,
        "base_manifest_sha256": eh.sha256_file(base_manifest),
        "hard_round_annotation": {
            "version": ANNOTATION_VERSION,
            "geometry": "modal_xyxy",
            "visibility_basis": "visible_fraction_of_full_projected_product_area",
            "minimum_visible_fraction": MIN_VISIBLE,
            "target_occlusion_fraction": [0.5, 0.6],
        },
        "visibility_bucket_histogram": dict(
            Counter(
                (
                    item["visibility_bucket"]
                    for row in new_rows
                    for item in row["items"]
                ),
                **{
                    bucket: 0
                    for bucket in ("0-20%", "20-40%", "40-60%", ">60%", "unknown")
                },
            )
        ),
        "hard_scenes_with_qa_flags": sum(bool(row["qa_flags"]) for row in new_rows),
        "dropped_visibility_bucket_histogram": dict(
            Counter(dropped_visibility.values())
        ),
        "qa_flag_histogram": dict(
            Counter(flag["reason"] for row in new_rows for flag in row["qa_flags"])
        ),
        "splits": splits,
    }

    data = json_bytes(manifest)
    payloads[output] = data
    payloads[output.with_suffix(".sha256")] = (
        f"{hashlib.sha256(data).hexdigest()}  {output.name}\n".encode()
    )
    output_dir.mkdir(parents=True, exist_ok=True)
    with (output_dir / ".hard_manifest.lock").open("a") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        for path, partitions in previous_partitions.items():
            prior = eh.verify_integrity(path, root)
            if any(
                sorted(members, key=lambda row: row["scene_id"])
                != eh.load_split(root, prior, name, unlock_test=(name == "locked_test"))
                for name, members in partitions.items()
            ):
                raise ValueError(f"Earlier-round content differs from {path}")
        for path, content in payloads.items():
            if path.exists() and path.read_bytes() != content:
                raise ValueError(f"Existing versioned artifact differs: {path}")
        for path, content in payloads.items():
            if not path.exists():
                write_bytes(path, content)
    return output


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--round", type=int, choices=ROUNDS, required=True)
    parser.add_argument("--root", type=Path, default=eh.BENCHMARK_ROOT)
    parser.add_argument("--base-manifest", type=Path, default=eh.MANIFEST)
    parser.add_argument(
        "--output-dir", type=Path, help="Defaults to the benchmark root"
    )
    args = parser.parse_args(argv)
    path = build_manifest(
        args.round, args.root, args.base_manifest, args.output_dir or args.root
    )
    eh.verify_integrity(path, args.root)
    print(path)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
