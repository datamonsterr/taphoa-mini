# Programmatic Synthetic Vietnamese Tạp Hóa Dataset — EDA & Validation Report

**Tracking Issue**: #484 (Parent Epic: #481)  
**Catalog Origin**: `builtin_25_vn_demo`  
**Deterministic Seed**: `42`  
**Resolution**: `800x600`

## 1. Executive Summary

| Metric                                      | Value                                                 |
| ------------------------------------------- | ----------------------------------------------------- |
| Total SKUs                                  | **25**                                                |
| Real-Photo SKUs vs Procedural Fallback      | **22 real (88.0%)** / 3 fallback                      |
| Collected Reference Images                  | **87** (81 real, 6 fallback; 0 dupes dropped)         |
| Synthesized Checkout Scenes                 | **600** (`train`: 420, `val`: 90, `test`: 90)         |
| Total Object Instances (YOLO BBoxes)        | **2642** (88.3% from real product photos)             |
| Items per Scene (min / mean / max)          | 1 / **4.40** / 8                                      |
| Hard-Negative Look-Alike Scenes             | **196** (32.7%)                                       |
| Class Balance (min / max instances per SKU) | 88 / 116 (ratio 1.32x)                                |
| A1 Few-Shot Manifest (`a1/manifest.json`)   | **87** enrollment refs, **419** held-out test queries |

## 2. Automated Integrity & A1 Compatibility Checks

All automated pipeline checks match `apps/backend/crates/recognition/examples/embed_accuracy.rs`:

| Check                                              | Result   | Details                              |
| -------------------------------------------------- | -------- | ------------------------------------ |
| YOLO BBox Validity (`0 <= cx,cy,w,h <= 1`)         | **PASS** | 2642 boxes checked, 0 invalid        |
| Train / Val / Test Split Isolation                 | **PASS** | 0 overlapping scene IDs              |
| A1 Manifest Strict Schema (`deny_unknown_fields`)  | **PASS** | Only `references` and `queries` keys |
| A1 Query-to-Reference Coverage                     | **PASS** | 0 orphan queries                     |
| A1 Zero Duplicate Decoded Crops (SHA-256 + 8% pad) | **PASS** | 0 duplicate pixel hashes             |

## 3. Reference Source Breakdown (Real vs Procedural Fallback)

| Source                | Reference Images | Share |
| --------------------- | ---------------- | ----- |
| `wikimedia_commons`   | 43               | 49.4% |
| `openfoodfacts_world` | 26               | 29.9% |
| `openfoodfacts_vn`    | 12               | 13.8% |
| `procedural_fallback` | 6                | 6.9%  |

![Real vs Procedural Fallback Ratio](charts/synthetic/real_vs_fallback_ratio.png)

## 4. Class Balance & Scene Composition

Round-robin balanced SKU scheduling ensures uniform training coverage across all SKUs while injecting look-alike co-occurrence scenes (`lookalike_prob=0.35`) to harden the embedder and detector against visually similar Vietnamese brands (e.g., Coca-Cola vs Pepsi, Red Bull vs Number 1 vs Sting, C2 vs Không Độ, La Vie vs Aquafina, Hảo Hảo vs Omachi).

![Class Balance](charts/synthetic/class_balance.png)

![Items per Scene and Backgrounds](charts/synthetic/items_per_scene.png)

## 5. Bounding Box Geometry & Occlusion Statistics

- **Normalized BBox Area**: median `0.0541`, P10 `0.0186`, P90 `0.1458`
- **BBox Aspect Ratio (W/H)**: median `0.83`, P10 `0.49`, P90 `1.39`
- **Partial Occlusion**: `39.0%` of instances have partial overlap (capped at `max_iou=0.3` so products remain recognizable).

![Bounding Box Distributions](charts/synthetic/bbox_distributions.png)

## 6. Vietnamese Tạp Hóa Camera & Lighting Domain Randomization

- **Scene Brightness (0–255 grayscale)**: mean `131.9`, std `36.4`, range `[47.1, 230.5]`
- **Scene Contrast (grayscale std)**: mean `29.8`, range `[9.3, 63.2]`

![Lighting and Occlusion Stats](charts/synthetic/lighting_brightness_stats.png)

## 7. Visual Contact Sheet (Sample Synthesized Checkout Scenes)

![Synthetic Checkout Scenes Grid](charts/synthetic/synthetic_scenes_grid.png)

## 8. Reproducing on Full 100-SKU Catalog

Once `ml/data/catalog_100_vn_skus.json` is merged from #482, regenerate the full 100-SKU dataset deterministically with:

```bash
ml/.venv/bin/python ml/scripts/collect_vn_references.py \
  --catalog ml/data/catalog_100_vn_skus.json \
  --output-dir ml/.cache/references \
  --max-per-sku 4 --seed 42

ml/.venv/bin/python ml/scripts/synthesize_dataset.py \
  --references-dir ml/.cache/references \
  --output-dir ml/.cache/synthetic_dataset \
  --num-scenes 2000 --seed 42

ml/.venv/bin/python ml/scripts/eda_dataset.py \
  --dataset-dir ml/.cache/synthetic_dataset \
  --references-dir ml/.cache/references
```
