# Head-to-Head Comparison: Nano Banana 2 (`gemini-3.1-flash-image`) vs Nano Banana 2 Lite (`gemini-3.1-flash-lite-image`)

Issue [#495](https://github.com/datamonsterr/taphoa-mini/issues/495) · Script: [`ml/scripts/compare_banana_vs_lite.py`](../scripts/compare_banana_vs_lite.py) · Metrics: [`ml/reports/metrics/banana_vs_lite_comparison.json`](metrics/banana_vs_lite_comparison.json)

## 1. Controlled Experimental Setup

- **Matched Scenes**: 6 scenes (`banana_001`..`banana_006`, 6 SKUs/scene = 36 prompted SKU placements) from `/home/dat/.cache/taphoa-ml/banana_gemini_v3/scene_plan.json`, covering **1 scene per Vietnamese tạp hóa table background**:
  - `banana_001`: Stainless Steel Inox (`stainless_inox`, 45°)
  - `banana_002`: Duy Tân Plastic Table (`plastic_blue_red`, 55°)
  - `banana_003`: Worn Laminated Wood (`worn_wood`, 65°)
  - `banana_004`: VN Ceramic Tile (`ceramic_tile`, 75°)
  - `banana_005`: Glass Showcase Top (`glass_showcase`, 45°)
  - `banana_006`: Cardboard / Woven Mat (`cardboard_woven`, 55°)
- **Zero-Drift Control**: Reused the exact Flash Image (`gemini-3.1-flash-image`) outputs generated in `#494` (`batches/295fcbfs4o2r3z57xmnnffwzztjwbe4cpkxo`), and fed the **identical 1020×680 composite reference collages** and **byte-identical V3 prompt** (`4:3`, `1K`, `response_modalities=["IMAGE"]`) to **`gemini-3.1-flash-lite-image`**.
- **Endpoint & Model Probe**:
  - `vertexai=False` (Gemini Developer API): `OK` — `client.models.list()` returned 28 models including `gemini-3.1-flash-image` and `gemini-3.1-flash-lite-image`.
  - `vertexai=True`: failed with `401 UNAUTHENTICATED` (API keys are not supported by the Vertex AI endpoint; OAuth2 required).
- **Downstream V2 ONNX Benchmark**: Pure `onnxruntime` (`CPUExecutionProvider`, zero PyTorch) running `D2_v2_yolo11s_nc1.onnx` (`conf >= 0.25`, `iou = 0.45`) + `E7_v2_siglip2_dora_balanced.onnx` against the 100-SKU `references_100_v2` gallery (`[100, 768]`).

---

## 2. Executive Comparison Summary

| Dimension                                    |           Nano Banana 2 (`gemini-3.1-flash-image`) | Nano Banana 2 Lite (`gemini-3.1-flash-lite-image`) | Winner / Delta                         |
| -------------------------------------------- | -------------------------------------------------: | -------------------------------------------------: | -------------------------------------- |
| **Output Resolution & Aspect**               |                                 1200×896 (4:3, 1K) |                                 1200×896 (4:3, 1K) | Tie                                    |
| **Sync Wall-Clock Latency**                  |            7.96s (V3 pilot) / 8.70s (V1–V3 mean)\* |            **4.34s mean** (4.35s p50, 3.68s–5.05s) | **Lite (~1.8×–2.0× faster)**           |
| **Prompt Tokens / Scene (mean)**             |               **1,251.7** (993.7 text + 258 image) |                 2,113.7 (993.7 text + 1,120 image) | Flash (-40.8% input tokens)            |
| **Candidate Tokens / Scene (mean)**          |               2,076.2 (8 images returned / 6 reqs) |           **1,735.0** (6 images returned / 6 reqs) | **Lite (-16.4% output tokens)**        |
| **Official Rate: Standard / Image (norm.)**  |                                    $0.0691 / image |                                **$0.0351 / image** | **Lite (-49.3% / ~1.97× cheaper)**     |
| **Official Rate: Batch-50% / Image (norm.)** |                                    $0.0346 / image |                                **$0.0175 / image** | **Lite (-49.3% / ~1.97× cheaper)**     |
| **Actual 6-Scene Cost (Standard / Batch)**   |             $0.5518 / $0.2759 (incl. 2 alt images) |                              **$0.2103 / $0.1052** | **Lite (2.62× cheaper)**               |
| **Cost / Prompted SKU (Batch-50%)**          |         $0.00767 (actual) / $0.00576 (1-img norm.) |                                       **$0.00292** | **Lite (-50% to -62%)**                |
| **Projected 100 Images (Std / Batch)**       |     $9.20 / $4.60 (actual) · $6.91 / $3.46 (norm.) |                                  **$3.51 / $1.75** | **Lite**                               |
| **Projected 1,000 Images (Std / Batch)**     | $91.97 / $45.99 (actual) · $69.11 / $34.55 (norm.) |                                **$35.05 / $17.53** | **Lite**                               |
| **D2_v2 Raw Proposals (36 prompted)**        |                         88 boxes (0/6 exact count) |                         83 boxes (0/6 exact count) | Tie (both over-detect clutter)         |
| **D2_v2 Constrained Box Recovery**           |                                     100.0% (36/36) |                                     100.0% (36/36) | Tie                                    |
| **E7_v2 Unconstrained Top-1 In-Scene**       |         43.75% (21/48 capped) · 35.23% (31/88 raw) |     **52.08% (25/48 capped) · 40.96% (34/83 raw)** | **Lite (+8.3 pp capped, +5.7 pp raw)** |
| **E7_v2 Unconstrained Top-3 In-Scene**       |                                     58.33% (28/48) |                                 **72.92% (35/48)** | **Lite (+14.6 pp)**                    |
| **Unique Prompted SKU Recall@1**             |                                     47.22% (17/36) |                                 **61.11% (22/36)** | **Lite (+13.9 pp)**                    |
| **Top-1 / Constrained Agreement**            |                                     47.22% (17/36) |                                 **58.33% (21/36)** | **Lite (+11.1 pp)**                    |
| **E7_v2 Mean Top-1 Cosine / Margin**         |                                **0.5035 / 0.1878** |                                    0.4845 / 0.1677 | **Flash (+0.019 sim, +0.020 margin)**  |

\*Note: `banana_001`..`banana_006` for `gemini-3.1-flash-image` were generated via the async Batch API (`batches/295fcbfs4o2r3z57xmnnffwzztjwbe4cpkxo`), which has no per-image sync latency. Synchronous Flash latency comes from the 3 recorded 6-SKU synchronous pilot runs (`pilot_v1`: 8.83s, `pilot_v2`: 9.32s, `pilot_v3`: 7.96s).

![Cost, Latency, Token Usage, and V2 ONNX Quality Comparison](charts/banana_lite/banana2_vs_lite_cost_quality_metrics.png)

---

## 3. Token Usage & Official Cost Breakdown

Pricing sourced directly from [Google AI Gemini API Pricing](https://ai.google.dev/gemini-api/docs/pricing):

- **`gemini-3.1-flash-image`**:
  - Standard (per 1M tokens): `$0.50` input · `$3.00` output text/thinking · `$60.00` output image (`1,120` tokens = `$0.0672` per 1K image)
  - Batch 50% (per 1M tokens): `$0.25` input · `$1.50` output text/thinking · `$30.00` output image
- **`gemini-3.1-flash-lite-image`**:
  - Standard (per 1M tokens): `$0.25` input · `$1.50` output text/thinking · `$30.00` output image (`1,120` tokens = `$0.0336` per 1K image)
  - Batch 50% (per 1M tokens): `$0.125` input · `$0.75` output text/thinking · `$15.00` output image

### Key Token Accounting Observation

- **Input image tokenization differs**: `gemini-3.1-flash-image` bills the 1020×680 JPEG collage at **258 image tokens** per request, whereas `gemini-3.1-flash-lite-image` bills the exact same collage at **1,120 image tokens** per request (4.34× more image input tokens).
- However, because Lite's input rate is half (`$0.25/1M` vs `$0.50/1M`) and output image tokens dominate >96% of total cost (`$30/1M` vs `$60/1M` for 1,120 output image tokens), Lite still delivers a **~49.3% net cost reduction per 1K image** (`$0.0351` vs `$0.0691` Standard; `$0.0175` vs `$0.0346` Batch-50%).
- Additionally, in the 6 matched Batch calls, Flash returned **2 images** on `banana_003` and `banana_004` (8 output images across 6 scenes = `$0.5518` Standard-equivalent), whereas Lite returned **1 image** cleanly on all 6 scenes (`$0.2103` Standard / `$0.1052` Batch-50%).

---

## 4. Visual Inspection Across All 6 Matched Vietnamese Table Scenes

![Side-by-Side 6x3 Comparison: Input Collage, Flash + D2_v2, Lite + D2_v2](charts/banana_lite/banana2_vs_lite_side_by_side.png)

All 6 Flash and 6 Lite outputs were directly inspected pixel-by-pixel:

| Scene        | Surface (Requested)         | Flash Visual QA                                                                                                                                                                                                                                          | Lite Visual QA                                                                                                                                                                                                                                                                                                                           |
| ------------ | --------------------------- | -------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------- | ---------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------- |
| `banana_001` | Stainless Inox (45°)        | Authentic scratched inox counter + shopkeeper hand/clutter (19 raw dets). Crisp `Simply`, `Tân Tân`, yellow `Number 1`, `Tiger`, `Hảo Hảo` (English subtext), `Cosy`.                                                                                    | Clean inox checkout counter, fewer background distractors (10 raw dets). Accurate VN diacritics on `Simply` (_Dầu đậu nành nguyên chất_) & `Tân Tân` (_Đậu phộng da cá_); `Tiger` can lies sideways; **variant slip**: `Number 1` bottle rendered dark brown (cola color) instead of yellow.                                             |
| `banana_002` | Duy Tân Plastic Table (55°) | Iconic blue Duy Tân table + embossed logo + red basket rim. `P/S` (_Rem đánh răng_ minor typo), `Pulppy`, `TH true MILK`, `X-Men`, `Ngôi Sao Phương Nam`. **Variant slip**: `Chin-Su` rendered red chili sauce instead of tomato ketchup (`Tương cà`).   | Blue Duy Tân table + clear plastic bag rim. **Rendered actual tomatoes on `CHIN-SU Tương cà`** and accurate `X-Men` sachet & `TH true MILK`. **Typography slip**: `Ngôi Sao Phương Nam` mangled into `"Soth Star"`, `P/S` small print garbled (`170g`).                                                                                  |
| `banana_003` | Worn Laminated Wood (65°)   | Authentic chipped laminated wood counter, realistic 65° phone POV, crisp `Aquafina`, `Trà Xanh Không Độ`, `Thiên Thảo`, `Nam Vang`, `Khẩu trang`, `C.P.` (_Pork Kauzoge_ minor garble).                                                                  | Authentic chipped wood counter + small notebook & pen clutter. Natural smartphone grain & overlap. **Minor brand mashup**: `Thiên Thảo / Con Ó` on the oil box; rendered realistic sausages inside the `C.P.` pack.                                                                                                                      |
| `banana_004` | VN Ceramic Tile (75°)       | Sharp patterned floral tile at ~70°. Very high E7 recognition (7/8). **Form/variant slips**: `Mentos` rendered as blue bottle instead of 37g roll; `Revive` rendered yellow _Chanh Muối_ instead of Original; `Áo mưa` has garbled English instructions. | Patterned tile counter with calculator clutter (shallower ~50° angle). **Accurate form factors**: `Mentos` 37g roll and white/clear `7Up Revive` Original bottle! **Slips**: `Jumbo Vape` box turned blue (instead of yellow/red/green) with garbled small VN text, and extra unlisted snack pouches appear behind the foreground items. |
| `banana_005` | Glass Showcase Top (45°)    | Realistic `tủ kính tạp hóa` with candy/snacks visible under glass. **Duplicate bug**: rendered **2× `Swing` Steak bags** (brown + orange) and `Three Lady Cooks` sardines text is slightly garbled.                                                      | Realistic `tủ kính` glass reflection and under-glass snacks. **Duplicate bug**: rendered **2× `3 Cô Gái` sardines cans** (1 standing, 1 lying), and `Aji-ngon` pouch shifted from red to orange-brown.                                                                                                                                   |
| `banana_006` | Cardboard / Woven Mat (55°) | **Surface miss**: rendered a plain wooden counter instead of cardboard/woven mat. **Scale/form error**: `Clear` 6g sachet became a full-size shampoo bottle! `Omachi` rendered spaghetti variant instead of _Tôm Chua Cay_.                              | **Surface & scale win**: faithfully rendered corrugated cardboard over a striped VN woven mat (`chiếu nhựa`), AND kept `Clear` as a tiny 6g flat sachet! **Typography slips**: `Coca-Cola` partially cropped, `Red Bull` text garbled vertically, `Revive` label partially mirrored.                                                     |

### Visual Quality Takeaways

1. **Phone-camera realism & 45°–75° POV**: Both models produce believable mid-range Android smartphone aesthetics (natural specular highlights, mild JPEG/ISO texture, contact shadows, realistic shop backgrounds). Lite tends to stay closer to a 45°–55° cashier angle even when 75° is requested (`banana_004`).
2. **Surface & scale adherence**: Surprisingly, Lite outperformed Flash on the two hardest spatial/material prompts in this set — it nailed the `cardboard_woven` surface and 6g `Clear` sachet scale in `banana_006`, and nailed the `Mentos` 37g roll + `Revive` Original form factor in `banana_004`.
3. **Vietnamese small-text typography & duplicates**: Flash retains an edge on fine brand typography (`Ngôi Sao Phương Nam`, `JUMBO VAPE`, `Hảo Hảo`) and generates slightly higher E7 cosine confidence (`0.5035` vs `0.4845`), while **both models** suffered a duplicate-SKU failure on `banana_005` (glass showcase) and occasional color/flavor drift.

---

## 5. Per-Scene Downstream V2 ONNX Benchmark (`D2_v2` + `E7_v2`)

| Scene            | Surface           | Flash Raw Dets | Flash Top-1 In-Scene (Capped) | Flash Unique SKU Recall@1 | Lite Raw Dets | Lite Top-1 In-Scene (Capped) | Lite Unique SKU Recall@1 |
| ---------------- | ----------------- | -------------: | ----------------------------: | ------------------------: | ------------: | ---------------------------: | -----------------------: |
| `banana_001`     | Stainless Inox    |             19 |                   2/8 (25.0%) |                     33.3% |        **10** |              **5/8 (62.5%)** |                **66.7%** |
| `banana_002`     | Duy Tân Plastic   |             21 |                   1/8 (12.5%) |                     16.7% |        **18** |              **4/8 (50.0%)** |                **50.0%** |
| `banana_003`     | Worn Wood         |         **11** |               **4/8 (50.0%)** |                     50.0% |            13 |                  3/8 (37.5%) |                    50.0% |
| `banana_004`     | VN Ceramic Tile   |             12 |               **7/8 (87.5%)** |                     83.3% |        **10** |                  5/8 (62.5%) |                    83.3% |
| `banana_005`     | Glass Showcase    |             13 |                   1/8 (12.5%) |                     16.7% |            13 |              **3/8 (37.5%)** |                **33.3%** |
| `banana_006`     | Cardboard / Woven |         **12** |               **6/8 (75.0%)** |                     83.3% |            19 |                  5/8 (62.5%) |                    83.3% |
| **Total / Mean** | **6 Surfaces**    |         **88** |            **21/48 (43.75%)** |        **47.22% (17/36)** |        **83** |           **25/48 (52.08%)** |       **61.11% (22/36)** |

Why did Lite score higher on `D2_v2 + E7_v2` unconstrained retrieval (`52.08%` vs `43.75%` Top-1, `72.92%` vs `58.33%` Top-3, `61.11%` vs `47.22%` unique SKU recall@1)?

- In `banana_001` and `banana_002`, Flash placed sharp background shelf items or people near the top border of the frame (`19` and `21` raw `D2_v2` proposals vs `10` and `18` for Lite), pushing out-of-scene background crops into the top-8 confidence slots.
- Lite rendered more faithful packaging variants for `Clear 6g sachet`, `Mentos` roll, `Revive` Original, and `Hảo Hảo` cup, improving `E7_v2` Top-1 & Top-3 retrieval hits even though its raw cosine margins were slightly tighter (`0.1677` vs `0.1878`).

---

## 6. Recommendation: When to Use Flash vs Flash-Lite

**Verdict: Adopt `gemini-3.1-flash-lite-image` (Nano Banana 2 Lite) as the default bulk synthesis & fast-iteration engine for Vietnamese tạp hóa multi-item table data, and reserve `gemini-3.1-flash-image` (Nano Banana 2) for OCR/text-critical or hero-SKU passes.**

1. **Use `gemini-3.1-flash-lite-image` (Default for 80–90% of training data & interactive prototyping)**:
   - **2× cheaper** (`$0.0175/image` Batch-50%, `$0.0351/image` Standard -> **$17.53 per 1,000 images** in Batch mode vs `$34.55–$45.99` for Flash).
   - **2× faster** synchronously (`4.34s` mean vs `7.96s–8.70s`), enabling rapid prompt iteration and on-demand scene generation.
   - **Equal or better downstream detector/embedder signal**: `100%` constrained box recovery, `+8.3 pp` higher unconstrained Top-1 in-scene (`52.08%` vs `43.75%`), `+14.6 pp` higher Top-3 (`72.92%` vs `58.33%`), and `+13.9 pp` higher unique prompted SKU recall@1 (`61.11%` vs `47.22%`) with `D2_v2 + E7_v2`.
   - Followed difficult surface/scale constraints (`cardboard_woven` + 6g sachet) cleanly.
2. **Use `gemini-3.1-flash-image` (Targeted 10–20% quality/typography pass)**:
   - When generating **fine-grained lookalike SKUs** where Vietnamese diacritics, flavor subtext, or tiny label typography distinguish variants (e.g., _Ngôi Sao Phương Nam_ vs _Ông Thọ_, _Hảo Hảo Tôm Chua Cay_ vs _Sa Tế Hành Tím_, _Chin-Su Tương ớt_ vs _Tương cà_), since Flash produces cleaner small text and slightly higher `E7_v2` cosine margin (`0.1878` vs `0.1677`).
   - Pair any Lite bulk dataset with **prompted/VLM verification or D2+E7 filtering** to prune duplicate-item generations (`banana_005`) and occasional flavor/color drifts (`banana_001`, `banana_004`).

---

## 7. Artifacts & Reproducibility

- Reproducible script: [`ml/scripts/compare_banana_vs_lite.py`](../scripts/compare_banana_vs_lite.py)
- Structured metrics JSON: [`ml/reports/metrics/banana_vs_lite_comparison.json`](metrics/banana_vs_lite_comparison.json)
- Side-by-side 6×3 chart (2.48 MB): [`ml/reports/charts/banana_lite/banana2_vs_lite_side_by_side.png`](charts/banana_lite/banana2_vs_lite_side_by_side.png)
- Cost/latency/ONNX dashboard (0.21 MB): [`ml/reports/charts/banana_lite/banana2_vs_lite_cost_quality_metrics.png`](charts/banana_lite/banana2_vs_lite_cost_quality_metrics.png)
- HuggingFace dataset upload: `datamonsterr/taphoa-vn-100sku-dataset` under `v3_banana_lite/` (`banana_001.jpg`..`banana_006.jpg`, sidecar `.json`s, and `banana_vs_lite_comparison.json`).
