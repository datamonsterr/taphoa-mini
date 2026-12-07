#!/usr/bin/env python3
"""Reproducible Kaggle retail/grocery dataset downloader for taphoa-mini ML EDA.

Downloads the curated set of 5 reasonably-sized (~1.24 GB total) Kaggle retail
and grocery datasets into ``ml/.cache/kaggle/<slug>/`` (gitignored).

Usage:
    source ~/.profile
    ml/.venv/bin/python ml/scripts/fetch_kaggle_datasets.py
    ml/.venv/bin/python ml/scripts/fetch_kaggle_datasets.py --only retail-product-dataset
"""

from __future__ import annotations

import argparse
import json
import os
import shutil
import subprocess
import sys
from pathlib import Path
from typing import TypedDict


class DatasetSpec(TypedDict):
    slug: str
    kaggle_ref: str
    title: str
    task_type: str
    approx_mb: int
    rationale: str


DATASETS: list[DatasetSpec] = [
    {
        "slug": "supermarket-shelves-dataset",
        "kaggle_ref": "humansintheloop/supermarket-shelves-dataset",
        "title": "Supermarket Shelves Dataset",
        "task_type": "detection_segmentation",
        "approx_mb": 138,
        "rationale": "Dense real-world retail shelf scenes with per-product annotations; ideal for class-agnostic detector pretraining.",
    },
    {
        "slug": "grocery-shelves",
        "kaggle_ref": "unidpro/grocery-shelves",
        "title": "Grocery Shelves Dataset",
        "task_type": "detection",
        "approx_mb": 37,
        "rationale": "Compact shelf bounding-box dataset (XML annotations) for dense multi-item shelf localization analysis.",
    },
    {
        "slug": "retail-product-dataset",
        "kaggle_ref": "hafizyusufheraldi/retail-product-dataset",
        "title": "Retail Product Dataset (SEA / Indonesian Convenience)",
        "task_type": "detection",
        "approx_mb": 15,
        "rationale": "Southeast Asian convenience-store packaged products (Pascal VOC XML) with strong visual similarity to VN tap hoa SKUs.",
    },
    {
        "slug": "iranian-snack-and-chips-detection-yolo",
        "kaggle_ref": "halfbloodhamed/iranian-snack-and-chips-detection-yolo-format",
        "title": "Iranian Snack & Chips Detection (YOLO Format)",
        "task_type": "detection",
        "approx_mb": 170,
        "rationale": "Ready-to-train YOLO-format packaged snack/pouch detection dataset with train/valid/test splits.",
    },
    {
        "slug": "grocery-image-classification-104-classes",
        "kaggle_ref": "mdsifatullahsheikh/grocery-image-classification-104-classes",
        "title": "Grocery Image Classification: 104 Classes",
        "task_type": "classification",
        "approx_mb": 878,
        "rationale": "Fine-grained 104-class grocery classification dataset useful for embedder metric-learning pretraining and hard negatives.",
    },
]


def ensure_kaggle_auth() -> str:
    kaggle_bin = shutil.which("kaggle")
    if not kaggle_bin:
        venv_kaggle = Path(__file__).resolve().parents[1] / ".venv" / "bin" / "kaggle"
        if venv_kaggle.exists():
            kaggle_bin = str(venv_kaggle)
        else:
            sys.exit("Error: 'kaggle' CLI not found on PATH or in ml/.venv/bin.")

    if not os.environ.get("KAGGLE_API_TOKEN") and not (
        Path.home() / ".kaggle" / "kaggle.json"
    ).exists():
        print(
            "Warning: KAGGLE_API_TOKEN is not set and ~/.kaggle/kaggle.json was not found. "
            "Run `source ~/.profile` before running this script.",
            file=sys.stderr,
        )
    return kaggle_bin


def download_dataset(kaggle_bin: str, spec: DatasetSpec, cache_root: Path, force: bool) -> dict:
    dest = cache_root / spec["slug"]
    marker = dest / ".download_complete.json"
    if marker.exists() and not force:
        print(f"[skip] {spec['slug']} already downloaded at {dest}")
        return json.loads(marker.read_text(encoding="utf-8"))

    dest.mkdir(parents=True, exist_ok=True)
    cmd = [
        kaggle_bin,
        "datasets",
        "download",
        "-d",
        spec["kaggle_ref"],
        "-p",
        str(dest),
        "--unzip",
    ]
    print(f"[download] {spec['kaggle_ref']} -> {dest} (~{spec['approx_mb']} MB)")
    subprocess.run(cmd, check=True)

    # Compute actual size on disk
    total_bytes = sum(p.stat().st_size for p in dest.rglob("*") if p.is_file())
    meta = {
        **spec,
        "local_path": str(dest),
        "downloaded_bytes": total_bytes,
        "downloaded_mb": round(total_bytes / (1024 * 1024), 2),
    }
    marker.write_text(json.dumps(meta, indent=2), encoding="utf-8")
    print(f"[done] {spec['slug']}: {meta['downloaded_mb']} MB")
    return meta


def main() -> None:
    parser = argparse.ArgumentParser(description="Download curated Kaggle retail datasets.")
    parser.add_argument(
        "--cache-dir",
        type=Path,
        default=Path(__file__).resolve().parents[1] / ".cache" / "kaggle",
        help="Destination cache directory (default: ml/.cache/kaggle)",
    )
    parser.add_argument(
        "--only",
        nargs="+",
        choices=[d["slug"] for d in DATASETS],
        help="Download only the specified dataset slug(s).",
    )
    parser.add_argument("--force", action="store_true", help="Re-download even if cached.")
    args = parser.parse_args()

    kaggle_bin = ensure_kaggle_auth()
    args.cache_dir.mkdir(parents=True, exist_ok=True)

    selected = [d for d in DATASETS if not args.only or d["slug"] in args.only]
    manifest: list[dict] = []
    for spec in selected:
        manifest.append(download_dataset(kaggle_bin, spec, args.cache_dir, args.force))

    manifest_path = args.cache_dir / "manifest.json"
    manifest_path.write_text(json.dumps(manifest, indent=2), encoding="utf-8")
    total_mb = sum(m["downloaded_mb"] for m in manifest)
    print(f"\nAll {len(manifest)} dataset(s) ready. Total extracted size: {total_mb:.1f} MB")
    print(f"Manifest saved to: {manifest_path}")


if __name__ == "__main__":
    main()
