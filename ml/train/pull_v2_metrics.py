#!/usr/bin/env python3
"""Pull Issue #490 metrics and verify checkpoint SHA-256s without downloading weights."""

from __future__ import annotations

import argparse
import hashlib
import json
from pathlib import Path

from huggingface_hub import HfApi, hf_hub_download

MODEL_REPO = "datamonsterr/taphoa-vn-recognition-models"
DATASET_REPO = "datamonsterr/taphoa-vn-100sku-dataset"
METRICS_DIR = Path(__file__).resolve().parents[1] / "reports" / "metrics"
RUNS = {
    "detector": ("D1_v2_yolo11n_nc1", "D2_v2_yolo11s_nc1", "D3_v2_rtdetr_l_nc1"),
    "embedder": ("E6_v2_convnext_tiny_gem", "E7_v2_siglip2_dora_balanced", "E8_v2_fast_vit_small", "E9_v2_distilled_student"),
}


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--model-revision", default="main")
    parser.add_argument("--dataset-revision", default="main")
    args = parser.parse_args()

    token = (Path.home() / ".cache/huggingface/token").read_text().strip()
    api = HfApi(token=token)
    model_rev = api.repo_info(MODEL_REPO, revision=args.model_revision).sha
    data_rev = api.repo_info(DATASET_REPO, revision=args.dataset_revision, repo_type="dataset").sha
    files = {
        f.path: f
        for f in api.list_repo_tree(MODEL_REPO, "experiments", revision=model_rev, recursive=True)
        if hasattr(f, "size")
    }

    def pull(path: str, repo: str = MODEL_REPO) -> bytes:
        is_dataset = repo == DATASET_REPO
        return Path(hf_hub_download(
            repo, path, token=token, revision=data_rev if is_dataset else model_rev,
            repo_type="dataset" if is_dataset else "model",
        )).read_bytes()

    def fingerprint(path: str) -> dict:
        f = files[path]
        digest = f.lfs.sha256 if f.lfs else hashlib.sha256(pull(path)).hexdigest()
        return {"sha256": digest, "size_bytes": f.size}

    manifest: dict = {"repo_id": MODEL_REPO, "revision": model_rev, "experiments": {}, "metrics": {}}
    metrics: dict[str, bytes] = {}
    for track, run_ids in RUNS.items():
        runs = {}
        for run_id in run_ids:
            prefix = f"experiments/{run_id}/"
            sha_path = prefix + "sha256.json"
            archive = json.loads(pull(sha_path))
            required = {"config.json", "metrics.json", f"{run_id}.onnx"}
            if track == "detector":
                required.add("best.pt")
            elif run_id == "E7_v2_siglip2_dora_balanced":
                required.update(("model_merged.pt", "peft_adapter/adapter_model.safetensors"))
            else:
                required.update(("model.pt", f"{run_id}_int8.onnx"))
            if missing := required - archive.keys():
                raise ValueError(f"Missing artifacts for {run_id}: {sorted(missing)}")
            expected_paths = {prefix + name for name in archive} | {sha_path}
            if expected_paths != {p for p in files if p.startswith(prefix)}:
                raise ValueError(f"Incomplete checksum manifest for {run_id}")
            for name, expected in archive.items():
                if fingerprint(prefix + name) != expected:
                    raise ValueError(f"Hub checksum mismatch for {run_id}/{name}")
            archive["sha256.json"] = fingerprint(sha_path)
            manifest["experiments"][run_id] = archive
            runs[run_id] = json.loads(pull(prefix + "metrics.json"))
        metrics[f"v2_{track}_metrics.json"] = (json.dumps({
            "schema_version": 2, "wave": "V2", "runs": runs,
        }, indent=2) + "\n").encode()

    for path in (
        "experiments/v1_metrics/detector_metrics.json",
        "experiments/v1_metrics/embedder_metrics.json",
        "experiments/v1_metrics/end_to_end_metrics.json",
        "experiments/v1_metrics/onnx_parity.json",
        "experiments/v2_end_to_end/metrics.json",
    ):
        manifest["metrics"][path] = fingerprint(path)

    data_paths = ("archives/detector.tar.gz", "archives/embedder.tar.gz", "v2/detector_v2.tar.gz", "v2/embedder_v2.tar.gz")
    data_lfs = {
        f.path: {"sha256": f.lfs.sha256, "size_bytes": f.size}
        for f in api.list_repo_tree(DATASET_REPO, revision=data_rev, repo_type="dataset", recursive=True)
        if f.path in data_paths
    }
    if data_lfs.keys() != set(data_paths):
        raise ValueError("Dataset archive inventory is incomplete")
    manifest["dataset"] = {"repo_id": DATASET_REPO, "revision": data_rev, "archives": data_lfs}

    metrics["v2_end_to_end_metrics.json"] = pull("experiments/v2_end_to_end/metrics.json")
    metrics["v2_data_build_summary.json"] = pull("v2/build_summary.json", DATASET_REPO)
    metrics["v2_checkpoint_manifest.json"] = (json.dumps(manifest, indent=2) + "\n").encode()
    METRICS_DIR.mkdir(parents=True, exist_ok=True)
    for name, data in metrics.items():
        (METRICS_DIR / name).write_bytes(data)
    print(f"Verified {sum(map(len, RUNS.values()))} checkpoint manifests at {model_rev}")


if __name__ == "__main__":
    main()
