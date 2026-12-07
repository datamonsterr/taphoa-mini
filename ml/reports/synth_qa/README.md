# Phase 3 synthesis QA

The grid shows 16 multi-SKU scenes from a 50-scene batch at seed 42. Green boxes enclose visible product masks. Captions list the product count, surface, any clutter prop, and the camera effects applied to that tile.

Run from the repository root with a Python environment containing Pillow, NumPy, and PyYAML and an extracted `references_100_v2` catalog. The grid reuses indexed catalog cutouts. Some inherit rough edges or extra objects from their source photos, and SKUs without a cached photo use catalog artwork.

```bash
ml/.venv/bin/python ml/autoresearch/synth_scene_generator.py \
  --reuse-catalog-cutouts --seed 42 --n-scenes 50 --out-dir ml/.cache/synth_qa_catalog_seed42 \
  --qa-grid ml/reports/synth_qa/synth_qa_grid.png \
  --qa-scenes 40 36 17 44 7 5 8 13 23 38 45 26 18 48 32 20
```
