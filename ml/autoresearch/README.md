# Vision Autoresearch Progress

![Autoresearch Progress](progress.png)

## Iterations

| Iteration | Round | Decision | Val F1 | Box P / R | Exact Count | Seen Top-1 / Top-5 | Unseen Top-1 / F1 | Latency | Hypothesis |
| --- | ---: | --- | ---: | ---: | ---: | ---: | ---: | ---: | --- |
| `iter_000_v2_baseline` | 1 | baseline | 17.90% | 17.9% / 77.6% | 0.0% | 60.6% / 88.5% | 40.0% / 12.5% | 1249 ms | V2 ONNX baseline (D2_v2_yolo11s_nc1 + E7_v2_siglip2_dora_balanced) evaluated on locked V4 benchmark |
| `iter_001_v3_d2_e10` | 1 | keep | 50.19% | 76.7% / 73.9% | 40.9% | 66.7% / 92.9% | 48.0% / 30.8% | 1187 ms | V3 photorealistic ONNX (D2_v3_yolo11s_photoreal @ conf=0.45 + E10_v3_siglip2_b16_224_photoreal); note: val_dev banana_026 and banana_031 were in V3 train_family_ids (42 lite_* families unseen) |
| `iter_002_v3_d1_e10` | 1 | keep | 53.05% | 75.2% / 81.3% | 50.0% | 67.9% / 92.7% | 44.4% / 29.6% | 1313 ms | V3 photorealistic ONNX (D1_v3_yolo11n_photoreal @ conf=0.35 + E10_v3_siglip2_b16_224_photoreal); note: val_dev banana_026 and banana_031 were in V3 train_family_ids (42 lite_* families unseen) |
| `iter_003_postproc_pad0_rerank_bg45` | 1 | keep | 60.43% | 91.1% / 68.7% | 45.5% | 77.2% / 98.9% | 66.7% / 28.2% | 1103 ms | Tight crop_pads=[0.0] + hybrid rerank (top5, w=0.5) + background_threshold=0.45 @ conf=0.30 on D1_v3 + E10_v3 (+7.38pp Val F1, 1103ms) |
| `iter_004_clean_retrain_rebaseline` | 1 | baseline | 63.85% | 81.0% / 76.1% | 52.3% | 81.4% / 94.1% | 59.1% / 34.2% | 5559 ms | Leakage-fixed retrain (rebaseline): D1_v2 warm start + V3 detector recipe, E10 embedder recipe from base SigLIP2, gallery-style reference crops; no val_dev/locked_test/unseen families in training; iter_003 inference config; latency measured under heavy host load |
| `iter_005_gallery_max_over_refs` | 1 | discard | 63.85% | 81.0% / 76.1% | 52.3% | 81.4% / 93.1% | 59.1% / 34.2% | 3321 ms | Gallery max-over-reference scoring (rerank_top_k=100, weight=1.0) on iter_004 leakage-fixed retrain models; exact tie 63.85%, top-5 -1pp |
| `iter_006_conf25_bg50` | 1 | keep | 65.59% | 86.7% / 73.1% | 50.0% | 82.7% / 94.9% | 60.0% / 32.9% | 1911 ms | Post-processing re-sweep for leakage-fixed retrain models: detector_conf 0.30->0.25, background_threshold 0.45->0.50 (rerank had no effect); chosen on cached val_dev sweep |
| `iter_007_det960_valdev_ckpt` | 1 | discard | 62.40% | 82.8% / 71.6% | 50.0% | 81.2% / 95.8% | 68.4% / 36.6% | 1702 ms | Leakage-fixed detector retrain at 960px (D1_v2 warm start, V3 recipe, batch 16) with best.pt chosen on val_dev boxes; iter_004 embedder, iter_006 inference config |
| `iter_008_emb16_e10` | 1 | discard | 64.93% | 80.6% / 80.6% | 63.6% | 80.6% / 90.7% | 53.8% / 30.8% | 1374 ms | Double E10 embedder training to 16 epochs on the leakage-free mix; keep the iter_004 detector and iter_006 inference settings |
| `iter_009_det800_valdev_ckpt` | 1 | discard | 64.03% | 84.0% / 74.6% | 45.5% | 81.0% / 94.0% | 61.9% / 35.6% | 2431 ms | Train a leakage-free 800 px D1 detector from its V2 parent; select best.pt on val_dev boxes and score with the iter_004 embedder and iter_006 thresholds |
| `iter_010_path5_multicrop_nms35` | 1 | keep | 67.45% | 83.5% / 75.4% | 56.8% | 84.2% / 96.0% | 57.1% / 30.8% | 25778 ms | Path 5 multi-crop + NMS sweep on iter_004 leakage-free models (conf=0.40, nms=0.35, pads=[0.0,0.05], bg=0.45, letterbox=false): +1.86pp Val F1 (65.59% -> 67.45%) |
| `iter_011_path4_hardneg_detector` | 1 | keep | 68.73% | 85.6% / 79.9% | 70.5% | 82.2% / 95.3% | 56.0% / 35.9% | 13660 ms | Path 4 error-driven hard-negative curriculum detector (dense 3-5 item scenes + zero-product clutter) paired with iter_004 embedder: +1.28pp Val F1 (67.45% -> 68.73%, Box Recall 79.9%, Unseen F1 35.9%) |
| `iter_012_w2_yolo11m_fused_embedder` | 1 | keep | 70.12% | 90.6% / 79.1% | 63.6% | 83.0% / 92.5% | 60.0% / 33.3% | 4241 ms | W2 scaled YOLO11m 800px detector (2,240 Phase-3+photoreal+clutter scenes) paired with single-file ONNX-fused 1,537-D embedder (0.4*iter_004 + 0.6*W1-v4.0 LIVE gated null-axis): +1.39pp Val F1 (68.73% -> 70.12%, Box Precision 90.6%, Seen Top-1 83.0%, Unseen Top-5 95.0%) |
| `iter_013_fused_det_3way_emb` | 1 | keep | 72.73% | 86.9% / 84.3% | 79.5% | 85.0% / 92.9% | 56.5% / 34.2% | 5767 ms | Single-file fused CNN+Transformer detector (W2 YOLO11m-800 + W3 D-FINE-M-640 xyxy) paired with 3-way fused 2,305-D embedder (0.4*Phase3-hard224 + 0.2*iter_004 + 0.4*W1-v4.0 LIVE): +2.61pp Val F1 (70.12% -> 72.73%, Box P/R 86.9%/84.3%, Top-1 85.0%, Exact Count 79.5%, Count MAE 0.227) |
| `iter_014_gallery_v3_rebaseline` | 1 | baseline | 78.49% | 86.3% / 84.3% | 81.8% | 91.2% / 96.5% | 73.1% / 45.8% | 32285 ms | gallery v3 swap, models unchanged |
| `iter_015_so400m_384_v3` | 1 | keep | **81.40%** | 90.3% / 83.6% | 79.5% | 92.9% / 98.2% | 90.9% / 49.4% | 58733 ms | SOLO SigLIP2-SO400M-384 ArcFace EMA (1.63GB single-file ONNX, 384px) paired with 2-way YOLO11m+D-FINE-M on Gallery v3: +2.91pp Val F1 (78.49% -> 81.40%, Box P 90.3%, Seen Top-1 92.9% / Top-5 98.2%, Unseen Top-1 90.9%, Unseen F1 49.4%, Unknown AUROC 91.7%) |
| `r2_b` | 2 | baseline | 82.78% | 92.1% / 87.4% | 66.3% | 91.7% / 99.2% | 90.9% / 49.4% | 1581 ms | Round 2 (200 cumulative Lite scenes, 50-60% occlusion): det_2way (YOLO11m+D-FINE-M) + SOLO SO400M-384 baseline on Gallery v3 (82.78% F1, 92.1% P, 87.4% R, 99.2% Top-5) |
| `r2_c` | 2 | keep | **83.15%** | 92.4% / 87.9% | 59.6% | 92.0% / 98.4% | 87.5% / 51.9% | 2391 ms | Round 2 (200 cases): 3-way YOLO11m+D-FINE-M+RF-DETR-Medium + FP16-weights fused 40% SO400M-384 + 60% Meta PE-Core-L-336 (1.5GB): +0.37pp Val F1 (82.78% -> 83.15%), +2.47pp Unseen F1 (51.85%) |
| `r3_b` | 3 | baseline | 81.82% | 89.9% / 87.1% | 62.8% | 92.1% / 99.0% | 90.9% / 49.4% | 1578 ms | Round 3 (300 cumulative Lite scenes, 50-60% occlusion): det_2way + SOLO SO400M-384 baseline on Gallery v3 (81.82% F1, 89.9% P, 87.1% R, 99.0% Top-5) |
| `r3_c` | 3 | keep | **82.43%** | 89.9% / 88.3% | 59.1% | 92.4% / 98.1% | 87.5% / 51.9% | 2493 ms | Round 3 (300 cases): 3-way YOLO11m+D-FINE-M+RF-DETR-Medium + FP16-weights fused 40% SO400M-384 + 60% Meta PE-Core-L-336: +0.61pp Val F1 (81.82% -> 82.43%), 88.3% Box R, 92.4% Top-1 |
| `r4_b` | 4 | baseline | 82.82% | 91.5% / 87.4% | 61.2% | 92.4% / 99.2% | 90.9% / 49.4% | 1582 ms | Round 4 (400 cumulative Lite scenes, 50-60% occlusion): det_2way + SOLO SO400M-384 baseline on Gallery v3 (82.82% F1, 91.5% P, 87.4% R, 99.2% Top-5) |
| `r4_c` | 4 | keep | **84.05%** | 91.6% / 88.8% | 58.9% | 93.1% / 98.5% | 87.5% / 51.9% | 2439 ms | Round 4 (400 cases): 3-way YOLO11m+D-FINE-M+RF-DETR-Medium + FP16-weights fused 40% SO400M-384 + 60% Meta PE-Core-L-336: +1.23pp Val F1 (82.82% -> 84.05%), 91.6% P, 88.8% R, 93.1% Top-1 |
| `r5_b` | 5 | baseline | 83.50% | 91.5% / 88.0% | 61.6% | 92.9% / 99.2% | 90.9% / 49.4% | 1582 ms | Round 5 (500 cumulative Lite scenes, 50-60% occlusion): det_2way + SOLO SO400M-384 baseline on Gallery v3 (83.50% F1, 91.5% P, 88.0% R, 92.9% Top-1, 99.2% Top-5) |
| `r5_c` | 5 | keep | **84.61%** | 91.6% / 89.6% | 59.2% | 93.3% / 98.5% | 87.5% / 51.9% | 2425 ms | Round 5 (500 cases, 284 val_dev scenes): 3-way YOLO11m+D-FINE-M+RF-DETR-Medium + FP16-weights fused 40% SO400M-384 + 60% Meta PE-Core-L-336: +1.11pp Val F1 (83.50% -> 84.61%), 91.6% P, 89.6% R, 93.3% Top-1, 51.85% Unseen F1, 92.0% AUROC |

## Rebaselines

Each later `baseline` row restarts best-F1 and plateau tracking (`record --rebaseline`). `iter_014_gallery_v3_rebaseline` adopts the corrected reference gallery; v2-era rows are not comparable on identification or unseen-SKU metrics across this boundary. Rows `iter_001`–`iter_003` used V3 checkpoints that were trained on Banana families from `val_dev`, `locked_test` and `unseen_index_test`; they stay for history only. `train_iteration.py` now fails if any evaluation family reaches training or a V3 checkpoint seeds a model. Model files stay outside Git; `results.tsv` records their SHA-256.

## Benchmark curriculum

- Round 1: 100 cases
- Round 2: 200 cases (50-60% cover)
- Round 3: 300 cases (50-60% cover)
- Round 4: 400 cases (50-60% cover)
- Round 5: 500 cases

Each round adds 100 Lite cases. Rounds 2–5 target 50–60% product cover. Each round starts its own best-F1 staircase, with emerald for Round 1 and purple for the harder rounds. The harder rounds show an 80.0% gate alongside the 95.0% target.

Use `benchmark_round`, `round`, an iteration prefix like `round2_` or `hard_200_`, or ordered manifest digest changes to identify rounds. Append a separate ledger with `--hard-results`.

## Quickstart

1. Read the loop protocol and phase plan in [`program.md`](program.md).
2. Verify benchmark integrity and check stopping status with `ml/.venv/bin/python ml/autoresearch/loop_controller.py status`.
3. After recording a new trial in `results.tsv`, regenerate this chart and table with `ml/.venv/bin/python ml/autoresearch/plot_progress.py`.

Use `postproc_sweep.py` to screen confidence, NMS, background rejection, and reranking on `val_dev`. Replay any apparent improvement with `eval_harness.py --include-index-test` before recording it. Use unseen-index scores for reporting only and keep `locked_test` sealed until the stopping rule fires.

[`hf_artifacts.json`](hf_artifacts.json) pins the benchmark snapshot and winning ONNX pair. It also records the latest replay pair when it differs from the winner. The replay config at `configs/<iteration>.json` pins that row's model revision and paths. A PR that changes `results.tsv` runs `.github/workflows/ml-autoresearch-gate.yml`. It preserves the base ledger byte for byte, checks each appended decision in order (including rebaselines), and verifies and replays the latest appended row on CPU from pinned private Hugging Face artifacts. Repository secret `HF_TOKEN` must have read access to both private repositories.
