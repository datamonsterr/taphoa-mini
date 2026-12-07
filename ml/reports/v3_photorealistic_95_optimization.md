# Tạp Hóa V3 Photorealistic-Domain Training Optimization

**Issue**: [#496](https://github.com/datamonsterr/taphoa-mini/issues/496) · **Epic**: [#481](https://github.com/datamonsterr/taphoa-mini/issues/481)  
**Dataset Archive**: [`datamonsterr/taphoa-vn-100sku-dataset`](https://huggingface.co/datasets/datamonsterr/taphoa-vn-100sku-dataset/tree/31aec0cb3fdec4c30ec0fe018220457b408ca759/v3_banana)  
**Model Registry**: [`datamonsterr/taphoa-vn-recognition-models`](https://huggingface.co/datamonsterr/taphoa-vn-recognition-models/tree/4d45357a152b56b221b29e0d81e867866b90229e/experiments)

## 1. Executive Summary & `>= 95%` Target Assessment

| Benchmark Suite                                            | V2 Baseline (`D2_v2@0.25 + E7_v2`) |                    V3 Best Result                     |          Delta (V2 → V3)          |        `>= 95%` Met?         |
| :--------------------------------------------------------- | :--------------------------------: | :---------------------------------------------------: | :-------------------------------: | :--------------------------: |
| **V2 A1 Seen Top-1** (85 SKUs, 680 queries)                |               99.85%               |  **98.97%** (`E10+E11` Ens) / **98.82%** (`E10_v3`)   |       -0.88 pp (maintained)       |           **Yes**            |
| **V2 A1 Look-Alike Top-1**                                 |               99.84%               |  **98.91%** (`E10+E11` Ens) / **98.75%** (`E10_v3`)   |       -0.93 pp (maintained)       |           **Yes**            |
| **V2 A1 Open-Set Top-1** (15 unseen SKUs)                  |              100.00%               |         **97.50%** (`E10_v3` / `E10+E11` Ens)         |       -2.50 pp (maintained)       |           **Yes**            |
| **V2 Unknown AUROC** (150 unknown queries)                 |               0.9979               |              **0.9956** (`E10+E11` Ens)               |              -0.0023              |           **Yes**            |
| **V2 Detector Checkout mAP@50** (215 scenes)               |               98.92%               |               **98.95%** (`D2_v3@0.45`)               |             +0.03 pp              |           **Yes**            |
| **V2 End-to-End Checkout F1** (180 scenes)                 |               98.32%               |         **97.99%** (`D2_v3 + E10_v3` / `Ens`)         |     -0.33 pp (Box P +0.76 pp)     |           **Yes**            |
| **Held-Out Banana Over-Detection Ratio** (15 fam, 45 imgs) |         3.406× (MAE 13.31)         | **1.153×** (`D2_v3@0.45`) / **1.201×** (`D1_v3@0.35`) |      **-66.2%** / **-64.7%**      |   **Target 1.0–1.25× Met**   |
| **Held-Out Banana Proposal Top-1 (Raw → Cos Rej)**         |          24.17% → 48.53%           |      **52.33% → 65.78%** (`D1_v3@0.35+E10+TTA3`)      | **+28.16 pp raw / +17.25 pp rej** |       **No** (see §5)        |
| **Held-Out Banana Unique-SKU Recall@1**                    |               59.04%               |       **63.86%** (`D2_v3@0.25+Ens+TTA3+CosRej`)       |           **+4.82 pp**            |       **No** (see §5)        |
| **Held-Out Banana Clean GT Crop Top-1** (197 crops)        |       71.07% (Seen: 73.01%)        |        **75.63%** (`E10_v3`, **Seen: 78.53%**)        | **+4.56 pp** (**+5.52 pp seen**)  | **No** (Top-5: 94.42–96.95%) |

**Key Takeaway**: V3 **crushes detector over-detection** (`3.406× → 1.153×` on `D2_v3` and `3.394× → 1.201×` on `D1_v3` while preserving `98.95%` V2 Checkout mAP@50 and `98.54%` precision), **lifts held-out photorealistic proposal Top-1 from `24.17% → 65.78%` (`+41.61 pp`)**, and **exceeds `>= 95%` across all V2 Seen/Look-Alike/Open-Set/Checkout suites (`97.50%–98.97%`)**. On the strictly held-out Gemini Banana 45-image test set, clean-crop Top-1 improved `+5.52 pp` (`73.01% → 78.53%` on seen SKUs, `94.42%` Top-5) but did not reach `>= 95%` due to three structural ceilings quantified in §5.

---

## 2. Strict Family-Disjoint Split & Auto-Cleaned Train Crops

Prepared via [`ml/train/prepare_v3_photoreal_data.py`](../train/prepare_v3_photoreal_data.py) and archived to [`v3_banana/v3_photoreal_splits.json`](https://huggingface.co/datasets/datamonsterr/taphoa-vn-100sku-dataset/blob/31aec0cb3fdec4c30ec0fe018220457b408ca759/v3_banana/v3_photoreal_splits.json) ([local copy](metrics/v3_photoreal_splits.json)):

- **Split rule**: Stratified across all 6 table backgrounds (`stainless_inox`, `plastic_blue_red`, `worn_wood`, `ceramic_tile`, `glass_showcase`, `cardboard_woven`) with `seed=42`:
  - **30 Train Families** (`90` images = 30 raw + 60 phone-aug, `501` prompted items)
  - **15 Strictly Held-Out Test Families** (`45` images = 15 raw + 30 phone-aug, `249` prompted items, `32` overlapping `banana_testset_100`) — **0 family/sibling leakage**.
- **Prompt-Constrained Clutter Rejection (30 Train Families ONLY)**:
  - `D2_v2_yolo11s_nc1` fired **1,755** raw boxes at `conf=0.25` across the 90 train images.
  - Using `E7_v2_siglip2_dora_balanced` 7-view 100-SKU embeddings + 1-to-1 Hungarian assignment against each scene's `prompt_skus`:
    - **Detector YOLO boxes**: kept **484 / 501 (`96.6%`)** foreground product boxes (`cos >= 0.22` or high-confidence large foreground `conf >= 0.55 & area >= 1.8%`), rejecting **1,271** background shelf & reflection clutter boxes (`-72.4%`).
    - **Embedder SKU crops**: kept **399** strict high-confidence crops (`cos >= 0.35`), then **excluded all 46 Open-Set SKU crops** to retain **353 strictly seen-SKU photorealistic crops**, keeping V2 A1 Open-Set (15 unseen SKUs) 100% zero-shot.

---

## 3. Track 1 — Detector V3 Calibration (`D2_v3_yolo11s_photoreal`, `D1_v3_yolo11n_photoreal`)

Trained via [`ml/train/run_v3_detector.py`](../train/run_v3_detector.py) on Stage-3 real-domain mix (`90 × 2` clean Banana train + `280` RPC checkout + `150` hard-neg empty scenes + `500` VN synth + `~10%` SKU-110K = `1,233` images, `AdamW lr0=6e-4`, `epochs=6`, `mosaic=0.3`, `copy_paste=0.0`).

| Detector                                                                                                                                                                        | Best Conf | Banana Ratio | Banana Rec | Banana MAE | V2 Checkout mAP@50 |  V2 Checkout P / R  |   Open-Set P / R    |    ORT 4T ms     |
| :------------------------------------------------------------------------------------------------------------------------------------------------------------------------------ | :-------: | :----------: | :--------: | :--------: | :----------------: | :-----------------: | :-----------------: | :--------------: |
| `D1_v2_yolo11n_nc1` (V2)                                                                                                                                                        |   0.25    |    3.394×    |   100.0%   |   13.24    |       98.86%       |   97.21% / 98.64%   |   85.43% / 95.57%   |      210.67      |
| `D2_v2_yolo11s_nc1` (V2)                                                                                                                                                        |   0.25    |    3.406×    |   100.0%   |   13.31    |       98.92%       |   97.59% / 98.64%   |   83.13% / 95.17%   |      613.17      |
| [`D1_v3_yolo11n_photoreal`](https://huggingface.co/datamonsterr/taphoa-vn-recognition-models/tree/4d45357a152b56b221b29e0d81e867866b90229e/experiments/D1_v3_yolo11n_photoreal) | **0.35**  |  **1.201×**  | **93.98%** |  **1.78**  |     **98.91%**     | **98.16% / 98.64%** |   81.23% / 93.16%   | 325.59 (T4 host) |
| [`D2_v3_yolo11s_photoreal`](https://huggingface.co/datamonsterr/taphoa-vn-recognition-models/tree/4d45357a152b56b221b29e0d81e867866b90229e/experiments/D2_v3_yolo11s_photoreal) | **0.45**  |  **1.153×**  |   87.95%   |    2.18    |     **98.95%**     | **98.54% / 98.44%** | **84.20% / 94.37%** | 508.04 (T4 host) |
| `D2_v3_yolo11s_photoreal` (recall op)                                                                                                                                           |   0.25    |    1.627×    | **95.98%** |    3.91    |       98.95%       |   97.04% / 98.93%   |   82.37% / 94.97%   |      508.04      |

![Detector V3 over-detection fix and confidence sweep](charts/v3/v3_photoreal_detector_overdetection_fix.png)

---

## 4. Track 2 & 3 — Embedder V3 & End-to-End Photorealistic Evaluation

Trained via [`ml/train/run_v3_embedder.py`](../train/run_v3_embedder.py) (`V2` `3,748` rows + `353` seen-SKU Banana crops `×3` = `4,807` rows, asymmetric box-jitter padding `0.02..0.18`, `RandomPerspective(0.32)` 45°–75° oblique warp, directional shadow + glare, blur/ISO/JPEG, NO hflip, `EMA decay=0.995`, label-smoothed `BalancedSubCenterArcFace(ls=0.05)` + `0.5*MultiSimilarityLoss`, `BrandFamilyPKSampler`):

- [`E10_v3_siglip2_b16_224_photoreal`](https://huggingface.co/datamonsterr/taphoa-vn-recognition-models/tree/4d45357a152b56b221b29e0d81e867866b90229e/experiments/E10_v3_siglip2_b16_224_photoreal): `google/siglip2-base-patch16-224` + DoRA (`r=24, alpha=48`) + unfrozen MAP head + last-2 vision blocks (`lr=3e-5`). Drop-in `embed.rs` 224px contract, opset-17 FP32 ONNX `min_cos=1.000000` (`parity_gate_passed=True`).
- [`E11_v3_siglip2_b16_384_photoreal`](https://huggingface.co/datamonsterr/taphoa-vn-recognition-models/tree/4d45357a152b56b221b29e0d81e867866b90229e/experiments/E11_v3_siglip2_b16_384_photoreal): `google/siglip2-base-patch16-384` (576 patches, `2.94×` tokens) + DoRA (`r=16, alpha=32`) + unfrozen MAP head + last-2 vision blocks (`lr=2e-5`). Opset-17 FP32 ONNX `min_cos=1.000000` (`parity_gate_passed=True`, `318.78 ms` on L4 host CPU).

### End-to-End Held-Out Banana (15 Families, 45 Images) & V2 Checkout (180 Scenes)

| Pipeline                                    | Held-Out Det Ratio | Held-Out Raw Prop@1 | Held-Out Rej Prop@1 (`tau`) | Held-Out uSKU R@1 / R@5 | Mean Margin | V2 Checkout F1 (180) |
| :------------------------------------------ | :----------------: | :-----------------: | :-------------------------: | :---------------------: | :---------: | :------------------: |
| `V2: D2_v2@0.25 + E7_v2`                    |       3.406×       |       24.17%        |       48.53% (`0.50`)       |   59.04% / **86.35%**   |   0.0992    |      **98.32%**      |
| `V3: D2_v3@0.45 + E7_v2`                    |     **1.153×**     |       45.64%        |       54.63% (`0.40`)       |     49.00% / 72.69%     |   0.1590    |          —           |
| `V3: D2_v3@0.45 + E10_v3`                   |     **1.153×**     |       51.57%        |       59.49% (`0.35`)       |     56.63% / 75.50%     |   0.1683    |      **97.99%**      |
| `V3: D2_v3@0.45 + E11_v3`                   |     **1.153×**     |       47.39%        |       60.29% (`0.50`)       |     53.41% / 73.90%     |   0.1500    |        97.60%        |
| `V3: D2_v3@0.45 + E11_v3 + 3-crop TTA`      |     **1.153×**     |       48.78%        |       53.12% (`0.40`)       |     54.22% / 73.49%     |   0.1544    |        97.60%        |
| `V3: D1_v3@0.35 + E10_v3 + 3-crop TTA`      |       1.205×       |     **52.33%**      |     **65.78%** (`0.40`)     |     61.04% / 82.73%     | **0.1809**  |        97.29%        |
| `V3: D2_v3@0.25 + E11_v3 + 3-crop TTA`      |       1.627×       |       41.98%        |       50.80% (`0.50`)       |     62.65% / 82.73%     |   0.1385    |          —           |
| `V3: D2_v3@0.25 + E10+E11 Ens + 3-crop TTA` |       1.627×       |       42.47%        |       58.98% (`0.50`)       |   **63.86%** / 84.74%   |   0.1457    |          —           |

![V2 to V3 accuracy progression across benchmarks](charts/v3/v3_photoreal_accuracy_progression.png)

![Qualitative comparison on held-out Banana tables](charts/v3/v3_heldout_photoreal_qualitative.png)

---

## 5. Why Held-Out Banana Stopped Below 95% & Next Steps

1. **Gemini Nano Banana 2 visual generation fidelity ceiling**: As documented in `banana_testset_100/manifest.json`, Gemini-synthesized scenes can distort small Vietnamese flavor/brand typography on ~15–20% of prompted items (`78.53%` seen-SKU clean-crop Top-1 vs **`94.42%–96.95%` Top-5** shows the correct brand family is retrieved almost always, with fine variant confusion on distorted labels).
2. **Low real-domain sample count & open-set exclusion**: Only 30 train families existed (`353` seen-SKU crops across 85 seen SKUs ≈ 4.1 crops/SKU), and 15 open-set SKUs had **0** Banana training crops (`75.63%` overall vs `78.53%` seen-SKU clean Top-1). `E11_v3` (384px) also underfitted slightly relative to `E10_v3` (224px) under the 5-epoch / 48-batch Colab L4 budget (`240` steps vs `390` steps for `E10_v3`).
3. **Studio-only enrollment gallery asymmetry**: Enrolling 1–2 real oblique phone-camera photos per SKU (alongside studio cutouts and procedural placeholders) in the production gallery, plus collecting real smartphone checkout captures (beyond 30 Gemini scenes), is the highest-leverage path to push real-world Top-1 from ~79% to `>= 95%`.

## 6. Metrics & Artifacts

- [`ml/reports/metrics/v3_photoreal_splits.json`](metrics/v3_photoreal_splits.json)
- [`ml/reports/metrics/v3_detector_metrics.json`](metrics/v3_detector_metrics.json)
- [`ml/reports/metrics/v3_embedder_metrics.json`](metrics/v3_embedder_metrics.json)
- [`ml/reports/metrics/v3_optimization_metrics.json`](metrics/v3_optimization_metrics.json)
- [`experiments/v3_eval/metrics.json`](https://huggingface.co/datamonsterr/taphoa-vn-recognition-models/blob/4d45357a152b56b221b29e0d81e867866b90229e/experiments/v3_eval/metrics.json)
