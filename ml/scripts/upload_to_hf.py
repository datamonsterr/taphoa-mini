#!/usr/bin/env python3
"""Upload the 100-SKU Vietnamese tạp hóa dataset and model checkpoints to HuggingFace Hub.

Supports three workflows:
  1. ``--upload-dataset``:
     Packages dereferenced tarballs (detector, embedder, world_vn_filtered) plus
     unpacked JSON metadata & HF Dataset Card and uploads to
     ``datamonsterr/taphoa-vn-100sku-dataset`` (private by default).
  2. ``--upload-v1-models``:
     Initializes ``datamonsterr/taphoa-vn-recognition-models`` (private by default)
     with a structured Model Card, ``experiments/index.json``, V1 metrics & charts,
     and any available local V1 weights (e.g. ``/tmp/taphoa_artifacts/best_detector.pt``).
  3. ``--upload-checkpoint <dir> --run-id <id>``:
     Colab-friendly incremental uploader for Wave 4B (#490+) experiments. Uploads
     ``.pt`` / LoRA adapters / ``.onnx`` / ``metrics.json`` to
     ``experiments/<run_id>/`` and updates ``experiments/index.json`` on the Hub.
  4. ``--upload-autoresearch-benchmark``:
     Publishes the locked benchmark and iter_003 ONNX pair to pinned paths in
     the private dataset and model repositories, then records their revisions.

Security:
  Uses ``huggingface_hub.HfApi()`` default authentication (``~/.cache/huggingface/token``
  or ``HF_TOKEN`` environment variable). Never prints or logs any token.
"""

from __future__ import annotations

import argparse
import csv
import datetime as dt
import hashlib
import json
import shutil
import subprocess
import sys
import tempfile
from pathlib import Path
from typing import Any

from huggingface_hub import CommitOperationAdd, HfApi, hf_hub_download
from huggingface_hub.utils import EntryNotFoundError, HfHubHTTPError

REPO_ROOT = Path(__file__).resolve().parents[2]
DEFAULT_CACHE_ROOT = Path("/home/dat/.cache/taphoa-ml")
DEFAULT_DATASET_REPO = "datamonsterr/taphoa-vn-100sku-dataset"
DEFAULT_MODEL_REPO = "datamonsterr/taphoa-vn-recognition-models"
DEFAULT_V1_DETECTOR_PT = Path("/tmp/taphoa_artifacts/best_detector.pt")
DEFAULT_AUTORESEARCH_BENCHMARK = Path.home() / ".cache" / "taphoa-ml" / "autoresearch_benchmark"
AUTORESEARCH_MODELS = {
    "detector": "experiments/D1_v3_yolo11n_photoreal/D1_v3_yolo11n_photoreal.onnx",
    "embedder": "experiments/E10_v3_siglip2_b16_224_photoreal/E10_v3_siglip2_b16_224_photoreal.onnx",
}
AUTORESEARCH_MODEL_PATHS = {
    "detector": "autoresearch/iter_003/D1_v3_yolo11n_photoreal.onnx",
    "embedder": "autoresearch/iter_003/E10_v3_siglip2_b16_224_photoreal.onnx",
}


def _utc_now_iso() -> str:
    return dt.datetime.now(dt.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def _load_json(path: Path) -> dict[str, Any]:
    return json.loads(path.read_text(encoding="utf-8"))


def _pack_deref_tarball(src_dir: Path, out_tar_gz: Path) -> int:
    """Create a dereferenced .tar.gz (-chzf) using system tar for speed & low RAM."""
    if not src_dir.exists():
        raise FileNotFoundError(f"Source directory not found: {src_dir}")
    out_tar_gz.parent.mkdir(parents=True, exist_ok=True)
    cmd = [
        "tar",
        "-chzf",
        str(out_tar_gz),
        "-C",
        str(src_dir.parent),
        src_dir.name,
    ]
    subprocess.run(cmd, check=True)
    return out_tar_gz.stat().st_size


def _build_dataset_card(build_summary: dict[str, Any], archive_sizes: dict[str, int]) -> str:
    det = build_summary["detector"]
    emb = build_summary["embedder"]
    tiers = emb["train_by_tier"]

    def _mb(n_bytes: int) -> str:
        return f"{n_bytes / (1024 * 1024):.1f} MB"

    return f"""---
pretty_name: Vietnamese Tạp Hóa 100-SKU Retail Detection & Metric-Learning Dataset
tags:
  - object-detection
  - image-retrieval
  - metric-learning
  - retail
  - vietnam
  - yolo
  - open-set
task_categories:
  - object-detection
  - image-feature-extraction
language:
  - vi
  - en
size_categories:
  - 1K<n<10K
license: other
---

# Vietnamese *Tạp Hóa* 100-SKU Retail Dataset (`taphoa-vn-100sku-dataset`)

Private research & engineering archive for the **taphoa-mini** Vietnamese convenience-store (*tạp hóa*) visual checkout recognition system (Epic `#481`, Archive `#489`).

> **License & Usage Notice (Private Repository)**: This dataset combines original Vietnamese retail reference photography, programmatic synthetic checkout scenes, and Vietnamese-filtered subsets of third-party academic/open retail benchmarks (RPC Checkout, SKU-110K, Open Food Facts SEA, Freiburg Groceries, GroceryStore). Because several upstream sources carry non-commercial or research-only terms, this repository is intentionally kept **private** under `datamonsterr` for internal R&D and model evaluation only.

## 1. Canonical 100-SKU Split & Integrity Gates

- **Total Canonical SKUs**: `100` Vietnamese *tạp hóa* products across 5 retail categories (`beverages`, `instant_noodles_ready`, `snacks_biscuits_candy`, `condiments_pantry`, `household_personal`).
- **Leakage-Free 85 / 15 Split** (`sku_splits.json`, deterministic `seed=42`):
  - **85 Seen SKUs**: Used for Detector training, Embedder metric-learning training, and A1 Seen retrieval evaluation (preserves 32 Vietnamese look-alike families such as Coca-Cola Original vs Zero, Hảo Hảo flavors, Nam Ngư vs Chin-Su fish sauces, Vinamilk vs TH True Milk cartons, Vietnamese beer cans).
  - **15 Held-Out Open-Set SKUs** (3 per category): Strictly excluded from all detector training, embedder training, and global brand crops (`{emb["excluded_openset_brand_crops"]}` conflicting global brand crops excluded; `0` SKU leakage; `0` duplicate pixel hashes).
- **Real Photo Coverage**: `70 / 100` SKUs have real Vietnamese retail reference photos (`236` real refs + `33` procedural fallback refs).

## 2. Dataset Composition

### Track A — Class-Agnostic Product Detector (`archives/detector.tar.gz`, `{_mb(archive_sizes.get("detector.tar.gz", 0))}`)

| Split | VN Synthetic | Real RPC Checkout | Real SKU-110K Shelves | Total Images | YAML |
| :--- | ---: | ---: | ---: | ---: | :--- |
| **Train (Stage 1 Joint)** | {det["train"]["vn_synth"]:,} | {det["train"]["rpc"]:,} | {det["train"]["sku110k"]:,} | **{det["train"]["total"]:,}** | `detector/data_stage1.yaml` |
| **Train (Stage 2 Checkout)** | {det["train"]["vn_synth"]:,} | {det["train"]["rpc"]:,} | 0 | **{det["stage2_train_total"]:,}** | `detector/data_stage2.yaml` |
| **Val (In-Domain)** | {det["val"]["vn_synth"]:,} | {det["val"]["rpc"]:,} | {det["val"]["sku110k"]:,} | **{det["val"]["total"]:,}** | `detector/data_stage1.yaml` |
| **Test (In-Domain)** | {det["test"]["vn_synth"]:,} | {det["test"]["rpc"]:,} | {det["test"]["sku110k"]:,} | **{det["test"]["total"]:,}** | `detector/data_stage1.yaml` |
| **Test (Open-Set 15 Unseen)** | {det["openset_test"]["vn_synth_unseen_15"]:,} | 0 | 0 | **{det["openset_test"]["total"]:,}** | `detector/data_openset_test.yaml` |

Also includes `detector/multiclass/` (`nc={det["multiclass_nc"]}` Seen VN SKU classes) for end-to-end checkout evaluation and multiclass ablation.

### Track B — Metric-Learning Embedder (`archives/embedder.tar.gz`, `{_mb(archive_sizes.get("embedder.tar.gz", 0))}`)

- **Training Pool (`embedder/train_manifest.jsonl`)**: `{emb["train_manifest_total"]:,}` crops across 4 weighted tiers:
  - `vn_seen_ref`: `{tiers["vn_seen_ref"]:,}` (weight `1.0`)
  - `vn_seen_synth`: `{tiers["vn_seen_synth"]:,}` (weight `1.0`)
  - `exact_vn_brand`: `{tiers["exact_vn_brand"]:,}` (weight `0.6`)
  - `vn_equivalent`: `{tiers["vn_equivalent"]:,}` (weight `0.3`)
- **A1 Seen Benchmark** (`a1_seen/manifest.json`): `{emb["a1_seen"]["num_skus"]}` SKUs, `{emb["a1_seen"]["num_references"]}` references, `{emb["a1_seen"]["num_queries"]}` queries.
- **A1 Open-Set Benchmark** (`a1_openset/manifest.json`): `{emb["a1_openset"]["num_skus"]}` unseen SKUs, `{emb["a1_openset"]["num_references"]}` references, `{emb["a1_openset"]["num_queries"]}` enrolled queries + `{emb["a1_openset"]["num_unknown_queries"]}` unknown-rejection queries.

### World VN-Filtered Auxiliary Pool (`archives/world_vn_filtered.tar.gz`, `{_mb(archive_sizes.get("world_vn_filtered.tar.gz", 0))}`)

Contains the curated `world_vn_filtered/` detector scenes, embedder crops, `manifest.jsonl`, and `funnel_stats.json` filtered via `world_vn_filter_taxonomy.json`.

## 3. Fast Colab Download (10-Second Unpack)

All symlinks are dereferenced inside the `.tar.gz` archives so Colab/GPU runners can fetch the dataset in 2 HTTP calls instead of thousands of small file requests:

```python
from pathlib import Path
import tarfile
from huggingface_hub import hf_hub_download

REPO_ID = "{DEFAULT_DATASET_REPO}"
DEST = Path("/content/taphoa_dataset")
DEST.mkdir(parents=True, exist_ok=True)

for name in ("detector.tar.gz", "embedder.tar.gz"):
    tar_path = hf_hub_download(repo_id=REPO_ID, filename=f"archives/{{name}}", repo_type="dataset")
    with tarfile.open(tar_path, "r:gz") as tf:
        tf.extractall(DEST)

for meta in ("sku_splits.json", "build_summary.json", "catalog_100_vn_skus.json"):
    p = hf_hub_download(repo_id=REPO_ID, filename=meta, repo_type="dataset")
    (DEST / meta).write_bytes(Path(p).read_bytes())
```

_Last updated: {_utc_now_iso()}_

<!-- autoresearch-benchmark:start -->
## Locked autoresearch benchmark

CI uses the immutable benchmark snapshot in `autoresearch/benchmark.tar.gz`. It contains
`autoresearch_benchmark/` scene splits and the `references_100_v2/` seen/unseen galleries.
The adjacent `autoresearch/benchmark_manifest.json` and `.sha256` lock the evaluation data.
The SHA-256 file is checked before evaluation; private access requires an HF read token.
<!-- autoresearch-benchmark:end -->
"""


def _build_v1_index(
    detector_metrics: dict[str, Any],
    embedder_metrics: dict[str, Any],
    e2e_metrics: dict[str, Any],
    onnx_parity: dict[str, Any],
    v1_det_uploaded: bool,
) -> dict[str, Any]:
    experiments: list[dict[str, Any]] = []

    for run_id, r in detector_metrics.get("runs", {}).items():
        chk_files: list[str] = []
        note = "V1 Colab training artifact (metrics & ONNX parity archived in experiments/v1_metrics/)"
        if run_id == "D2_yolo11s_nc1_tuned" and v1_det_uploaded:
            chk_files = ["experiments/D2_yolo11s_nc1_tuned/best_detector.pt"]
            note = "V1 best detector PyTorch checkpoint uploaded alongside metrics"
        experiments.append({
            "run_id": run_id,
            "wave": "V1",
            "track": "detector",
            "architecture": r.get("model"),
            "mode": r.get("mode"),
            "metrics": {
                "checkout_mAP50": r.get("checkout_test", {}).get("mAP50"),
                "checkout_mAP50_95": r.get("checkout_test", {}).get("mAP50_95"),
                "checkout_precision": r.get("checkout_test", {}).get("precision_at_50"),
                "checkout_recall": r.get("checkout_test", {}).get("recall_at_50"),
                "in_domain_mAP50": r.get("in_domain_test", {}).get("mAP50"),
                "in_domain_small_recall": r.get("in_domain_test", {}).get("small_item_recall_at_50"),
                "openset_mAP50": r.get("openset_test", {}).get("mAP50"),
                "openset_precision": r.get("openset_test", {}).get("precision_at_50"),
                "openset_recall": r.get("openset_test", {}).get("recall_at_50"),
            },
            "onnx_parity": onnx_parity.get("detectors", {}).get(run_id),
            "checkpoint_files": chk_files,
            "notes": note,
            "updated_at": _utc_now_iso(),
        })

    for run_id, r in embedder_metrics.get("runs", {}).items():
        seen = r.get("eval", {}).get("seen", {})
        oset = r.get("eval", {}).get("openset", {})
        experiments.append({
            "run_id": run_id,
            "wave": "V1",
            "track": "embedder",
            "architecture": r.get("model"),
            "metrics": {
                "seen_top1": seen.get("top1"),
                "seen_top5": seen.get("top5"),
                "seen_map5": seen.get("map5"),
                "lookalike_top1": seen.get("lookalike_top1"),
                "mean_margin": seen.get("margin_stats", {}).get("mean_margin"),
                "openset_top1": oset.get("top1"),
                "unknown_auroc": oset.get("unknown_auroc"),
            },
            "onnx_parity": onnx_parity.get("embedder") if run_id == embedder_metrics.get("best_embedder_key") else None,
            "checkpoint_files": [],
            "notes": "V1 Colab run; full metrics & 2D PCA archived in experiments/v1_metrics/embedder_metrics.json",
            "updated_at": _utc_now_iso(),
        })

    for run_id, r in e2e_metrics.get("runs", {}).items():
        experiments.append({
            "run_id": run_id,
            "wave": "V1",
            "track": "end_to_end",
            "architecture": r.get("pipeline"),
            "metrics": {
                "detector_box_precision_at_50": r.get("detector_box_precision_at_50"),
                "detector_box_recall_at_50": r.get("detector_box_recall_at_50"),
                "matched_box_top1_accuracy": r.get("matched_box_top1_accuracy"),
                "checkout_precision": r.get("checkout_precision"),
                "checkout_recall": r.get("checkout_recall"),
                "checkout_f1": r.get("checkout_f1"),
                "projected_4vcpu_5crop_scan_ms": r.get("projected_4vcpu_5crop_scan_ms"),
            },
            "onnx_parity": None,
            "checkpoint_files": [],
            "notes": "End-to-end 180-scene checkout benchmark",
            "updated_at": _utc_now_iso(),
        })

    return {
        "schema_version": 1,
        "dataset_repo": DEFAULT_DATASET_REPO,
        "updated_at": _utc_now_iso(),
        "experiments": experiments,
    }


def _build_model_card(index_data: dict[str, Any]) -> str:
    rows = []
    for exp in index_data.get("experiments", []):
        m = exp.get("metrics", {})
        if exp["track"] == "detector":
            summary = (
                f"Checkout mAP50={m.get('checkout_mAP50')}, "
                f"OpenSet R={m.get('openset_recall')}, "
                f"Small R={m.get('in_domain_small_recall')}"
            )
        elif exp["track"] == "embedder":
            summary = (
                f"Seen@1={m.get('seen_top1')}, "
                f"LA@1={m.get('lookalike_top1')}, "
                f"OpenSet@1={m.get('openset_top1')}, "
                f"AUROC={m.get('unknown_auroc')}"
            )
        else:
            summary = (
                f"Checkout F1={m.get('checkout_f1')}, "
                f"Matched@1={m.get('matched_box_top1_accuracy')}, "
                f"5-crop={m.get('projected_4vcpu_5crop_scan_ms')}ms"
            )
        rows.append(f"| `{exp['run_id']}` | `{exp['wave']}` | `{exp['track']}` | {exp.get('architecture', '')} | {summary} |")
    table = "\n".join(rows)

    return f"""---
library_name: generic
tags:
  - object-detection
  - metric-learning
  - retail
  - vietnam
  - yolo11
  - siglip2
  - onnx
license: other
datasets:
  - {DEFAULT_DATASET_REPO}
---

# Vietnamese *Tạp Hóa* Visual Recognition Models (`taphoa-vn-recognition-models`)

Private experiment & checkpoint registry for the **taphoa-mini** detect-then-embed retail checkout recognition pipeline (Epic `#481`, Archive `#489`, V2 Tuning `#490`).

## Repository Layout

- `experiments/index.json`: Machine-readable registry of every experiment run (`run_id`, `wave`, `track`, `architecture`, `metrics`, `onnx_parity`, `checkpoint_files`).
- `experiments/v1_metrics/`: V1 JSON metrics (`detector_metrics.json`, `embedder_metrics.json`, `end_to_end_metrics.json`, `onnx_parity.json`), `model_comparison.md`, and comparison charts.
- `experiments/<run_id>/`: Per-run checkpoints (`.pt`, PEFT LoRA adapters, `.onnx` opset 17, `metrics.json`, configs) uploaded directly from Colab via:

```bash
python ml/scripts/upload_to_hf.py \\
  --upload-checkpoint /content/work/runs/E6_convnext_tiny \\
  --run-id E6_convnext_tiny \\
  --track embedder \\
  --architecture "convnext_tiny + GeM + SubCenterArcFace"
```

## Experiment Registry Summary

| Run ID | Wave | Track | Architecture | Headline Metrics |
| :--- | :---: | :---: | :--- | :--- |
{table}

_Last updated: {_utc_now_iso()}_
"""


def upload_dataset(
    api: HfApi,
    repo_id: str,
    cache_root: Path,
    private: bool = True,
    dry_run: bool = False,
) -> None:
    final_dir = cache_root / "final_dataset"
    world_dir = cache_root / "world_vn_filtered"
    if not final_dir.exists():
        raise FileNotFoundError(f"final_dataset not found at {final_dir}")

    build_summary = _load_json(final_dir / "build_summary.json")

    if not dry_run:
        api.create_repo(repo_id=repo_id, repo_type="dataset", private=private, exist_ok=True)
        print(f"[dataset] Ensured HF dataset repo: https://huggingface.co/datasets/{repo_id} (private={private})")

    staging_root = Path(tempfile.mkdtemp(prefix="taphoa_hf_ds_"))
    archive_sizes: dict[str, int] = {}
    try:
        targets = [
            ("detector.tar.gz", final_dir / "detector"),
            ("embedder.tar.gz", final_dir / "embedder"),
        ]
        if world_dir.exists():
            targets.append(("world_vn_filtered.tar.gz", world_dir))

        for archive_name, src_dir in targets:
            tar_path = staging_root / archive_name
            print(f"[dataset] Packing dereferenced {src_dir} -> {tar_path} ...")
            size_bytes = _pack_deref_tarball(src_dir, tar_path)
            archive_sizes[archive_name] = size_bytes
            print(f"[dataset] Packed {archive_name}: {size_bytes / (1024 * 1024):.1f} MB")
            if not dry_run:
                api.upload_file(
                    path_or_fileobj=str(tar_path),
                    path_in_repo=f"archives/{archive_name}",
                    repo_id=repo_id,
                    repo_type="dataset",
                    commit_message=f"Upload dereferenced {archive_name}",
                )
                print(f"[dataset] Uploaded archives/{archive_name}")
            # Remove tarball immediately after upload to minimize peak /tmp usage
            tar_path.unlink(missing_ok=True)

        # Unpacked top-level metadata files for instant HF UI inspection
        metadata_files: list[tuple[Path, str]] = [
            (REPO_ROOT / "ml/data/catalog_100_vn_skus.json", "catalog_100_vn_skus.json"),
            (REPO_ROOT / "ml/data/world_vn_filter_taxonomy.json", "world_vn_filter_taxonomy.json"),
            (final_dir / "sku_splits.json", "sku_splits.json"),
            (final_dir / "build_summary.json", "build_summary.json"),
            (final_dir / "embedder/a1_seen/manifest.json", "a1_seen/manifest.json"),
            (final_dir / "embedder/a1_openset/manifest.json", "a1_openset/manifest.json"),
            (final_dir / "embedder/train_manifest.jsonl", "embedder/train_manifest.jsonl"),
        ]
        if (world_dir / "funnel_stats.json").exists():
            metadata_files.append((world_dir / "funnel_stats.json", "world_vn_filtered/funnel_stats.json"))

        meta_stage = staging_root / "meta"
        meta_stage.mkdir(parents=True, exist_ok=True)
        for src_file, rel_dest in metadata_files:
            if not src_file.exists():
                print(f"[dataset] WARNING: metadata file missing, skipping: {src_file}")
                continue
            dst = meta_stage / rel_dest
            dst.parent.mkdir(parents=True, exist_ok=True)
            shutil.copy2(src_file, dst)

        readme_text = _build_dataset_card(build_summary, archive_sizes)
        (meta_stage / "README.md").write_text(readme_text, encoding="utf-8")

        if not dry_run:
            api.upload_folder(
                folder_path=str(meta_stage),
                path_in_repo=".",
                repo_id=repo_id,
                repo_type="dataset",
                commit_message="Upload dataset card and unpacked JSON metadata",
            )
            print("[dataset] Uploaded README.md and metadata files.")
        else:
            print("[dataset] Dry run complete; skipped HF API uploads.")
    finally:
        shutil.rmtree(staging_root, ignore_errors=True)
        print(f"[dataset] Cleaned temporary staging dir: {staging_root}")


def upload_autoresearch_benchmark(
    api: HfApi,
    dataset_repo: str,
    model_repo: str,
    benchmark_root: Path,
    private: bool = True,
) -> dict[str, Any]:
    """Publish the locked benchmark and iter_003 ONNX pair as pinned CI inputs."""
    autoresearch = REPO_ROOT / "ml/autoresearch"
    manifest = autoresearch / "benchmark_manifest.json"
    lock = autoresearch / "benchmark_manifest.sha256"
    gallery_root = benchmark_root.parent / "references_100_v2"
    expected = lock.read_text(encoding="utf-8").split()[0]
    actual = hashlib.sha256(manifest.read_bytes()).hexdigest()
    if actual != expected:
        raise ValueError("benchmark_manifest.sha256 does not match benchmark_manifest.json")
    if not benchmark_root.is_dir() or not gallery_root.is_dir():
        raise FileNotFoundError(f"Benchmark or gallery missing: {benchmark_root}, {gallery_root}")
    with (autoresearch / "results.tsv").open(encoding="utf-8", newline="") as ledger_file:
        ledger_row = next(
            (row for row in csv.DictReader(ledger_file, delimiter="\t") if row["iteration"] == "iter_003_postproc_pad0_rerank_bg45"),
            None,
        )
    if ledger_row is None or ledger_row["benchmark_manifest_sha256"] != actual:
        raise ValueError("iter_003 is missing or references a different benchmark manifest")

    for repo_id, repo_type in ((dataset_repo, "dataset"), (model_repo, "model")):
        api.create_repo(repo_id=repo_id, repo_type=repo_type, private=private, exist_ok=True)
        info = api.repo_info(repo_id=repo_id, repo_type=repo_type, files_metadata=False)
        if private and not info.private:
            raise ValueError(f"Refusing to upload autoresearch artifacts to public repo {repo_id}")

    staging = Path(tempfile.mkdtemp(prefix="taphoa_autoresearch_hf_"))
    try:
        archive = staging / "benchmark.tar.gz"
        subprocess.run(
            ["tar", "-chzf", str(archive), "-C", str(benchmark_root.parent), benchmark_root.name, gallery_root.name],
            check=True,
        )
        (staging / "benchmark_manifest.json").write_bytes(manifest.read_bytes())
        (staging / "benchmark_manifest.sha256").write_bytes(lock.read_bytes())
        card_path = Path(hf_hub_download(repo_id=dataset_repo, filename="README.md", repo_type="dataset"))
        card = card_path.read_text(encoding="utf-8")
        section = (
            "<!-- autoresearch-benchmark:start -->\n"
            "## Locked autoresearch benchmark\n\n"
            "CI uses the immutable benchmark snapshot in `autoresearch/benchmark.tar.gz`. It contains "
            "`autoresearch_benchmark/` scene splits and the `references_100_v2/` seen/unseen galleries. "
            "The adjacent `autoresearch/benchmark_manifest.json` and `.sha256` lock the evaluation data. "
            "The SHA-256 file is checked before evaluation; private access requires an HF read token.\n"
            "<!-- autoresearch-benchmark:end -->\n"
        )
        start, end = "<!-- autoresearch-benchmark:start -->", "<!-- autoresearch-benchmark:end -->"
        if start in card and end in card:
            card = card[:card.index(start)] + section.strip() + card[card.index(end) + len(end):]
        else:
            card = card.rstrip() + "\n\n" + section
        card_file = staging / "README.md"
        card_file.write_text(card, encoding="utf-8")
        dataset_paths = {
            "autoresearch/benchmark.tar.gz": archive,
            "autoresearch/benchmark_manifest.json": staging / "benchmark_manifest.json",
            "autoresearch/benchmark_manifest.sha256": staging / "benchmark_manifest.sha256",
            "README.md": card_file,
        }
        dataset_commit = api.create_commit(
            repo_id=dataset_repo,
            repo_type="dataset",
            operations=[CommitOperationAdd(path_in_repo=path, path_or_fileobj=str(src)) for path, src in dataset_paths.items()],
            commit_message="Publish locked autoresearch benchmark snapshot",
        )

        model_ops = []
        for name, source_path in AUTORESEARCH_MODELS.items():
            source = hf_hub_download(repo_id=model_repo, filename=source_path, repo_type="model")
            expected_digest = ledger_row[f"{name}_sha256"]
            if hashlib.sha256(Path(source).read_bytes()).hexdigest() != expected_digest:
                raise ValueError(f"HF source digest differs from locked ledger for {name}")
            model_ops.append(CommitOperationAdd(path_in_repo=AUTORESEARCH_MODEL_PATHS[name], path_or_fileobj=source))
        model_commit = api.create_commit(
            repo_id=model_repo,
            repo_type="model",
            operations=model_ops,
            commit_message="Pin iter_003 autoresearch ONNX models",
        )
        result = {
            "schema_version": 1,
            "updated_at": _utc_now_iso(),
            "benchmark": {
                "repo_id": dataset_repo,
                "revision": dataset_commit.oid,
                "archive_path": "autoresearch/benchmark.tar.gz",
                "manifest_path": "autoresearch/benchmark_manifest.json",
                "manifest_sha256_path": "autoresearch/benchmark_manifest.sha256",
                "manifest_sha256": actual,
            },
            "models": {
                "repo_id": model_repo,
                "revision": model_commit.oid,
                "detector_path": AUTORESEARCH_MODEL_PATHS["detector"],
                "embedder_path": AUTORESEARCH_MODEL_PATHS["embedder"],
            },
        }
        out = autoresearch / "hf_artifacts.json"
        out.write_text(json.dumps(result, indent=2) + "\n", encoding="utf-8")
        print(f"[autoresearch] Dataset revision: {dataset_commit.oid}")
        print(f"[autoresearch] Model revision: {model_commit.oid}")
        print(f"[autoresearch] Wrote {out}")
        return result
    finally:
        shutil.rmtree(staging, ignore_errors=True)


def upload_v1_models(
    api: HfApi,
    repo_id: str,
    v1_detector_pt: Path = DEFAULT_V1_DETECTOR_PT,
    private: bool = True,
    dry_run: bool = False,
) -> None:
    metrics_dir = REPO_ROOT / "ml/reports/metrics"
    charts_dir = REPO_ROOT / "ml/reports/charts/comparison"
    comp_md = REPO_ROOT / "ml/reports/model_comparison.md"

    det_metrics = _load_json(metrics_dir / "detector_metrics.json")
    emb_metrics = _load_json(metrics_dir / "embedder_metrics.json")
    e2e_metrics = _load_json(metrics_dir / "end_to_end_metrics.json")
    onnx_parity = _load_json(metrics_dir / "onnx_parity.json")

    if not dry_run:
        api.create_repo(repo_id=repo_id, repo_type="model", private=private, exist_ok=True)
        print(f"[models] Ensured HF model repo: https://huggingface.co/{repo_id} (private={private})")

    v1_det_uploaded = False
    if v1_detector_pt.exists():
        print(f"[models] Found V1 detector checkpoint: {v1_detector_pt} ({v1_detector_pt.stat().st_size / 1e6:.1f} MB)")
        if not dry_run:
            api.upload_file(
                path_or_fileobj=str(v1_detector_pt),
                path_in_repo="experiments/D2_yolo11s_nc1_tuned/best_detector.pt",
                repo_id=repo_id,
                repo_type="model",
                commit_message="Upload V1 D2_yolo11s_nc1_tuned best_detector.pt",
            )
        v1_det_uploaded = True
    else:
        print(f"[models] NOTE: {v1_detector_pt} not present locally; skipping binary .pt upload and recording status in index.json.")

    staging_root = Path(tempfile.mkdtemp(prefix="taphoa_hf_models_"))
    try:
        v1_dir = staging_root / "experiments" / "v1_metrics"
        v1_charts = v1_dir / "charts"
        v1_charts.mkdir(parents=True, exist_ok=True)

        for name in ("detector_metrics.json", "embedder_metrics.json", "end_to_end_metrics.json", "onnx_parity.json"):
            src = metrics_dir / name
            if src.exists():
                shutil.copy2(src, v1_dir / name)

        if comp_md.exists():
            shutil.copy2(comp_md, v1_dir / "model_comparison.md")

        if charts_dir.exists():
            for png in sorted(charts_dir.glob("*.png")):
                shutil.copy2(png, v1_charts / png.name)

        index_data = _build_v1_index(det_metrics, emb_metrics, e2e_metrics, onnx_parity, v1_det_uploaded)
        (staging_root / "experiments" / "index.json").write_text(
            json.dumps(index_data, indent=2) + "\n", encoding="utf-8"
        )
        (staging_root / "README.md").write_text(_build_model_card(index_data), encoding="utf-8")

        if not dry_run:
            api.upload_folder(
                folder_path=str(staging_root),
                path_in_repo=".",
                repo_id=repo_id,
                repo_type="model",
                commit_message="Initialize V1 model card, experiment index, and V1 metrics/charts",
            )
            print("[models] Uploaded README.md, experiments/index.json, and experiments/v1_metrics/.")
        else:
            print("[models] Dry run complete; skipped HF API uploads.")
    finally:
        shutil.rmtree(staging_root, ignore_errors=True)


def upload_checkpoint(
    api: HfApi,
    repo_id: str,
    checkpoint_dir: Path,
    run_id: str,
    track: str = "embedder",
    wave: str = "V2",
    architecture: str = "",
    metrics_file: Path | None = None,
    notes: str = "",
    private: bool = True,
    dry_run: bool = False,
) -> None:
    """Upload a single experiment run directory from Colab/local to experiments/<run_id>/."""
    if not checkpoint_dir.exists() or not checkpoint_dir.is_dir():
        raise FileNotFoundError(f"Checkpoint directory not found: {checkpoint_dir}")

    rel_files = sorted(
        f"experiments/{run_id}/{p.relative_to(checkpoint_dir).as_posix()}"
        for p in checkpoint_dir.rglob("*")
        if p.is_file()
    )
    if not rel_files:
        raise ValueError(f"Checkpoint directory is empty: {checkpoint_dir}")

    metrics_payload: dict[str, Any] = {}
    cand_metrics = metrics_file or (checkpoint_dir / "metrics.json")
    if cand_metrics.exists():
        metrics_payload = _load_json(cand_metrics)

    if dry_run:
        print(f"[checkpoint] Dry run: would upload {len(rel_files)} files to {repo_id}/experiments/{run_id}/")
        return

    api.create_repo(repo_id=repo_id, repo_type="model", private=private, exist_ok=True)
    api.upload_folder(
        folder_path=str(checkpoint_dir),
        path_in_repo=f"experiments/{run_id}",
        repo_id=repo_id,
        repo_type="model",
        commit_message=f"Upload checkpoint artifacts for {run_id}",
    )
    print(f"[checkpoint] Uploaded {len(rel_files)} files to {repo_id}/experiments/{run_id}/")

    # Fetch existing experiments/index.json (if any), upsert this run_id, and re-upload
    index_data: dict[str, Any] = {
        "schema_version": 1,
        "dataset_repo": DEFAULT_DATASET_REPO,
        "updated_at": _utc_now_iso(),
        "experiments": [],
    }
    try:
        existing_path = hf_hub_download(repo_id=repo_id, filename="experiments/index.json", repo_type="model")
        index_data = _load_json(Path(existing_path))
    except (EntryNotFoundError, HfHubHTTPError):
        pass

    entry = {
        "run_id": run_id,
        "wave": wave,
        "track": track,
        "architecture": architecture or metrics_payload.get("architecture", ""),
        "metrics": metrics_payload.get("metrics", metrics_payload),
        "onnx_parity": metrics_payload.get("onnx_parity"),
        "checkpoint_files": rel_files,
        "notes": notes,
        "updated_at": _utc_now_iso(),
    }
    exps = [e for e in index_data.get("experiments", []) if e.get("run_id") != run_id]
    exps.append(entry)
    index_data["experiments"] = exps
    index_data["updated_at"] = _utc_now_iso()

    with tempfile.TemporaryDirectory(prefix="taphoa_hf_idx_") as td:
        td_path = Path(td)
        idx_path = td_path / "index.json"
        idx_path.write_text(json.dumps(index_data, indent=2) + "\n", encoding="utf-8")
        api.upload_file(
            path_or_fileobj=str(idx_path),
            path_in_repo="experiments/index.json",
            repo_id=repo_id,
            repo_type="model",
            commit_message=f"Update experiments/index.json for {run_id}",
        )
        readme_path = td_path / "README.md"
        readme_path.write_text(_build_model_card(index_data), encoding="utf-8")
        api.upload_file(
            path_or_fileobj=str(readme_path),
            path_in_repo="README.md",
            repo_id=repo_id,
            repo_type="model",
            commit_message=f"Refresh Model Card for {run_id}",
        )
    print(f"[checkpoint] Updated experiments/index.json and README.md for {run_id}.")


def parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    p = argparse.ArgumentParser(description="Upload taphoa-mini dataset & checkpoints to HuggingFace Hub.")
    p.add_argument("--all", action="store_true", help="Upload both dataset and V1 models/metrics.")
    p.add_argument("--upload-dataset", action="store_true", help="Pack & upload final_dataset to HF dataset repo.")
    p.add_argument("--upload-v1-models", action="store_true", help="Upload V1 metrics, charts, index, and local weights.")
    p.add_argument("--upload-checkpoint", type=Path, default=None, help="Directory of a single run to upload.")
    p.add_argument("--upload-autoresearch-benchmark", action="store_true", help="Upload the locked autoresearch benchmark and iter_003 models.")
    p.add_argument("--autoresearch-benchmark-root", type=Path, default=DEFAULT_AUTORESEARCH_BENCHMARK)
    p.add_argument("--run-id", type=str, default=None, help="Experiment run ID (required with --upload-checkpoint).")
    p.add_argument("--track", type=str, default="embedder", choices=["detector", "embedder", "end_to_end"])
    p.add_argument("--wave", type=str, default="V2")
    p.add_argument("--architecture", type=str, default="")
    p.add_argument("--metrics-file", type=Path, default=None)
    p.add_argument("--notes", type=str, default="")
    p.add_argument("--dataset-repo", type=str, default=DEFAULT_DATASET_REPO)
    p.add_argument("--model-repo", type=str, default=DEFAULT_MODEL_REPO)
    p.add_argument("--cache-root", type=Path, default=DEFAULT_CACHE_ROOT)
    p.add_argument("--v1-detector-pt", type=Path, default=DEFAULT_V1_DETECTOR_PT)
    p.add_argument("--public", action="store_true", help="Create public repo (default is private=True).")
    p.add_argument("--dry-run", action="store_true", help="Validate & pack without calling HF write APIs.")
    return p.parse_args(argv)


def main(argv: list[str] | None = None) -> int:
    args = parse_args(argv)
    if not (args.all or args.upload_dataset or args.upload_v1_models or args.upload_checkpoint or args.upload_autoresearch_benchmark):
        print("Error: specify at least one upload mode.", file=sys.stderr)
        return 2

    api = HfApi()
    private = not args.public

    if args.all or args.upload_dataset:
        upload_dataset(api, args.dataset_repo, args.cache_root, private=private, dry_run=args.dry_run)

    if args.all or args.upload_v1_models:
        upload_v1_models(api, args.model_repo, v1_detector_pt=args.v1_detector_pt, private=private, dry_run=args.dry_run)

    if args.upload_autoresearch_benchmark:
        if args.dry_run or args.public:
            print("Error: autoresearch artifacts require an authenticated private upload.", file=sys.stderr)
            return 2
        upload_autoresearch_benchmark(
            api, args.dataset_repo, args.model_repo, args.autoresearch_benchmark_root, private=True
        )

    if args.upload_checkpoint:
        if not args.run_id:
            print("Error: --run-id is required with --upload-checkpoint.", file=sys.stderr)
            return 2
        upload_checkpoint(
            api=api,
            repo_id=args.model_repo,
            checkpoint_dir=args.upload_checkpoint,
            run_id=args.run_id,
            track=args.track,
            wave=args.wave,
            architecture=args.architecture,
            metrics_file=args.metrics_file,
            notes=args.notes,
            private=private,
            dry_run=args.dry_run,
        )

    return 0


if __name__ == "__main__":
    raise SystemExit(main())
