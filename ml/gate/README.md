# ML Accuracy CI Gate (`ml/gate/`)

Contract-driven, zero-PyTorch, model-agnostic ONNX verification and accuracy gating for `taphoa-mini` visual recognition models (Issue [#491](https://github.com/datamonsterr/taphoa-mini/issues/491)).

## Why Contract-Driven & Zero-PyTorch?

- **Zero PyTorch / Ultralytics / Transformers in CI**: Installs only `onnxruntime==1.23.2` (matching production `apps/backend/scripts/fetch-onnxruntime.sh`), `onnx`, `numpy`, `pillow`, `pyyaml`, and `huggingface_hub` (~8s install, ~180 MB total).
- **Drop-In Production Parity**: Enforces the exact ONNX tensor contracts from `apps/backend/crates/recognition/src/embed.rs`, `crop.rs`, and `ml/reports/model_techniques_research.md` (§3.1–§3.4) before running evaluation.
- **Model-Agnostic**: Test **any** new detector (YOLO11, RT-DETR, ONNX-NMS, custom) or embedder (SigLIP2, DINOv2, ConvNeXt, custom) with one preset flag or a JSON contract override.
- **Fast Stratified CPU Smoke Tier**: Deterministic `seed=42` subsampling finishes in `<60–90s` on GitHub Actions `ubuntu-latest` CPU runners; `full` tier runs 100% of A1 Seen, A1 Open-Set, Checkout, Open-Set Detector, and End-to-End scenes.

## Files

- `contract.py`: `EmbedderContract`, `DetectorContract`, built-in presets, registry resolver, and strict pre-eval ONNX contract verifier (`onnx.checker`, opset <= `max_opset`, zero external data, exact tensor names/shapes, dummy forward pass, finite check, 4-thread CPU latency).
- `registry.yaml`: Named baseline/candidate models (`yolo11n-v2`, `yolo11s-v2`, `rtdetr-v2`, `siglip2-v1-tuned`, `dinov2-v1-legacy`, `convnext-tiny-candidate`) and dataset profiles (`v2`, `v1`).
- `thresholds.yaml`: Versioned `smoke` and `full` acceptance gates + `max_regression_pp` (default `1.0` pp).
- `evaluate_gate.py`: Pure-NumPy + ONNX Runtime evaluator producing JSON reports and GitHub Markdown scorecards (`$GITHUB_STEP_SUMMARY`).
- `requirements-ci.txt`: Minimal pinned CI dependencies (no PyTorch).
- `tests/test_accuracy_gate.py`: Synthetic ONNX contract & gating test suite (runs on every PR without secrets).

## Exit Codes

| Exit Code | Meaning                                                                                                                                        |
| --------: | ---------------------------------------------------------------------------------------------------------------------------------------------- |
|       `0` | **PASS** — Contract valid, all acceptance thresholds met, no regression > `max_regression_pp`                                                  |
|       `1` | **GATE FAILED** — Accuracy, latency, ONNX size, or baseline regression gate violated                                                           |
|       `2` | **CONTRACT / EXECUTION ERROR** — Invalid ONNX, opset > `max_opset`, wrong tensor name/dim, NaN output, external data file, or missing artifact |

## Local Usage

```bash
# Install lightweight dependencies (no PyTorch)
pip install -r ml/gate/requirements-ci.txt

# 1. Evaluate a registry detector on local v2 dataset (fast smoke tier)
python ml/gate/evaluate_gate.py \
  --detector yolo11n-v2 \
  --dataset /home/dat/.cache/taphoa-ml/final_dataset_v2 \
  --tier smoke \
  --output-json /tmp/gate_result.json \
  --output-md /tmp/gate_scorecard.md

# 2. Evaluate ANY custom embedder ONNX (e.g. a new ConvNeXt or custom ViT)
python ml/gate/evaluate_gate.py \
  --embedder /path/to/my_new_embedder.onnx \
  --embedder-preset custom \
  --contract-override-json '{"output_name":"embeddings","pooling":"mean","dim":512,"side":224,"mean":[0.485,0.456,0.406],"std":[0.229,0.224,0.225]}' \
  --dataset v2 \
  --tier smoke

# 3. Full End-to-End Detect-then-Embed gate with baseline regression check
python ml/gate/evaluate_gate.py \
  --detector yolo11s-v2 \
  --embedder siglip2-v1-tuned \
  --dataset v2 \
  --tier full \
  --baseline-json baseline_report.json \
  --max-regression-pp 1.0
```

## GitHub Actions (`workflow_dispatch`)

Trigger on-demand evaluation of any candidate model directly from the CLI:

```bash
# Smoke gate for a HuggingFace detector
gh workflow run ml-accuracy-gate.yml \
  -f mode=detector \
  -f tier=smoke \
  -f detector_uri=hf://datamonsterr/taphoa-vn-recognition-models/experiments/D1_v2_yolo11n_nc1/D1_v2_yolo11n_nc1.onnx \
  -f detector_preset=yolo11-nc1-640

# Full end-to-end promotion gate with a custom embedder contract override
gh workflow run ml-accuracy-gate.yml \
  -f mode=end_to_end \
  -f tier=full \
  -f detector_uri=yolo11s-v2 \
  -f embedder_uri=https://example.com/candidate_embedder.onnx \
  -f embedder_preset=custom \
  -f contract_override_json='{"embedder":{"dim":512,"pooling":"pooled","output_name":"output"}}'
```

The separate [autoresearch ledger workflow](../../.github/workflows/ml-autoresearch-gate.yml) runs CPU tests for `ml/tests/` and, when a PR changes `ml/autoresearch/results.tsv`, recomputes the appended iteration against pinned private Hugging Face benchmark and model revisions. Configure repository secret `HF_TOKEN` with read access to both repositories.
