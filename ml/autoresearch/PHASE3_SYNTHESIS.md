# Phase 3 cut-paste synthesis

`synth_scene_generator.py` builds seeded YOLO scenes from real catalog reference photos. Run from the repository root:

```bash
ml/.venv/bin/python ml/autoresearch/synth_scene_generator.py --seed 42 --n_scenes 600 --out_dir ml/.cache/synth_scenes --qa-grid ml/reports/synth_qa/grid.png
```

Configure `synthesis.references_dir`, `background_dir`, and `split_manifest` in `synth_config.yaml`. `gemini_enabled` defaults to `false`; Gemini `pilot` and `batch` modes refuse to run unless enabled. Generated labels come only from cut-paste layer masks. `matting` selects rembg's lightweight `u2netp` model and alpha-matting thresholds; inference explicitly uses CPU. Install its CPU extra in the worktree venv with `pip install -r ml/autoresearch/requirements-synthesis.txt`; first use downloads model weights into the configured local cache. Existing transparent cutouts are bypassed so raw reference photos get the selected matting model. Rows marked `procedural_fallback` are excluded.

Enable or disable `effects.motion_blur`, `defocus_blur`, `jpeg`, `white_balance`, `sensor_noise`, and `glare` individually. `lying_prob`, `stacked_prob`, and `max_occlusion` control item poses and visibility. Products hidden by more than 40% are omitted; labels use the remaining visible alpha mask's tight box. The generator refuses any input reference index containing one of the manifest's 15 unseen SKUs.

Matting choice: rembg's `u2netp` was selected over SAM 2 after checking current PyPI and Meta docs. It exposes a PIL image API, reusable model sessions, alpha matting, and a lightweight CPU model. Meta's SAM 2 image predictor requires a separate checkpoint and PyTorch 2.5.1+ installation, with optional custom CUDA compilation. See [rembg PyPI usage](https://pypi.org/project/rembg/) and [official SAM 2 installation and inference](https://github.com/facebookresearch/sam2).

Letterbox fill is shared as `(128, 128, 128)`, matching training's neutral gray padding; the gallery now composites transparent references over the same gray instead of `(240, 240, 240)`.
