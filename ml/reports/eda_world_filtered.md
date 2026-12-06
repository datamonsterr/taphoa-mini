# Global ("World") Retail Dataset Mining, VN-Market Filtering & EDA Report

**Tracking Issue**: [#487](https://github.com/datamonsterr/taphoa-mini/issues/487) (Parent Epic: [#481](https://github.com/datamonsterr/taphoa-mini/issues/481))
**Filter Taxonomy**: [`ml/data/world_vn_filter_taxonomy.json`](../data/world_vn_filter_taxonomy.json)
**Extraction Script**: [`ml/scripts/filter_world_for_vn.py`](../scripts/filter_world_for_vn.py)
**Local Extracted Cache (gitignored)**: `ml/.cache/world_vn_filtered/` (**2,886 verified images**, **53,546 YOLO bounding boxes**, **222 MB** on disk)

---

## 1. Executive Summary

To augment Vietnamese-specific convenience store (_tạp hóa_) product recognition with large-scale global retail data without polluting the dataset with irrelevant Western-only items (e.g., loose European produce, large baking flour bags, canned beans, or glass jam jars), we mined **5 major global/world retail, checkout, and product databases**, applied a programmatic Vietnamese-market appropriateness filter, and extracted a clean, deduplicated, quality-verified local dataset:

| Metric                                              | Value                                                                                                      |
| --------------------------------------------------- | ---------------------------------------------------------------------------------------------------------- |
| **Global records scanned**                          | **18,750**                                                                                                 |
| **Passed VN-market filter**                         | **2,944** (15.7% selective retention)                                                                      |
| **Downloaded, deduplicated & quality-verified**     | **2,886** (98.0% pass rate; 0 corrupt/tiny `<64px` files; 2,886 unique SHA-256)                            |
| **Embedder product crops** (`embedder_crops/`)      | **2,186** images across **13 VN tạp hóa categories**                                                       |
| **Multi-item detector scenes** (`detector_scenes/`) | **700** images + **53,546** class-agnostic YOLO (`product`) bboxes                                         |
| **Tier breakdown**                                  | `exact_vn_brand`: **652** (22.6%) · `vn_equivalent`: **1,534** (53.2%) · `detector_scene`: **700** (24.3%) |
| **Local disk footprint**                            | **222 MB** (`ml/.cache/world_vn_filtered/`, max 1280px JPEG q=88)                                          |

### Local Cache Structure (`ml/.cache/world_vn_filtered/`)

```text
ml/.cache/world_vn_filtered/
├── embedder_crops/
│   └── <vn_category>/<brand_or_sku>/<id>.jpg   # 2,186 clean product crops (13 VN categories)
├── detector_scenes/
│   ├── images/<source>_<id>.jpg                # 700 multi-item checkout & dense shelf scenes
│   └── labels/<source>_<id>.txt                # 700 YOLO label files (class 0 = product, 53,546 boxes)
├── manifest.jsonl                              # Full per-image metadata (source, tier, category, sha256, bbox stats)
└── funnel_stats.json                           # Exact per-source filtering funnel counts
```

---

## 2. Global-to-VN Filtering Funnel by Source

![Global-to-Vietnam Market Filtering Funnel](charts/world_filtered/world_filter_funnel.png)

| Global Source                         | Upstream Origin                                         |    Scanned | VN-Filtered | Verified Saved | Tier(s) Contributed                                | What Was Filtered Out                                                                                                                                                                                                                                                                            |
| ------------------------------------- | ------------------------------------------------------- | ---------: | ----------: | -------------: | -------------------------------------------------- | ------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------ |
| **OpenFoodFacts / Beauty / Products** | API v2 (`world.open{food,beauty,products}facts.org`)    |      7,853 |         918 |        **912** | `exact_vn_brand` (652) + SEA `vn_equivalent` (260) | Non-VN brands, missing front photos, unmapped categories, 5 low-res/corrupt images                                                                                                                                                                                                               |
| **RPC Checkout Crops**                | HuggingFace `finedet/rpc` (`train`, streaming)          |      2,600 |         424 |        **424** | `vn_equivalent`                                    | Balanced per-supercategory cap across 17 Asian CVS categories (drinks, noodles, snacks, gum, personal care, tissue, stationery)                                                                                                                                                                  |
| **RPC Checkout Scenes**               | HuggingFace `finedet/rpc` (`validation`, streaming)     |        350 |         350 |        **350** | `detector_scene`                                   | Scenes with `<2` objects (all 350 had 4–10 items on a checkout table)                                                                                                                                                                                                                            |
| **SKU-110K Retail Shelves**           | HuggingFace `finedet/sku110k` (`validation`, streaming) |        360 |         350 |        **350** | `detector_scene`                                   | Extreme outliers outside `[5, 250]` bboxes/scene (10 scenes excluded)                                                                                                                                                                                                                            |
| **Freiburg Groceries**                | Kaggle `mayarmohamedswilam/freiburg-groceries`          |      4,947 |         600 |        **600** | `vn_equivalent`                                    | Rejected 9/25 EU-centric classes (`BEANS`, `CEREAL`, `CORN`, `FLOUR`, `HONEY`, `JAM`, `NUTS`, `RICE`, `SUGAR`); kept 16 packaged classes (`SODA`, `WATER`, `JUICE`, `MILK`, `CHIPS`, `CHOCOLATE`, `CANDY`, `CAKE`, `COFFEE`, `TEA`, `OIL`, `TOMATO_SAUCE`, `VINEGAR`, `SPICES`, `FISH`, `PASTA`) |
| **GroceryStoreDataset**               | GitHub `marcusklasson/GroceryStoreDataset`              |      2,640 |         302 |        **250** | `vn_equivalent`                                    | Rejected all loose fresh fruit & vegetables (~88.6% of dataset); kept only 5 packaged carton/bottle classes (`Juice`, `Milk`, `Oat-Milk`, `Soy-Milk`, `Yoghurt`)                                                                                                                                 |
| **Total**                             | **5 Global Sources (6 Pipelines)**                      | **18,750** |   **2,944** |      **2,886** | **3 Tiers**                                        | **15,806 irrelevant/excess records filtered out**                                                                                                                                                                                                                                                |

---

## 3. VN Tạp Hóa Categories, Global Brands & Filter Tiers

![VN-Market Filtered Categories, Global Brands & Tiers](charts/world_filtered/world_vn_category_brand_dist.png)

### Key Coverage Observations

- **All 13 Vietnamese tạp hóa categories are populated**:
  - **Beverages** lead overall (`beverages_soft_drinks`: 437, `beverages_dairy_coffee`: 399, `beverages_alcohol`: 113, `beverages_energy`: 43, `beverages_water`: 34 — **1,026 beverage crops total**, matching the highest-turnover segment in Vietnamese tạp hóa).
  - **Pantry, snacks & personal care** are strongly represented: `condiments_cooking` (291), `personal_care` (269 — boosted by OpenBeautyFacts for Colgate, Sensodyne, Pantene, Dove, Lifebuoy, Head & Shoulders, Clear, Sunsilk), `biscuits_cakes` (173), `confectionery_gum` (167), `instant_noodles` (83), `snacks_chips` (73), `convenience_misc` (57 — BIC lighters, Energizer/Duracell batteries, RPC stationery), and `household_cleaning` (47 — OMO, Ariel, Comfort, Downy, Sunlight via OpenProductsFacts).
- **SEA Country Representation in OpenFoodFacts**: Prioritizing `sea_priority_countries` yielded **352 Southeast/East Asian packaged products** directly from `thailand` (83), `singapore` (65), `japan` (55), `vietnam` (54), `indonesia` (50), and `south-korea` (45), alongside global brand SKUs (France/Germany/US/UK) for multi-angle brand-logo invariance.
- **Exact Global Brands Ubiquitous in Vietnam (652 images)**: Balanced coverage (~20 images each for top brands: Fanta, Monster, Pringles, Oreo, Schweppes, Mirinda, Red Bull, Nescafé, Tiger Beer, Strongbow, Pocky, Knorr, Heinz, Nongshim, Mama Noodles, Colgate, Sensodyne, Pantene, Dove, Lifebuoy, plus Coca-Cola, Pepsi, 7Up, Sprite, Milo, Ovaltine, Mentos, KitKat, Snickers, M&M's, Chupa Chups, Maggi, Ajinomoto, OMO, Downy, BIC, Duracell, Energizer).

---

## 4. Image Resolution, Aspect Ratio & Bounding Box Geometry

![Image Quality, Resolution & Bounding Box Geometry Statistics](charts/world_filtered/world_resolution_bbox_stats.png)

### Geometry & Scale Insights

1. **Clean, Zero-Corruption Quality**: Every image meets `min(w, h) >= 64px` and `aspect_ratio <= 6.0`. High-res scenes were normalized to max `1280px` on the longest side while preserving exact `[0, 1]` YOLO coordinates, keeping disk usage to **222 MB** without sacrificing detector resolution.
2. **Complementary Two-Regime Detector Data (53,546 total YOLO boxes)**:
   - **`rpc_checkout_scenes` (350 images, 2,533 boxes)**: Mean **7.2 items/scene** (range 4–10), median box area **3.33%** of image area, square `1280×1280` overhead counter framing. This closely mirrors a customer placing a basket of 3–10 items onto a Vietnamese tạp hóa checkout counter for multi-item scanning.
   - **`sku110k_shelves` (350 images, 51,013 boxes)**: Mean **145.8 items/scene** (range 40–245), median box area **0.24%** of image area, portrait/landscape retail aisle framing. This provides strong dense-pack, partial-occlusion, and background-clutter supervision so the detector does not collapse when scanning tightly packed tạp hóa shelves or wall racks.
3. **Crop Aspect Ratio Alignment**: Embedder crops span tall bottles/cans (`AR ~ 0.4–0.75`), square boxes/pouches (`AR ~ 1.0`), and wide horizontal biscuit/noodle packs (`AR ~ 1.3–2.0`), matching the natural packaging diversity of Vietnamese convenience stores.

---

## 5. Visual Verification Contact Sheet

![Visual Contact Sheet of Real Extracted Global Samples](charts/world_filtered/world_filtered_samples_grid.png)

Visual spot-checking across all 5 sources confirms:

- **Row 1 (OpenFoodFacts / Beauty / Products)**: Authentic consumer-grade photos (hand-held, counter, store shelf) of exact global brands sold in Vietnam (Downy, Mentos, Head & Shoulders, Oreo, Pringles).
- **Row 2 (RPC Checkout Crops)**: Clean Asian convenience-store packaging (Vitasoy soy milk carton, pocket tissue pack, Asian biscuit box, canned food, herbal candy box) — near-identical form factor and typography density to Vietnamese tạp hóa SKUs.
- **Row 3 (Freiburg & GroceryStoreDataset)**: Real smartphone in-store shelf/hand-held photos of packaged drinks, cartons, sauces, and tea boxes — valuable lighting and background-clutter diversity.
- **Row 4 (RPC Checkout Scenes)** & **Row 5 (SKU-110K Shelves)**: Tight, pixel-accurate YOLO bounding boxes verified after `1280px` resize.

---

## 6. Domain Transfer Assessment & Training Weighting Recommendations

### How Well Global/Asian Packaging Transfers to Vietnamese Tạp Hóa

| Aspect                                                                 | Transfer Quality       | Notes                                                                                                                                                                                                                                                                     |
| ---------------------------------------------------------------------- | ---------------------- | ------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------- |
| **Class-agnostic objectness (Detector)**                               | **Very High (9/10)**   | RPC checkout counters (4–10 overlapping Asian packages) + SKU-110K dense shelves transfer directly to detecting _any_ SKU on a Vietnamese counter or shelf.                                                                                                               |
| **Global VN brands (`exact_vn_brand`)**                                | **High (8/10)**        | Logo, colorways, and bottle/can silhouettes (Coca-Cola, Red Bull, Oreo, Pringles, Colgate, Dove, Downy, Heineken, Tiger) are nearly identical in Vietnam; minor localized Vietnamese text differences act as natural augmentation.                                        |
| **Asian packaging equivalents (RPC + SEA OFF)**                        | **High (8/10)**        | Cylindrical cans, Tetra Pak cartons, foil chip pouches, instant noodle cups/packs, and tissue packs match VN geometry closely; ideal for hard-negative mining so the embedder learns fine-grained brand/flavor discrimination rather than just shape/color.               |
| **European packaged items (Freiburg / GroceryStore)**                  | **Medium (6/10)**      | Useful for lighting, hand-held occlusion, and carton/bottle shape invariance, but should be down-weighted during final VN SKU embedder fine-tuning.                                                                                                                       |
| **Remaining Gaps (Must Come from VN-Specific Collection & Synthetic)** | **VN-Local Core SKUs** | Domestic Vietnamese leaders (Hảo Hảo, Omachi, Cung Đình, Vinamilk, TH True Milk, Trà Xanh Không Độ, C2, Number 1, Chinsu, Nam Ngư, Bò Húc VN 250ml gold can, 333/Bia Sài Gòn, thuốc lá/bật lửa VN) are not well covered globally and must anchor the VN-specific dataset. |

### Recommended Training Sampling Weights (When Merging with VN-Specific Dataset)

1. **Product Detector (YOLO / class-agnostic `product`)**:
   - **Pretrain / Joint Stage 1**: Mix **50% VN-specific + programmatic synthetic tạp hóa counter scenes**, **30% `rpc_checkout_scenes`** (direct counter-checkout geometry match), and **20% `sku110k_shelves`** (dense shelf & occlusion regularizer).
   - **Fine-tune Stage 2 (last 20–30% epochs)**: Shift to **75% VN-specific + synthetic counter scenes** and **25% `rpc_checkout_scenes`** (drop SKU-110K in final epochs so NMS/anchor priors specialize for 1–15 item counter scans rather than 150-item supermarket aisles).
2. **Product Embedder (DINOv2 / SigLIP2 Metric Learning)**:
   - **Positives & Class Prototypes**: Use **VN-specific SKU references (weight `1.0`)** + **`exact_vn_brand` crops (weight `0.5–0.7`)** for matching global brands.
   - **Hard-Negative Mining & Representation Regularization**: Use **`vn_equivalent` crops (weight `0.25–0.35`, prioritizing RPC + SEA OpenFoodFacts over Freiburg/GroceryStore)** as in-batch hard negatives (e.g., visually similar cans/cartons/pouches) so cosine similarity thresholds stay sharp on unseen tạp hóa products.

---

## 7. Reproducibility

```bash
# Full mining, VN-market filtering, extraction & EDA chart generation:
ml/.venv/bin/python ml/scripts/filter_world_for_vn.py

# Regenerate all 4 EDA charts from existing local cache without re-downloading:
ml/.venv/bin/python ml/scripts/filter_world_for_vn.py --eda-only
```
