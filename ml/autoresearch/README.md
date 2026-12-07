# Vision Autoresearch Progress

![Autoresearch Progress](progress.png)

## Iterations

| Iteration                            | Decision |     Val F1 |     Box P / R | Exact Count | Seen Top-1 / Top-5 | Unseen Top-1 / F1 | Latency | Hypothesis                                                                                                                                                                                       |
| ------------------------------------ | -------- | ---------: | ------------: | ----------: | -----------------: | ----------------: | ------: | ------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------ |
| `iter_000_v2_baseline`               | baseline |     17.90% | 17.9% / 77.6% |        0.0% |      60.6% / 88.5% |     40.0% / 12.5% | 1249 ms | V2 ONNX baseline (D2_v2_yolo11s_nc1 + E7_v2_siglip2_dora_balanced) evaluated on locked V4 benchmark                                                                                              |
| `iter_001_v3_d2_e10`                 | keep     |     50.19% | 76.7% / 73.9% |       40.9% |      66.7% / 92.9% |     48.0% / 30.8% | 1187 ms | V3 photorealistic ONNX (D2_v3_yolo11s_photoreal @ conf=0.45 + E10_v3_siglip2_b16_224_photoreal); note: val_dev banana_026 and banana_031 were in V3 train_family_ids (42 lite_* families unseen) |
| `iter_002_v3_d1_e10`                 | keep     |     53.05% | 75.2% / 81.3% |       50.0% |      67.9% / 92.7% |     44.4% / 29.6% | 1313 ms | V3 photorealistic ONNX (D1_v3_yolo11n_photoreal @ conf=0.35 + E10_v3_siglip2_b16_224_photoreal); note: val_dev banana_026 and banana_031 were in V3 train_family_ids (42 lite_* families unseen) |
| `iter_003_postproc_pad0_rerank_bg45` | keep     | **60.43%** | 91.1% / 68.7% |       45.5% |      77.2% / 98.9% |     66.7% / 28.2% | 1103 ms | Tight crop_pads=[0.0] + hybrid rerank (top5, w=0.5) + background_threshold=0.45 @ conf=0.30 on D1_v3 + E10_v3 (+7.38pp Val F1, 1103ms)                                                           |

## Quickstart

1. Read the loop protocol and phase plan in [`program.md`](program.md).
2. Verify benchmark integrity and check stopping status with `ml/.venv/bin/python ml/autoresearch/loop_controller.py status`.
3. After recording a new trial in `results.tsv`, regenerate this chart and table with `ml/.venv/bin/python ml/autoresearch/plot_progress.py`.

The benchmark snapshot and iter_003 ONNX files are pinned in [`hf_artifacts.json`](hf_artifacts.json). Each iteration config pins its candidate model revision and paths. A PR that changes `results.tsv` runs `.github/workflows/ml-autoresearch-gate.yml`; it downloads the pinned private HF artifacts, verifies the manifest and model digests, reruns the appended row on `val_dev`, and checks the keep/discard rule. Repository secret `HF_TOKEN` must have read access to both private repositories.
