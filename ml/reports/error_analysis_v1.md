# V1 Actual-Test Error Analysis & V2 Experiment Plan (`taphoa-mini`)

> **Tracking Issue**: [#489](https://github.com/datamonsterr/taphoa-mini/issues/489) · **Parent Epic**: [#481](https://github.com/datamonsterr/taphoa-mini/issues/481) · **Feeds V2 Tuning**: [#490](https://github.com/datamonsterr/taphoa-mini/issues/490)  
> **Analysis Script**: [`ml/scripts/analyze_test_errors.py`](../scripts/analyze_test_errors.py) · **Raw Summary JSON**: [`ml/reports/metrics/error_analysis_v1.json`](metrics/error_analysis_v1.json)  
> **HuggingFace Archives**: [`datamonsterr/taphoa-vn-100sku-dataset`](https://huggingface.co/datasets/datamonsterr/taphoa-vn-100sku-dataset) · [`datamonsterr/taphoa-vn-recognition-models`](https://huggingface.co/datamonsterr/taphoa-vn-recognition-models)

---

## 1. Executive Summary — Five Visually-Verified Root Causes

Inspecting all **680 per-query margins** from V1 embedder evaluation (`embedder_metrics.json`), **5,274 detector ground-truth boxes** across 390 test scenes, and the actual misclassified crops/scenes revealed **five concrete bottlenecks** that explain almost every remaining V1 failure:

1. **81.7% of all `E3` embedder errors (`49 / 60`) come from the 30 procedural-fallback SKUs** (only 35.3% of queries). On real-reference SKUs, `E3` already achieves **97.50% Top-1** (`11 / 440` errors, mean margin `+0.3809`) and `E5` achieves **97.73% Top-1** (`10 / 440` errors) — an **8.2× error-rate gap** vs procedural fallbacks (`20.42%` error rate). Visual inspection shows fallback `pet_bottle`, `can`, `box`, and `pouch` SKUs share nearly identical colored geometric templates with tiny unreadable text.
2. **45.5% of the remaining 11 real-reference errors (`5 / 11`) are caused by 2 mislabeled OpenFoodFacts references**: `lavie-water-pet-500ml` contains a French _"La Vie Jambon Végétal"_ vegan ham pack, and `nuoc-rua-chen-sunlight-chanh-750g` contains a _Sunlight 5-in-1 Handwash Powder_ yellow pouch instead of a green liquid bottle. Excluding those 2 mislabeled SKUs, clean real-photo VN Top-1 is already **~98.6%**.
3. **`E5` (`ArcFace + 0.3× MS Loss`) lost to `E3` on Top-1 (`90.88%` vs `91.18%`) due to a ~1,000× loss-scale imbalance and 1 fewer epoch** (`train_loss ≈ 580` from `SubCenterArcFaceLoss` vs `~0.1–0.5` from `0.3 × MultiSimilarityLoss`, 5 vs 6 epochs). Despite that handicap, `E5` still beat `E3` on Real-Ref Top-1 (`97.73%`), Seen Top-5 (`99.41%`), and mAP@5 (`94.49%`).
4. **100.0% of the 1,641 `<32px` small-item GT boxes in `in_domain_test` come from the 25 SKU-110K dense shelf images** (`144.7 boxes/img`, median `33.2px` at 640px). Dropping 100% of SKU-110K in Stage 2 caused catastrophic forgetting of dense `<32px` objectness (`D2` small recall `39.31%`, `D1` `17.31%`), while **zero empty/cluttered negative training scenes** left `D2` firing **113 false positives (`0.75 FP/img`)** on Open-Set scenes — primarily on unlabeled white receipt/barcode-slip counter distractors (`82.32%` precision).
5. **86.4% of `S2` end-to-end latency (`2,957.5 / 3,422.5 ms` on Colab 2-vCPU ORT) is the 5× SigLIP2-B/16 embedder forward pass** (`591.5 ms/crop`). To clear `<= 1,500 ms` even on raw 2-vCPU hardware (without assuming 4-vCPU scaling), the embedder must run in **`<= 260 ms/crop`** paired with `YOLO11n` (`199.3 ms`).

---

## 2. Track B — Embedder Actual-Test Failure Breakdown (`E1` vs `E3` vs `E5`)

Every negative margin (`margin <= 0`) in `embedder_metrics.json["runs"][run]["eval"]["seen"]["margin_stats"]["margins_sample"]` aligns 1-to-1 with the 680 queries in `a1_seen/manifest.json`, giving exact per-query error attribution (`E1`: 173 errors, `E2`: 245, `E3`: 60, `E5`: 62).

### 2.1 Visual Failure Contact Sheet (`E3` Top Confused Queries)

![Embedder Failure Cases](charts/error_analysis/embedder_failure_cases.png)

Visual inspection of the 12 worst misclassified `E3` queries exposes three distinct failure modes:

- **Identical Procedural Templates**: `nam-ngu-de-nhi-900ml`, `nam-ngu-nuoc-mam-750ml`, `chinsu-tuong-ca-250g`, `tra-xanh-khong-do-pet-455ml`, `compact-pet-330ml`, and `c2-tra-xanh-dao-pet-360ml` all share the exact same red-and-yellow bottle silhouette with ~6pt synthetic text. Similarly, `bia-333-can-330ml`, `ngoi-sao-phuong-nam-sua-dac-380g`, and `ca-moi-3-co-gai-155g` share an identical red-and-yellow can template, and `swing-khoai-tay-bit-tet-63g` vs `hat-huong-duong-chacheer-130g` share an identical maroon-and-cream pouch template.
- **Mislabeled OpenFoodFacts Real References**: `lavie-water-pet-500ml` (row 2 col 1) enrolled a French _La Vie Jambon Végétal_ ham package; `nuoc-rua-chen-sunlight-chanh-750g` (row 1 col 2) enrolled a _Sunlight 5-in-1 Handwash Powder_ sachet.
- **Extreme Synthetic Occlusion**: `th-true-milk-co-duong-180ml` (row 5 col 2) and `nuoc-rua-chen-sunlight-chanh-750g` (row 1 col 2) show another item pasted over 70–85% of the GT box, leaving only a thin occluded edge.

### 2.2 Stratified Error Rates (Reference Type, Category, Packaging, Crop Size)

![Embedder Error Stratification](charts/error_analysis/embedder_error_stratification.png)

| Stratification Slice                   | Queries | `E1` Frozen Err (%) | `E3` Tuned Err (%) | `E5` +MS Err (%) | `E3` Mean Margin |
| :------------------------------------- | ------: | ------------------: | -----------------: | ---------------: | ---------------: |
| **Real Reference SKUs (55 SKUs)**      |     440 |         60 (13.64%) |     **11 (2.50%)** |   **10 (2.27%)** |      **+0.3809** |
| **Procedural Fallback SKUs (30 SKUs)** |     240 |        113 (47.08%) |    **49 (20.42%)** |  **52 (21.67%)** |      **+0.1116** |
| **Cat: `sauces_condiments`**           |     120 |         42 (35.00%) |    **26 (21.67%)** |      26 (21.67%) |          +0.1965 |
| **Cat: `household_personal_misc`**     |     120 |         40 (33.33%) |        13 (10.83%) |      18 (15.00%) |          +0.2521 |
| **Cat: `beverages`**                   |     200 |         51 (25.50%) |         14 (7.00%) |       11 (5.50%) |          +0.2975 |
| **Cat: `instant_noodles_food`**        |     120 |         30 (25.00%) |          4 (3.33%) |        5 (4.17%) |          +0.2204 |
| **Cat: `snacks_confectionery`**        |     120 |          10 (8.33%) |      **3 (2.50%)** |    **2 (1.67%)** |          +0.4551 |
| **Pkg: `loose`**                       |      16 |          5 (31.25%) |     **3 (18.75%)** |       4 (25.00%) |          +0.3580 |
| **Pkg: `pet_bottle`**                  |     184 |         60 (32.61%) |    **33 (17.93%)** |      30 (16.30%) |          +0.2129 |
| **Pkg: `sachet`**                      |      24 |          5 (20.83%) |          2 (8.33%) |        2 (8.33%) |          +0.3584 |
| **Pkg: `can`**                         |     112 |         27 (24.11%) |          8 (7.14%) |        7 (6.25%) |          +0.2792 |
| **Pkg: `pouch`**                       |     168 |         44 (26.19%) |         10 (5.95%) |       14 (8.33%) |          +0.2521 |
| **Pkg: `box`**                         |      88 |         21 (23.86%) |          3 (3.41%) |        4 (4.55%) |          +0.3387 |
| **Pkg: `pack`**                        |      88 |         11 (12.50%) |      **1 (1.14%)** |    **1 (1.14%)** |          +0.4257 |
| **Crop Size: `small (<110px)`**        |     188 |         42 (22.34%) |    **25 (13.30%)** |      21 (11.17%) |          +0.2701 |
| **Crop Size: `medium (110–160px)`**    |     209 |         60 (28.71%) |         17 (8.13%) |       20 (9.57%) |          +0.2779 |
| **Crop Size: `large (>=160px)`**       |     283 |         71 (25.09%) |     **18 (6.36%)** |       21 (7.42%) |          +0.3022 |

**Crop Visual Feature Correlation (`E3` Correct vs Misclassified)**:

- **Resolution**: Misclassified queries have smaller median min-side (`123.0 px` vs `148.5 px`) and smaller median area (`22,310 px²` vs `28,422 px²`); `small (<110px)` crops fail at **2.09×** the rate of `large (>=160px)` crops (`13.30%` vs `6.36%`).
- **Blur / Sharpness**: Misclassified crops are noticeably softer — median Laplacian variance **`445.1`** vs **`689.3`** for correct queries (**-35.4% sharpness**), which destroys the small synthetic typography on fallback labels.
- **Saturation**: Misclassified crops have higher median HSV saturation (`151.6` vs `125.7`), driven by the flat high-saturation red/yellow procedural bottle templates. Brightness (`122.2` vs `125.6`) and contrast (`43.5` vs `43.1`) show no material shift.

### 2.3 Top Confused SKU Pairs & Worst SKUs (`E3`)

| True SKU                            |    Ref Type    |  Packaging   | Top Predicted Wrong SKU (`E3`)     | Pair Count | Total `E3` Err (/8) | `E3` Mean Margin |
| :---------------------------------- | :------------: | :----------: | :--------------------------------- | ---------: | ------------------: | ---------------: |
| `nam-ngu-de-nhi-900ml`              |    Fallback    | `pet_bottle` | `c2-tra-xanh-dao-pet-360ml`        |          4 |                 6/8 |           -0.009 |
| `nam-ngu-nuoc-mam-750ml`            |    Fallback    | `pet_bottle` | `c2-tra-xanh-dao-pet-360ml`        |          4 |                 5/8 |           -0.001 |
| `bia-333-can-330ml`                 |    Fallback    |    `can`     | `ngoi-sao-phuong-nam-sua-dac-380g` |          3 |                 4/8 |           -0.006 |
| `chinsu-tuong-ca-250g`              |    Fallback    | `pet_bottle` | `c2-tra-xanh-dao-pet-360ml`        |          3 |                 4/8 |           +0.014 |
| `tra-xanh-khong-do-pet-455ml`       |    Fallback    | `pet_bottle` | `compact-pet-330ml`                |          3 |                 4/8 |           +0.024 |
| `maggi-nuoc-tuong-300ml`            |    Fallback    | `pet_bottle` | `compact-pet-330ml`                |          2 |                 4/8 |           +0.035 |
| `ngoi-sao-phuong-nam-sua-dac-380g`  |    Fallback    |    `can`     | `ca-moi-3-co-gai-155g`             |          2 |                 3/8 |           +0.007 |
| `swing-khoai-tay-bit-tet-63g`       |    Fallback    |   `pouch`    | `hat-huong-duong-chacheer-130g`    |          3 |                 3/8 |           +0.110 |
| `bat-lua-gas-thong-nhat`            |    Fallback    |   `loose`    | `kem-danh-rang-ps-123-180g`        |          1 |                 3/8 |           +0.087 |
| `nuoc-rua-chen-sunlight-chanh-750g` | **Real (Bad)** | `pet_bottle` | `hao-hao-sa-te-hanh-tim-75g`       |          2 |                 3/8 |           +0.192 |
| `lavie-water-pet-500ml`             | **Real (Bad)** | `pet_bottle` | `cung-dinh-suon-ham-ngu-qua-80g`   |          2 |                 2/8 |           +0.211 |

### 2.4 Why `E5` (`SubCenterArcFace + 0.3× MS Loss`) Underperformed `E3` on Top-1

Comparing `ml/train/run_embedder_experiments.py` and `embedder_metrics.json`:

1. **Epoch Disadvantage**: `E3` trained for **6 epochs** (`train_loss: 582.72 → 579.19`, `Seen@1: 88.24% → 91.18%`), whereas `E5` only trained for **5 epochs** (`train_loss: 586.32 → 579.38`, `Seen@1: 87.21% → 91.03%` at ep 5, `90.88%` after merge). Both models were still actively improving at their final epoch (`+2.94 pp` and `+3.82 pp` in the second half alone).
2. **~1,000× Loss Magnitude Mismatch**: `SubCenterArcFaceLoss(margin=20.0, scale=32.0)` returned batch loss `~580`, while `0.3 * MultiSimilarityLoss(alpha=2.0, beta=50.0, base=0.5)` contributes `~0.1–0.5` (**<0.1% of total loss**). Worse, `MultiSimilarityMiner(epsilon=0.1)` only mines pairs within `0.1` of the hardest positive/negative; after epoch 2, most real-ref pairs have margin `>0.25`, leaving MS loss active almost exclusively on noisy procedural-fallback collisions.
3. **Query-Level Flips (`47` both wrong, `15` E3-right/E5-wrong, `13` E3-wrong/E5-right)**: `E5` actually **beat `E3`** on Real-Reference SKUs (`97.73%` vs `97.50%`), Seen Top-5 (`99.41%` vs `98.97%`), and mAP@5 (`94.49%` vs `94.32%`). Its 2-query net loss on Top-1 (`62` vs `60` errors) occurred entirely on fallback household/pouch SKUs (`dau-gio-xanh-thien-thao-12ml`, `bot-giat-aba-400g`).

---

## 3. Track A — Detector Actual-Test Failure Breakdown (`D0` vs `D1` vs `D2`)

![Detector Error Diagnosis](charts/error_analysis/detector_error_diagnosis.png)

### 3.1 Test-Split Box Geometry & Operating-Point TP / FP / FN Decomposition (`conf=0.25`, `IoU=0.5`)

| Test Split / Regime                   | Images | Total GT |        `<32px` GT | Median Side (640px) |      Boxes/Img | `D2` TP | `D2` FP (`FP/img`) | `D2` FN (`FN/img`) | `D2` `P@0.5` / `R@0.5` | `D1` `R@0.5` |
| :------------------------------------ | -----: | -------: | ----------------: | ------------------: | -------------: | ------: | -----------------: | -----------------: | ---------------------: | -----------: |
| **Checkout Test** (`vn_test` + `rpc`) |    215 |    1,103 |      **0 (0.0%)** |    153.0 / 118.6 px |    4.72 / 7.23 |   1,078 |      **41 (0.19)** |      **25 (0.12)** |        96.34% / 97.73% |       98.19% |
| **Open-Set Test** (15 unseen SKUs)    |    150 |      554 |      **0 (0.0%)** |            144.3 px |           3.69 |     526 |     **113 (0.75)** |      **28 (0.19)** |    **82.32%** / 94.95% |       94.22% |
| **Full In-Domain** (+25 `sku110k`)    |    240 |    4,720 | **1,641 (34.8%)** |     33.2 px (shelf) | 144.68 (shelf) |   3,304 |         482 (2.01) |   **1,416 (5.90)** |        87.27% / 70.00% |       52.01% |

### 3.2 Root Causes of the Two Detector Weaknesses

1. **Why In-Domain Small-Item Recall (`<32px`) is `39.31%` on `D2` (`17.31%` on `D1`)**:
   - **100.0% of all 1,641 `<32px` GT boxes** live in the **25 `sku110k_shelf` images** (3,617 total boxes, `45.4%` below 32px, p10 side `20.4px` at 640px). Checkout and Open-Set scenes have **0** boxes under 32px.
   - `D2` missed **996 / 1,641** small boxes (`D1` missed **1,357 / 1,641**). Two compounding factors caused this: (a) **Stage 2 dropped 100% of SKU-110K** (`stage2_train` = 1,000 VN + 280 RPC only), causing rapid catastrophic forgetting of dense shelf objectness over 5 Stage-2 epochs; (b) at `imgsz=640`, YOLO's finest P3 head (stride 8) represents a `20px` box as just `2.5 × 2.5` cells — too coarse for `YOLO11n` and marginal for `YOLO11s`.
2. **Why Open-Set Precision is `82.32%` (`113 FP` across 150 scenes = `0.75 FP/img`, 4× higher than Checkout's `0.19 FP/img`)**:
   - Inspecting `openset_test` scenes (Panel D above, `vn_openset_0005.jpg`) reveals **unlabeled white rectangular receipt/barcode-slip distractors** pasted onto textured counter backgrounds.
   - Because Stage 1 and Stage 2 contained **zero empty/cluttered negative-only scenes**, the class-agnostic `nc=1` head learned to fire at `conf=0.25` on any rectangular high-contrast object on the counter — plus occasional double-box splits on unfamiliar unseen packaging shapes.

---

## 4. Latency & System Bottleneck Diagnosis

| Pipeline Component / Configuration                    | Colab 2-vCPU ORT (`4t`) | Est. Prod 4-vCPU (`0.41×`) | Share of `S2` Latency |       Meets `<= 1,500 ms` Gate?        |
| :---------------------------------------------------- | ----------------------: | -------------------------: | --------------------: | :------------------------------------: |
| `D1` (`yolo11n_taphoa_nc1.onnx`, 10.2 MB)             |                199.3 ms |                   ~81.7 ms |                     — |             Detector: YES              |
| `D2` (`yolo11s_taphoa_nc1.onnx`, 36.2 MB)             |                465.0 ms |                  ~190.6 ms |                 13.6% |           Detector: MARGINAL           |
| `E3` (`siglip2_taphoa_tuned.onnx`, 354.6 MB) × 1 crop |                591.5 ms |                   242.4 ms |                     — |                   —                    |
| `E3` × 5 crops (typical checkout basket)              |          **2,957.5 ms** |                 1,212.0 ms |             **86.4%** |                   —                    |
| **`S2` (`D2` + 5× `E3`)**                             |          **3,422.5 ms** |             **1,402.6 ms** |                100.0% | **FAIL (raw 2-vCPU)** / Tight (4-vCPU) |
| **`D1` + 5× `E3`**                                    |          **3,156.8 ms** |             **1,293.7 ms** |                 92.2% | **FAIL (raw 2-vCPU)** / Pass (4-vCPU)  |

**Exact Per-Crop Embedder Latency Budget (to guarantee `<= 1,500 ms` even on raw 2-vCPU without scaling assumptions)**:

- Paired with `D1` (`YOLO11n`, `199.3 ms`): **`<= 260.1 ms / crop`** (`2.27×` faster than `SigLIP2-B/16`).
- Paired with `D2` (`YOLO11s`, `465.0 ms`): **`<= 207.0 ms / crop`** (`2.86×` faster than `SigLIP2-B/16`).
- On production 4-vCPU hosts, hitting `<= 220 ms/crop` on Colab 2-vCPU translates to **`~90 ms/crop`** and **`~530 ms` total 5-crop scan latency** — leaving ample headroom for 10+ item baskets!

---

## 5. Ranked V2 Hypotheses & Concrete Experiment Plan (for #490)

### 5.1 P0 Data Fixes (Highest ROI — Targets 85%+ of V1 Errors)

1. **Fix the 2 Mislabeled Real References & Upgrade Procedural Fallback SKUs (`+5–7 pp` Seen Top-1 expected)**:
   - Replace `lavie-water-pet-500ml` (French vegan ham) and `nuoc-rua-chen-sunlight-chanh-750g` (handwash powder) with verified Vietnamese bottle photos.
   - Replace or visually diversify the 30 procedural-fallback SKUs (especially `pet_bottle` sauces/drinks and `can` beers/condensed milk): give every fallback SKU a distinct brand color palette, unique geometric silhouette/cap/label layout, and high-contrast large typography (or collect 2–3 real VN photos per SKU).
   - Cap synthetic paste occlusion overlap in `synthesize_dataset.py` at **`IoU <= 0.35`** so query crops never lose >70% of the target product.
2. **Add Hard Background-Negative Scenes & Retain 10% SKU-110K in Detector Stage 2**:
   - Add **150 pure-background / cluttered-counter scenes** (containing textured surfaces, hands, cash, white receipt slips, barcode tags, and empty baskets with empty `.txt` labels) to Stage 2 training -> expected to cut Open-Set FPs by **60–75%** (`Open-Set Precision: 82.3% → >= 93%`).
   - Retain **10–15% SKU-110K dense shelf images** in Stage 2 (instead of 0%) -> prevents dense-shelf catastrophic forgetting (`In-Domain small recall: 39.3% → >= 55%`) without hurting checkout `mAP@50`.

### 5.2 P0 Training & Loss Fixes

3. **Fix `E5` Loss Balance & Convergence Budget (`SigLIP2-B/16 V2`)**:
   - Train for **12–15 epochs** (vs 5–6 in V1) with 10% linear warmup + cosine decay.
   - Normalize loss scales: verify `SubCenterArcFaceLoss` reducer/scale so ArcFace and `MultiSimilarityLoss` have balanced gradient norms (e.g., `loss = arcface_mean + 0.5 * ms_loss` with `MultiSimilarityMiner(epsilon=0.15)`), or test **CosFace / ArcFace with DoRA (`use_dora=True`)** and unfreeze the last 2 vision transformer blocks.
   - Add **multi-scale & mild blur crop augmentation** (`RandomResizedCrop(scale=(0.82, 1.0))` + downscale-upscale simulation to `72–112px`) to close the `2.09×` small-crop error gap.

### 5.3 P1 New Model Architectures to Benchmark in #490

All Wave 4B experiments will persist `.pt` / LoRA / `.onnx` + `metrics.json` straight to `datamonsterr/taphoa-vn-recognition-models` via `ml/scripts/upload_to_hf.py --upload-checkpoint <dir> --run-id <id>`.

| Run ID      |  Track   | Architecture & Recipe                                                                                            | Primary Hypothesis / Gate Targeted                                                                   |
| :---------- | :------: | :--------------------------------------------------------------------------------------------------------------- | :--------------------------------------------------------------------------------------------------- |
| **`D1-v2`** | Detector | `YOLO11n` (`nc=1`) + Stage 2 w/ 10% SKU-110K + 150 hard-neg scenes                                               | Fast `~82–199 ms` CPU champion with `>= 93%` Open-Set Precision                                      |
| **`D3`**    | Detector | **`RT-DETR-L` / `RT-DETRv2`** (`nc=1`, NMS-free transformer)                                                     | Eliminate NMS duplicate/suppression errors on crowded & overlapping items                            |
| **`D5`**    | Detector | **`YOLO11s` high-res (`imgsz=800/960`)** + optional 2×2 tiled shelf eval                                         | Lift `<32px` dense-shelf recall from `39.3% → >= 65%`                                                |
| **`E6`**    | Embedder | **`ConvNeXt-Tiny` + GeM + Sub-Center ArcFace** (224px)                                                           | Fast CNN (`~80–120 ms/crop` CPU) to beat `<= 1,500 ms` 5-crop latency gate                           |
| **`E7`**    | Embedder | **`SigLIP2-B/16 V2`** (DoRA + balanced ArcFace+MS + 12–15 ep + clean data)                                       | Push Seen Top-1 to **`>= 95%`** & Look-Alike Top-1 to **`>= 94%`** (teacher model)                   |
| **`E8`**    | Embedder | **`MobileCLIP-S2` / `EVA02-Tiny` / `DINOv2-Base`** challenger                                                    | Benchmark best accuracy-vs-CPU-latency Pareto frontier                                               |
| **`E9`**    | Embedder | **Knowledge Distillation (`E7` SigLIP2-B/16 teacher → `ConvNeXt-Tiny` / `DINOv2-S/14` student)** + **INT8 ONNX** | Achieve **BOTH `>= 90%` Seen Top-1 AND `<= 1,500 ms`** raw 2-vCPU 5-crop scan (`~600 ms` on 4-vCPU)! |
