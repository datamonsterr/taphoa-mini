# Autoresearch Resume State

> **Checkpoint:** Branch `datamonsterr/autoresearch-loop` · Tag `autoresearch/state-2026-12-08-r5-84.61`
> **HF Hub (`datamonsterr/taphoa-vn-recognition-models`, private):** pinned revision `4faaff1b8329b8bd4c5de938c799a3f9466fff42` (zero gallery images uploaded per [ADR 0014](../../docs/adr/0014-reference-gallery-v3.md) #5; see [hf_artifacts.json](hf_artifacts.json)).

## Champions

| Role                              | Iteration / Entrypoint                                                                                | Detector                                                             | Embedder / Reranker                                                                                                      | Key Metrics                                                                                                                                                                                                                                                                                                                                   |
| :-------------------------------- | :---------------------------------------------------------------------------------------------------- | :------------------------------------------------------------------- | :----------------------------------------------------------------------------------------------------------------------- | :-------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------- |
| **Production / R1**               | `iter_015_so400m_384_v3`                                                                              | `det_2way_yolo11m_dfine.onnx` (`152 MB`, `xyxy`, `800px`)            | `SOLO SigLIP2-SO400M-384` (`1.63 GB` FP32, `384px`, `1152-D`)                                                            | **81.40% Val E2E F1** (`90.3%` P / `83.6%` R / `92.9%` Top-1 / `98.2%` Top-5 / `90.9%` Unseen Top-1 / `49.4%` Unseen F1 / `91.7%` Unknown AUROC) on locked CPU `eval_harness.py` + Gallery v3                                                                                                                                                 |
| **Heavy-Occlusion R2–R5**         | `iter_016_det3rf_so400m_pecore_fp16`                                                                  | `det_3way_yolo11m_dfine_rfdetr.onnx` (`267 MB`, `xyxy`, `800px`)     | `40% SO400M-384 + 60% Meta PE-Core-L-336` single-file `--fp16-weights` ONNX (`1.5 GB`, `0.99999913` CPU parity, `384px`) | **83.15%** (R2, 200) → **82.43%** (R3, 300) → **84.05%** (R4, 400) → **84.61%** (R5, 500; `91.6%` P / `89.6%` R / `93.3%` Top-1 / `98.5%` Top-5 / `51.9%` Unseen F1 / `92.0%` AUROC)                                                                                                                                                          |
| **Edge / CPU (issue #502)**       | `edge-v1` ([ml/edge/RESULTS.md](../edge/RESULTS.md), card [ml/edge/models.json](../edge/models.json)) | `yolo11s-640-w2a.onnx` (`36 MB`, in-graph NMS, `[1,100,6]`, `640px`) | KD student SigLIP2-B/16 `192px` `768-D` (`354 MB`, teacher SO400M-384)                                                   | **76.63% Val E2E F1** (`89.2%` Top-1 / `98.2%` Top-5) on locked harness + Gallery v3; CPU 4-thread basket p95 `1.12 s`; **hybrid System-1 (Typesafe `jev`, card `system1_high` 0.60): 81.06% F1 / 92.17% Top-1, 59% of baskets escalated, -64% calls on clean baskets** (W7); HF `edge/edge-v1/` @ `60807b0968a84ede87c444e4cb1b0684e5d66047` |
| **Lightweight / Hybrid System-1** | `iter_013_fused_det_3way_emb` + `hybrid_jev_reranker.py --mode dual_head_scene_batch`                 | `det_2way` (`152 MB`)                                                | 3-way ViT-B/16 `256px` (`78.49%` pure vision on Gallery v3) + TypeSafe `jev-1.14.0`                                      | **83.77% Val F1** (`95.7%` Top-1) on `v3/val_dev`; **54.12%–55.81% Unseen F1 / 92.3% Unseen Top-1** in **1 `jev-1.14.0` call/basket** (`~424 ms` p50 / `~507 ms` p95)                                                                                                                                                                         |

### Reusable Pretrained Retail-Agnostic Detectors (HF `4faaff1b8329b8bd4c5de938c799a3f9466fff42`)

- `pretrained_detectors/D5_detr_retail_agnostic/` — D-FINE-M retail-agnostic detector weights.
- `pretrained_detectors/D6_rfdetr_retail_agnostic/` — RF-DETR Medium retail-agnostic detector weights.

## Local Cache Layout

| Path                                         | Contents                                                                                                                                             |
| :------------------------------------------- | :--------------------------------------------------------------------------------------------------------------------------------------------------- |
| `/media/storage/cache/taphoa-ml/`            | Exported ONNX models, hard rounds `lite_200..lite_500`, SHA-locked `benchmark_manifest_r{2,3,4,5}.json`                                              |
| `~/.cache/taphoa-ml/references_100_v3/`      | Internal-eval-only Gallery v3 (`91/100` verified real SKUs; `9` remaining v2 SKUs listed in [ADR 0014](../../docs/adr/0014-reference-gallery-v3.md)) |
| `~/.cache/taphoa-ml/autoresearch_benchmark/` | Locked Round 1 benchmark (`benchmark_manifest.json`)                                                                                                 |

## Next-Resume Commands

```bash
PY=/home/dat/.cache/taphoa-ml/venv-gpu-cu126/bin/python

# 1. Verify locked benchmark integrity
$PY ml/autoresearch/loop_controller.py verify-integrity

# 2. Evaluate on real_dev (ADR 0013)
$PY ml/autoresearch/real_eval.py --split real_dev

# 3. Quantize SO400M-384 to FP16/INT8 for Worker AI (e.g. --fp16-weights)
$PY ml/autoresearch/fuse_embedders_onnx.py --help

# 4. Generate Round 6+ hard scenes or replace the remaining 9 v2 SKUs in Gallery v3
$PY ml/autoresearch/generate_hard_round.py --help
```
