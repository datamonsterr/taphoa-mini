# Phase 3 cut-paste synthesis

Run from the repository root. For fresh matting, install `ml/autoresearch/requirements-synthesis.txt` in a worktree-local Python environment with PyYAML. The first run downloads BiRefNet General Lite weights and mattes opaque reference photos with CPU ONNX Runtime. The model and resulting soft-alpha cutouts are cached under `synthesis.matting.cache_dir`. Set `OMP_NUM_THREADS` to limit matting threads on shared hosts.

```bash
OMP_NUM_THREADS=2 ml/.venv/bin/python ml/autoresearch/synth_scene_generator.py \
  --seed 42 --n-scenes 600 --out-dir ml/.cache/synth_scenes
```

`synthesis.references_dir` points to the indexed V2 catalog. All 85 manifest-listed seen SKUs must have references. The generator uses product photos where available and the indexed procedural artwork for the 32 seen SKUs whose V2 entries lack photos. It filters unseen and off-catalog IDs before sampling. `gemini_enabled` defaults to `false` and gates Gemini's separate `pilot` and `batch` modes.

Set `synthesis.background_dir` to a directory of product-free Phase 1 counter photos. Otherwise the generator caches seeded wood, tile, cloth, and tray textures under `synthesis.background_cache_dir`. Raw scenes and cached surfaces stay outside Git.

Scenes contain one to six products. Sampling injects pairs from catalog look-alike groups and placement varies lying, tilted, and stacked poses. Placement retries keep each sampled item and cap cumulative occlusion at 40%, including by foreground clutter. YOLO labels are tight boxes around the remaining visible product masks. Bags, specimen banknotes, receipts, and hands are sized relative to the same scene scale and have no labels.

Toggle `synthesis.effects.motion_blur`, `defocus_blur`, `jpeg`, `white_balance`, `sensor_noise`, and `glare` independently. Each scene records the effects it receives. Scenes are stored as PNGs, with optional JPEG compression applied before lossless storage.

Real-photo evaluation and the training and synthesis galleries composite transparency over shared gray `(128, 128, 128)`. The locked legacy `eval_harness.py` intentionally keeps its `(240, 240, 240)` gallery matte. Regenerate any local placeholder real-photo manifest after changing `real_eval.py`, since the manifest locks that file's SHA.

The [QA grid](../reports/synth_qa/synth_qa_grid.png) reuses indexed alpha cutouts to check layout, labels, surfaces, and camera effects without a cold CPU matting run. See the [QA reproduction command](../reports/synth_qa/README.md).

For autoresearch training, pass `--synth-config ml/autoresearch/configs/path2_phase3_mixed.yaml` or `path2_phase3_cutpaste.yaml` to `train_iteration.py`. The Phase 3 backend uses the verified benchmark manifest and the training CLI's gallery, reuses indexed alpha cutouts, and draws synthetic detector validation scenes from a separate seed. Gallery crops use the locked harness's enrollment matte `(240, 240, 240)`.

`synthesis.training_scenes` sets the training scene count. `synthesis.photoreal_fraction` controls the share of scene and crop entries drawn from `photoreal_train`. The trainer repeats verified sources to fill the requested share when needed and records unique and repeated counts in `hybrid/training_mix.json`. Set `synthesis.generator: legacy` with a 1–5 item basket range to use the original compositor.
