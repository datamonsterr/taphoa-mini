# Vision Autoresearch Progress

![Autoresearch Progress](progress.png)

## Iterations

| Iteration                            | Decision |     Val F1 |     Box P / R | Exact Count | Seen Top-1 / Top-5 | Unseen Top-1 / F1 | Latency | Hypothesis                                                                                                                                                                                                                                                             |
| ------------------------------------ | -------- | ---------: | ------------: | ----------: | -----------------: | ----------------: | ------: | ---------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------- |
| `iter_000_v2_baseline`               | baseline |     17.90% | 17.9% / 77.6% |        0.0% |      60.6% / 88.5% |     40.0% / 12.5% | 1249 ms | V2 ONNX baseline (D2_v2_yolo11s_nc1 + E7_v2_siglip2_dora_balanced) evaluated on locked V4 benchmark                                                                                                                                                                    |
| `iter_001_v3_d2_e10`                 | keep     |     50.19% | 76.7% / 73.9% |       40.9% |      66.7% / 92.9% |     48.0% / 30.8% | 1187 ms | V3 photorealistic ONNX (D2_v3_yolo11s_photoreal @ conf=0.45 + E10_v3_siglip2_b16_224_photoreal); note: val_dev banana_026 and banana_031 were in V3 train_family_ids (42 lite_* families unseen)                                                                       |
| `iter_002_v3_d1_e10`                 | keep     |     53.05% | 75.2% / 81.3% |       50.0% |      67.9% / 92.7% |     44.4% / 29.6% | 1313 ms | V3 photorealistic ONNX (D1_v3_yolo11n_photoreal @ conf=0.35 + E10_v3_siglip2_b16_224_photoreal); note: val_dev banana_026 and banana_031 were in V3 train_family_ids (42 lite_* families unseen)                                                                       |
| `iter_003_postproc_pad0_rerank_bg45` | keep     |     60.43% | 91.1% / 68.7% |       45.5% |      77.2% / 98.9% |     66.7% / 28.2% | 1103 ms | Tight crop_pads=[0.0] + hybrid rerank (top5, w=0.5) + background_threshold=0.45 @ conf=0.30 on D1_v3 + E10_v3 (+7.38pp Val F1, 1103ms)                                                                                                                                 |
| `iter_004_clean_retrain_rebaseline`  | baseline |     63.85% | 81.0% / 76.1% |       52.3% |      81.4% / 94.1% |     59.1% / 34.2% | 5559 ms | Leakage-fixed retrain (rebaseline): D1_v2 warm start + V3 detector recipe, E10 embedder recipe from base SigLIP2, gallery-style reference crops; no val_dev/locked_test/unseen families in training; iter_003 inference config; latency measured under heavy host load |
| `iter_005_gallery_max_over_refs`     | discard  |     63.85% | 81.0% / 76.1% |       52.3% |      81.4% / 93.1% |     59.1% / 34.2% | 3321 ms | Gallery max-over-reference scoring (rerank_top_k=100, weight=1.0) on iter_004 leakage-fixed retrain models; exact tie 63.85%, top-5 -1pp                                                                                                                               |
| `iter_006_conf25_bg50`               | keep     | **65.59%** | 86.7% / 73.1% |       50.0% |      82.7% / 94.9% |     60.0% / 32.9% | 1911 ms | Post-processing re-sweep for leakage-fixed retrain models: detector_conf 0.30->0.25, background_threshold 0.45->0.50 (rerank had no effect); chosen on cached val_dev sweep                                                                                            |
| `iter_007_det960_valdev_ckpt`        | discard  |     62.40% | 82.8% / 71.6% |       50.0% |      81.2% / 95.8% |     68.4% / 36.6% | 1702 ms | Leakage-fixed detector retrain at 960px (D1_v2 warm start, V3 recipe, batch 16) with best.pt chosen on val_dev boxes; iter_004 embedder, iter_006 inference config                                                                                                     |

## Rebaselines

Each later `baseline` row restarts best-F1 and plateau tracking (`record --rebaseline`). Rows `iter_001`–`iter_003` used V3 checkpoints that were trained on Banana families from `val_dev`, `locked_test` and `unseen_index_test`; they stay for history only. `train_iteration.py` now fails if any evaluation family reaches training or a V3 checkpoint seeds a model. Model files stay outside Git; `results.tsv` records their SHA-256.

## Quickstart

1. Read the loop protocol and phase plan in [`program.md`](program.md).
2. Verify benchmark integrity and check stopping status with `ml/.venv/bin/python ml/autoresearch/loop_controller.py status`.
3. After recording a new trial in `results.tsv`, regenerate this chart and table with `ml/.venv/bin/python ml/autoresearch/plot_progress.py`.

The benchmark snapshot and iter_003 ONNX files are pinned in [`hf_artifacts.json`](hf_artifacts.json). Each iteration config pins its candidate model revision and paths. A PR that changes `results.tsv` runs `.github/workflows/ml-autoresearch-gate.yml`; it downloads the pinned private HF artifacts, verifies the manifest and model digests, reruns the appended row on `val_dev`, and checks the keep/discard rule. Repository secret `HF_TOKEN` must have read access to both private repositories.
