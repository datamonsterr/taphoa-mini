# Vietnamese Tạp Hóa 100-SKU Catalog & Kaggle Retail Dataset Research + EDA

**Tracking Issue**: [#482](https://github.com/datamonsterr/taphoa-mini/issues/482) (Parent Epic: [#481](https://github.com/datamonsterr/taphoa-mini/issues/481))
**Reproducible Scripts**:

- Dataset downloader: [`ml/scripts/fetch_kaggle_datasets.py`](../scripts/fetch_kaggle_datasets.py)
- EDA & chart generator: [`ml/scripts/eda_kaggle.py`](../scripts/eda_kaggle.py)
- Canonical SKU catalog: [`ml/data/catalog_100_vn_skus.json`](../data/catalog_100_vn_skus.json)

---

## 1. Executive Summary

1. **Canonical 100-SKU Catalog Created**: Defined 100 high-frequency Vietnamese neighborhood convenience store (_tạp hóa_) SKUs across 5 categories (`beverages`, `instant_noodles_food`, `snacks_confectionery`, `sauces_condiments`, `household_personal_misc`), with **35 hard-negative `lookalike_group` clusters covering 85/100 SKUs** (2–4 visually similar SKUs per group, e.g., _Hảo Hảo_ 4-flavor family, _Coca-Cola vs. Zero_, _Sting Dâu vs. Vàng_, _Chin-Su vs. Nam Ngư_ fish/chili sauces).
2. **Zero Vietnamese Grocery Image Datasets on Kaggle**: Systematic search across 25+ English and Vietnamese queries (`vietnam product`, `vietnam grocery`, `tap hoa`, `supermarket`, `grocery detection`, `sku110k`, `retail checkout`, `instant noodle`, etc.) confirmed **no public Kaggle image dataset contains Vietnamese tạp hóa SKUs** (Vietnamese Kaggle datasets are tabular e-commerce/finance CSVs or traffic/document OCR).
3. **5 Curated Kaggle Datasets Downloaded & Analyzed (1.19 GB total)**: Selected 4 object-detection datasets and 1 large fine-grained classification dataset spanning dense shelves, Southeast Asian (Indonesian) multi-item counter scenes, packaged snack pouches, and 104-class packaged/produce groceries (**19,985 total images**, **14,582 annotated bounding boxes/polylines**).
4. **Clear Pipeline Division of Labor**:
   - **Class-agnostic Product Detector pretraining**: `humansintheloop/supermarket-shelves-dataset` (9,967 `Product` boxes across 45 high-res shelf scenes) + `hafizyusufheraldi/retail-product-dataset` (380 SEA counter/table scenes) + `halfbloodhamed/iranian-snack-and-chips-detection-yolo-format` (603 pouch/snack scenes); plus cloud-scale **SKU110K** (14 GB) / **RPC** (27 GB) directly on Colab (#486).
   - **Embedder metric-learning & hard-negative pretraining**: `mdsifatullahsheikh/grocery-image-classification-104-classes` (18,942 images, especially its 54 packaged classes) + cropped lookalike snack flavors from `iranian-snack-and-chips-detection-yolo`.
   - **Must be filled by real VN reference collection + programmatic synthesis (#484)**: **100% of exact Vietnamese SKU branding/packaging** and all classic tạp hóa misc form factors (_áo mưa_, _bật lửa_, _bộ bài tây_, _dây dầu gội 6g_, _dầu gió xanh_, _khẩu trang_).

---

## 2. Canonical 100 Vietnamese Tạp Hóa SKUs Catalog

The catalog in [`ml/data/catalog_100_vn_skus.json`](../data/catalog_100_vn_skus.json) encodes 100 distinct SKUs with schema fields: `id`, `name_vi`, `name_en`, `brand`, `category`, `packaging`, `lookalike_group`, `typical_price_vnd`, and bilingual `search_queries`.

| Dimension                           | Breakdown                                                                                                                                                                      |
| :---------------------------------- | :----------------------------------------------------------------------------------------------------------------------------------------------------------------------------- |
| **Total SKUs**                      | **100** (all unique slugs; includes every user-named item: Coca-Cola, Red Bull, C2, Number 1, áo mưa, bật lửa, kẹo cao su, bộ bài tây, ChocoPie, mì Hảo Hảo, nước mắm Chin-Su) |
| **Categories**                      | `beverages` (28), `instant_noodles_food` (18), `snacks_confectionery` (18), `sauces_condiments` (18), `household_personal_misc` (18)                                           |
| **Packaging**                       | `pouch` (29), `pet_bottle` (24), `can` (16), `pack` (14), `box` (12), `sachet` (3), `loose` (2)                                                                                |
| **Hard-Negative Look-Alike Groups** | **35 groups** covering **85/100 SKUs** (all groups have 2–4 SKUs); 15 distinct singleton SKUs                                                                                  |
| **Typical Retail Price (VND)**      | Min: 2,000 \| P25: 8,000 \| **Median: 10,000** \| Mean: 14,935 \| P75: 19,250 \| Max: 62,000                                                                                   |

![Canonical 100 VN SKUs Catalog Structural EDA](charts/kaggle/catalog_100_distribution.png)

### Key Hard-Negative Look-Alike Clusters (for Embedder Evaluation)

- **4-SKU groups**: `hao_hao_noodles` (Tôm Chua Cay, Sa Tế Hành Tím, Sườn Heo Tỏi Phi, Mì Xào Tôm Hành), `bottled_green_tea` (C2 Chanh, C2 Đào, Trà Xanh Không Độ, TEA+ Plus).
- **3-SKU groups**: `vietnamese_beer_cans` (Saigon Special, Tiger, 333), `uht_milk_boxes` (Vinamilk, TH True Milk, Milo), `omachi_noodles` (Omachi Bò Hầm, Omachi Tôm Chua Cay, Cung Đình), `orion_cake_boxes` (ChocoPie, Custas, Solite), `poca_lays_chips` (Poca/Lay's, Swing, O'Star), `chewing_gum` (Doublemint, Cool Air, Lotte Xylitol), `fish_sauce_bottles` (Chin-Su Cá Hồi, Nam Ngư 3in1, Nam Ngư Đệ Nhị), `chili_sauce_bottles` (Chin-Su Tương Ớt, Chin-Su Tương Cà, Cholimex), `cooking_oil_bottles` (Neptune, Simply, Tường An), `seasoning_pouches` (Ajinomoto, Knorr, Aji-ngon), `shampoo_sachets` (Clear, Sunsilk, X-Men).
- **2-SKU groups**: `cocacola_cans`, `pepsi_cans`, `lemon_lime_cans`, `orange_soda_cans`, `sting_bottles`, `energy_cans`, `yellow_energy_bottles`, `revive_bottles`, `bottled_water`, `budget_noodles`, `cup_noodles`, `instant_pho_hu_tieu`, `sausage_packs`, `cookie_packs`, `oishi_snacks`, `hard_candies`, `soy_sauce_bottles`, `sugar_salt_pouches`, `condensed_milk_cans`, `batteries`, `toothpaste_boxes`, `laundry_detergent`.

---

## 3. Kaggle Dataset Discovery & Selection

We queried the Kaggle API across 25+ search terms covering Vietnamese retail, grocery detection, supermarket shelves, beverage cans, snacks, instant noodles, SKU110K, Freiburg Groceries, GroZi, and Retail Product Checkout (RPC).

### 3.1 Downloaded Local EDA Suite (5 Datasets, 1.19 GB Extracted)

| Dataset Slug                               | Kaggle Ref                                                     | Task & Format                           |   Disk (MB) |     Images |                        Classes | Total BBoxes | Median Res (W×H) |
| :----------------------------------------- | :------------------------------------------------------------- | :-------------------------------------- | ----------: | ---------: | -----------------------------: | -----------: | :--------------: |
| `supermarket-shelves-dataset`              | `humansintheloop/supermarket-shelves-dataset`                  | Detection (Supervisely JSON)            |       146.0 |         45 |         2 (`Product`, `Price`) |       11,743 |   4000 × 3312    |
| `grocery-shelves`                          | `unidpro/grocery-shelves`                                      | Detection / Polyline (CVAT XML + masks) |        36.6 |         15 |                      1 (`Box`) |           94 |    1298 × 690    |
| `retail-product-dataset`                   | `hafizyusufheraldi/retail-product-dataset`                     | Detection (Pascal VOC XML)              |        14.9 |        380 |            6 (SEA retail SKUs) |          795 |    512 × 512     |
| `iranian-snack-and-chips-detection-yolo`   | `halfbloodhamed/iranian-snack-and-chips-detection-yolo-format` | Detection (YOLO TXT + `data.yaml`)      |       171.6 |        603 |             19 (snack flavors) |        1,950 |   1080 × 1920    |
| `grocery-image-classification-104-classes` | `mdsifatullahsheikh/grocery-image-classification-104-classes`  | Classification (Folders + CSV)          |       878.5 |     18,942 | 104 (81 Klasson + 23 Freiburg) |            — |    348 × 348     |
| **Total**                                  |                                                                |                                         | **1,247.6** | **19,985** |                        **132** |   **14,582** |                  |

### 3.2 Large Cloud / Colab-Only Kaggle Benchmarks (Not Downloaded Locally)

These major retail benchmarks exceed our 2–3 GB local EDA disk budget but are available directly in Colab (#486) via Kaggle CLI:

- **`diyer22/retail-product-checkout-dataset` (RPC, 27.2 GB, 200 SKUs, 83k images)**: Closest structural match to _tạp hóa_ counter checkout (multi-item top-down checkout scenes + single-item turntable exemplars). Strong candidate for Colab detector pretraining.
- **`thedatasith/sku110k-annotations` (14.1 GB) / `pranshu8694/sku110dataset-resized640` (2.5 GB)**: 11,762 dense retail shelf images with ~1.7M class-agnostic `object` boxes. Gold standard for class-agnostic retail detector pretraining.
- **`iamsouravbanerjee/biscuit-wrappers-dataset` (1.4 GB)** & **`tushar5harma/food-and-beverage-labels` (1.1 GB)**: Additional packaged food/beverage classification corpora for embedder pretraining if needed.

---

## 4. Comparative EDA & Visual Analysis

![Downloaded Kaggle Retail & Grocery Datasets Comparative Overview](charts/kaggle/kaggle_datasets_overview.png)

### 4.1 Resolution & Aspect Ratio Distributions

![Image Resolution and Aspect Ratio Distributions](charts/kaggle/kaggle_resolutions_aspect.png)

- **`supermarket-shelves-dataset`** images are ultra-high-resolution DSLR/phone photos (**median 4000×3312 px**, range 1418–7833 px wide, median aspect ratio 1.33). Downscaling directly to 640×640 collapses individual products to ~20×20 px — **SAHI-style tiling (e.g., 1024×1024 overlapping crops)** is essential if used for YOLO training.
- **`retail-product-dataset`** is pre-resized to uniform **512×512** (1:1 letterboxed with black/white padding — visible in the sample grid).
- **`iranian-snack-and-chips-detection-yolo`** is uniform **1080×1920** (9:16 portrait, 0.5625 aspect ratio), extracted from video frames (`*_mp4-*.jpg`).
- **`grocery-image-classification-104-classes`** consists of compact square/near-square crops (**224×224** from Freiburg and **348×348 / 348×464** from Klasson), matching DINOv2/SigLIP2 input resolutions directly with zero wasted I/O.

### 4.2 Class Distributions & Imbalance

![Per-Dataset Class Distributions and Imbalance Analysis](charts/kaggle/kaggle_class_distributions.png)

- **`grocery-image-classification-104-classes`**: Moderate-to-high imbalance (**10.6× max/min ratio**: `candy` = 372 images vs. `Asparagus` = 35 images). Crucially, **50/104 classes are loose fruits/vegetables** (`Fruit`: 28, `Vegetables`: 22), while **54/104 classes are packaged retail goods** (`Packages`: 31 Klasson dairy/juice cartons + `freiburg`: 23 packaged pantry categories like `soda`, `water`, `chips`, `candy`, `oil`, `tea`, `coffee`, `tomato_sauce`). For _tạp hóa_ embedder training, filtering to the 54 packaged classes (or weighting them higher) avoids wasting capacity on unboxed produce.
- **`iranian-snack-and-chips-detection-yolo`**: 19 classes with **6.1× imbalance** (`Maz Maz ketchup chips`: 236 boxes vs. `Ashi Mashi snacks`: 39 boxes). Notably includes **fine-grained flavor lookalikes** (`Cheetoz` 8 variants, `Maz Maz` 4 variants, `Chee pellet` 2 variants) — structurally analogous to our _Hảo Hảo_ and _Oishi/Lay's_ lookalike groups.
- **`retail-product-dataset`**: Near-perfect class balance across 6 SEA retail classes (`aqua`: 133, `chitato`: 133, `indomie`: 133, `pepsodent`: 133, `tissue`: 132, `shampoo`: 131; train=294, test=86).
- **`supermarket-shelves-dataset`**: 9,967 `Product` boxes (84.9%) and 1,776 `Price` tag boxes (15.1%). Dropping `Price` yields a clean 1-class `Product` shelf detector dataset.

### 4.3 Detection Density & Bounding Box Scale

![Detection Datasets Object Density and Relative BBox Area](charts/kaggle/kaggle_bbox_analysis.png)

| Dataset                                  |               Boxes / Image (Min / Med / Max)               | Relative BBox Area % (P25 / Med / P75) | Target Domain Match                                 |
| :--------------------------------------- | :---------------------------------------------------------: | :------------------------------------: | :-------------------------------------------------- |
| `supermarket-shelves-dataset`            |          34 / **255** / 757 (Product med: **207**)          |       0.07% / **0.14%** / 0.33%        | Wide-angle dense wall/shelf scans (requires tiling) |
| `grocery-shelves`                        |                       2 / **5** / 16                        |       4.75% / **8.65%** / 15.91%       | Close-up shelf section (very small: 15 imgs)        |
| `retail-product-dataset`                 | 1 / **1** / 6 (mean 2.09; includes `mix` multi-item scenes) |       5.23% / **8.26%** / 14.32%       | **Closest to tạp hóa counter checkout (1–6 items)** |
| `iranian-snack-and-chips-detection-yolo` |                        0 / **3** / 7                        |      5.49% / **11.22%** / 22.22%       | Multi-item snack pouch scenes (3–7 items)           |

### 4.4 Visual Inspection & Data Quality Findings

![Visual Sample Grid of 5 Kaggle Datasets](charts/kaggle/kaggle_samples_grid.png)

Visual inspection of real samples revealed critical quality notes that aggregate statistics miss:

1. **`retail-product-dataset` (Row 3)** is a surprisingly strong structural match to Vietnamese _tạp hóa_ checkout scenes: handheld phone photos of Southeast Asian packaged items (_Aqua_ water, _Chitato_ chips, _Indomie_ instant noodles, _Pepsodent_ toothpaste, _Nice_ tissue, shampoo) on cluttered tables/counters, including multi-item `mix` scenes (up to 6 items). However, images have **white/black square letterboxing**, which must be stripped or accounted for in augmentation.
2. **`iranian-snack-and-chips-detection-yolo` (Row 4)** contains **90°-rotated raw video frames** (products are sideways in the 1080×1920 frame) with high frame-to-frame temporal correlation (`20250506_205726_mp4-*.jpg`). Good for rotation-invariant pouch detection, but split leakage across adjacent video frames should be monitored.
3. **`supermarket-shelves-dataset` (Row 1)** has remarkably tight, consistent human annotations across hundreds of densely packed items per shelf. Separating `Product` vs. `Price` tags is a bonus (prevents the detector from firing false positives on shelf price stickers).
4. **`grocery-shelves` (Row 2)** has only **15 annotated shelf images** (94 `Box` polylines), too small for standalone training — useful only as an auxiliary close-up shelf validation check.
5. **`grocery-image-classification-104-classes` (Row 5)** contains clean real-world supermarket handheld/shelf crops (zero corrupt images in 2,000-image audit), with some Klasson images already showing slight affine rotation padding.

---

## 5. Overlap with 100 Vietnamese Tạp Hóa SKUs & Gap Analysis

| VN Catalog Category (SKUs)     | Exact VN SKU Overlap on Kaggle | Form-Factor / Category Overlap                                                                                                       | Missing / Must-Collect Gap                                                                                                                       |
| :----------------------------- | :----------------------------: | :----------------------------------------------------------------------------------------------------------------------------------- | :----------------------------------------------------------------------------------------------------------------------------------------------- |
| `beverages` (28)               |           **0 / 28**           | Moderate (`soda`, `water`, milk cartons in Grocery-104; `aqua` PET bottle in SEA Retail)                                             | All VN cans/bottles (Coca-Cola VN 320ml, Red Bull gold 250ml, C2, Number 1, Sting, Trà Xanh 0 Độ, Revive, Bia Saigon/Tiger/333)                  |
| `instant_noodles_food` (18)    |           **0 / 18**           | Low (`indomie` pouch in SEA Retail)                                                                                                  | All VN instant noodles & cup noodles (Hảo Hảo 4 flavors, Omachi, Kokomi, Gấu Đỏ, Cung Đình, Modern, Đệ Nhất, Vissan/C.P. sausages, 3 Cô Gái)     |
| `snacks_confectionery` (18)    |           **0 / 18**           | High for form-factor (19 chip/biscuit classes in Iranian Snack YOLO; `chips`/`candy`/`cake` in Grocery-104; `chitato` in SEA Retail) | All VN brands (ChocoPie, Custas, Solite, Oreo VN, Cosy, Oishi, Poca/Lay's VN, Swing, O'Star, Doublemint/Cool Air/Xylitol gum, ChaCheer, Tân Tân) |
| `sauces_condiments` (18)       |           **0 / 18**           | Low (`oil`, `tomato_sauce`, `spices`, `vinegar` in Grocery-104)                                                                      | All VN bottles/pouches/cans (Chin-Su, Nam Ngư, Cholimex, Maggi VN, Neptune/Simply/Tường An, Ajinomoto, Knorr, Ông Thọ)                           |
| `household_personal_misc` (18) |           **0 / 18**           | Low (`pepsodent`, `tissue`, `shampoo` in SEA Retail)                                                                                 | **Severe gap**: áo mưa, bật lửa, bộ bài tây, pin Con Ó, bàn chải, dây dầu gội 6g, OMO/Aba, Sunlight, dầu gió xanh, khẩu trang, nhang muỗi        |

---

## 6. Actionable Recommendations for Downstream Issues

### For Detector Pretraining (#485 & #486)

1. **Use class-agnostic 1-class (`product`) detection** decoupled from SKU classification (matching `taphoa-mini`'s Detector + Embedder architecture).
2. **Stage 1 (General Retail Localization)**: Pretrain YOLO on **SKU110K** (Colab) + tiled crops from **`supermarket-shelves-dataset`** (9,967 `Product` boxes; explicitly exclude `Price` boxes as hard background negatives) + **`retail-product-dataset`** (380 SEA counter scenes) + **`iranian-snack-and-chips-detection-yolo`** (603 pouch scenes).
3. **Stage 2 (VN Tạp Hóa Adaptation)**: Fine-tune on programmatically composited 100-SKU Vietnamese counter/shelf scenes from **#484** (targeting 1–12 items/frame and 2%–25% relative bbox area to match phone checkout framing).

### For Embedder Metric-Learning & Hard Negatives (#485 & #486)

1. **Auxiliary Pretraining / Hard Negatives**: Use the **54 packaged classes** of **`grocery-image-classification-104-classes`** + ground-truth cropped instances from **`iranian-snack-and-chips-detection-yolo`** (strong same-brand/different-flavor hard negatives) and **`retail-product-dataset`**.
2. **Primary Target Training & Eval**: Because Kaggle has **0% exact VN SKU overlap**, embedder fine-tuning and Top-1/Top-5 retrieval evaluation (especially on the **35 `lookalike_group` clusters**) MUST rely on real VN product reference images collected in **#484** plus programmatic photometric/perspective/occlusion augmentation.
