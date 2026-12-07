# Final 100-SKU Vietnamese Tạp Hóa Best-Fit Dataset & Combined EDA

**Tracking**: Epic [#481](https://github.com/datamonsterr/taphoa-mini/issues/481) (integrates #482, #483, #484, #485, #487; feeds #486 Colab GPU tuning)  
**Assembly Script**: [`ml/scripts/build_final_dataset.py`](../scripts/build_final_dataset.py) (deterministic `seed = 42`)  
**Local Cache (gitignored, symlinked at `ml/.cache/final_dataset/`)**: `/home/dat/.cache/taphoa-ml/final_dataset/` (**128.3 MB** new files + symlinks to `world_vn_filtered/` & `references_100/`; `references_100/` = **45.3 MB**)

---

## 1. Executive Summary & Integrity Gates

| Check / Metric                        | Value                                                                              | Status |
| ------------------------------------- | ---------------------------------------------------------------------------------- | ------ |
| **Canonical SKU Catalog**             | **100 VN tạp hóa SKUs** (85 Seen + 15 Held-Out Open-Set)                           | PASS   |
| **Real Photo Coverage (100 SKUs)**    | **70/100 SKUs real (70.0%)**, **236** real + **33** fallback refs                  | PASS   |
| **Detector Stage 1 (Joint)**          | **1,480** train / **240** val / **240** test (`nc=1` `product`)                    | PASS   |
| **Detector Stage 2 (Checkout Focus)** | **1,280** train (VN Synth + Real RPC, drops SKU-110K)                              | PASS   |
| **Detector Open-Set Eval**            | **150** scenes (exclusively 15 Held-Out Unseen SKUs)                               | PASS   |
| **Detector Multiclass Ablation (D4)** | **85** Seen VN SKU classes (`data_multiclass.yaml`)                                | PASS   |
| **Embedder Training Pool**            | **3,737** crops across 4 weighted tiers (`1.0 / 0.6 / 0.3`)                        | PASS   |
| **A1 Seen Retrieval Benchmark**       | **85** SKUs, **219** refs, **680** queries (`embed-accuracy.sh` strict schema)     | PASS   |
| **A1 Open-Set Benchmark**             | **15** Unseen SKUs, **50** refs, **120** queries + **150** unknown queries (AUROC) | PASS   |
| **SKU Leakage (Seen ∩ Open-Set)**     | **0** (embedder train open-set SKUs: **0**, excluded open-set brand crops: **28**) | PASS   |
| **YOLO BBox Validity**                | **45,417** boxes checked, **0** invalid, **0** multiclass invalid                  | PASS   |
| **A1 Duplicate Pixel Hashes**         | Seen: **0** · Open-Set: **0**                                                      | PASS   |

---

## 2. Unified Dataset Composition (Detector & Embedder)

![Final Dataset Composition](charts/final/final_dataset_composition.png)

### Detector Splits (`detector/`, YOLO class `0 = product`)

| Split                         | VN Synthetic (Seen / Open-Set) | Real RPC Checkout (Symlink) | Real SKU-110K Shelves (Symlink) | Total Images | YAML Config                       |
| ----------------------------- | -----------------------------: | --------------------------: | ------------------------------: | -----------: | --------------------------------- |
| **Train (Stage 1 Joint)**     |                          1,000 |                         280 |                             200 |    **1,480** | `detector/data_stage1.yaml`       |
| **Train (Stage 2 Checkout)**  |                          1,000 |                         280 |                               0 |    **1,280** | `detector/data_stage2.yaml`       |
| **Val (In-Domain)**           |                            180 |                          35 |                              25 |      **240** | `detector/data_stage1.yaml`       |
| **Test (In-Domain)**          |                            180 |                          35 |                              25 |      **240** | `detector/data_stage1.yaml`       |
| **Test (Open-Set 15 Unseen)** |                            150 |                           0 |                               0 |      **150** | `detector/data_openset_test.yaml` |

### Embedder Training Tiers (`embedder/train_manifest.jsonl`)

| Tier             | Description                                                                   | Sampling Weight |     Count |
| ---------------- | ----------------------------------------------------------------------------- | --------------: | --------: |
| `vn_seen_ref`    | Clean real/verified reference photos for the 85 Seen SKUs                     |           `1.0` |       219 |
| `vn_seen_synth`  | Multi-angle augmented checkout crops from `vn_train` (85 Seen SKUs)           |           `1.0` |     1,360 |
| `exact_vn_brand` | Verified global VN brands from `world_vn_filtered` (open-set brands excluded) |           `0.6` |       625 |
| `vn_equivalent`  | Asian/packaged hard-negative crops (RPC, SEA OFF, Freiburg, GroceryStore)     |           `0.3` |     1,533 |
| **Total**        |                                                                               |                 | **3,737** |

---

## 3. 100-SKU Real Coverage & Leakage-Free 85/15 Split

![100-SKU Coverage and Split](charts/final/final_100_sku_coverage.png)

- **15 Held-Out Open-Set SKUs** (stratified 3 per category; strictly excluded from detector train, embedder train, and open-set-only global brand crops):  
  `7up-can-320ml`, `aquafina-water-pet-500ml`, `bia-saigon-special-can-330ml`, `hao-hao-mi-xao-tom-hanh-75g`, `chao-tuoi-sg-food-thit-bam-240g`, `banh-mi-tuoi-kinh-do-bo-sua-80g`, `cosy-marie-136g`, `cool-air-gum-bac-ha`, `dau-phong-tan-tan-cot-dua-90g`, `ajinomoto-bot-ngot-454g`, `knorr-hat-nem-thit-than-400g`, `aji-ngon-hat-nem-heo-400g`, `bo-bai-tay-52-la`, `ban-chai-danh-rang-ps-long-to`, `bot-giat-omo-400g`
- **85 Seen SKUs** preserve all major Vietnamese look-alike confusion families (`cocacola_cans`, `pepsi_cans`, `energy_drinks_can`, `energy_drinks_bottle`, `vinamilk_cartons`, `th_true_milk_cartons`, `haohao_noodles`, `omachi_noodles`, `fish_sauce_bottles`, `chili_sauce_bottles`, `soy_sauce_bottles`, `c2_tea_bottles`, `lays_chips`, `oishi_snacks`, `oreo_biscuits`) for Brand-Family PK hard-negative mining.

---

## 4. Bounding Box Regime Comparison (VN Synth vs RPC vs SKU-110K)

![Detector BBox Comparison](charts/final/final_detector_bbox_comparison.png)

| Source Regime             | Mean Boxes / Image | Median Boxes / Image | Median Norm Area (%) | Role in Two-Stage Training                                                 |
| ------------------------- | -----------------: | -------------------: | -------------------: | -------------------------------------------------------------------------- |
| **VN Synthetic Checkout** |               4.41 |                  4.0 |                5.73% | Primary VN packaging + look-alike co-occurrence (Stage 1 & Stage 2)        |
| **Real RPC Checkout**     |               7.24 |                  7.0 |                3.33% | Real Asian checkout counter geometry & lighting anchor (Stage 1 & Stage 2) |
| **Real SKU-110K Shelves** |             144.93 |                138.0 |                0.25% | Dense-pack occlusion regularizer (Stage 1 only; dropped in Stage 2)        |

---

## 5. Visual Verification Contact Sheet

![Final Dataset Samples Contact Sheet](charts/final/final_samples_contact_sheet.png)

---

## 6. Colab GPU Transfer & Reproducibility (for Wave 3 / #486)

Because `ml/.cache/` is gitignored and `final_dataset/` uses symlinks locally to stay within disk limits (**128.3 MB** new files on disk), Wave 3 can pack a self-contained portable archive (dereferencing all symlinks) before uploading to Colab:

```bash
# Reassemble deterministically (seed=42):
ml/.venv/bin/python ml/scripts/build_final_dataset.py --seed 42

# Pack a self-contained portable archive for Colab GPU upload (dereferences symlinks):
tar -chzf /tmp/final_dataset.tar.gz -C /home/dat/.cache/taphoa-ml final_dataset

# Run automated integrity & leakage test suite:
ml/.venv/bin/pytest ml/tests/test_pipeline.py
```
