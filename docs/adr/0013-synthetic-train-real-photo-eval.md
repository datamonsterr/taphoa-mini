# ADR 0013: Train on synthetic, evaluate on real phone photos

Status: Accepted · Date: 2026-12-07 · Protocol: [Capture protocol](../../ml/autoresearch/CAPTURE_PROTOCOL.md)

## Context

The vision autoresearch loop (`ml/autoresearch/`) selects detector, embedder and
post-processing changes by `val_end_to_end_f1` on `val_dev`. Gemini image generation
produced those scenes, alongside the training data. A loop that tunes against generated
scenes rewards matching the generator, not the camera in a tạp hóa. The production input
is a cheap Android phone photo of 1–6 products on a counter.

The owner is now photographing a real evaluation set. The loop needs fixed rules before
those photos arrive, so the photos cannot influence how they are split or scored.

## Decision

1. **Synthetic-only training.** Detector and embedder weights are fitted only on synthetic
   data (cut-paste and generated scenes) built from the 85 seen SKUs. No real checkout photo
   and no `ref_session` photo enters synthesis or training.
2. **Real-photo-only evaluation.** Keep/discard decisions and reported accuracy come only
   from real phone photos scored by `ml/autoresearch/real_eval.py`.
3. **Split by session, not by photo.** A session is one capture day (one shop setup, one
   lighting state). Whole sessions are assigned to splits with a seeded shuffle
   (`make_placeholder_real.split_sessions`). Random per-photo splits would let near-duplicate
   shots of the same basket appear on both sides.
4. **`real_dev` = ~30% of sessions** and is the only split used for keep/discard.
   **`real_test` = ~70% of sessions** and stays sealed until the final run. Scoring it
   requires `--unlock-test --unlock-reason "…"`. Each unlock is appended to the
   hash-chained `ml/autoresearch/real_test_unlocks.jsonl` before any scoring.
5. **References come from a separate `ref_session`.** It uses a different day from every
   checkout session and provides four views per SKU (front, back, 45°, tilted/lying) on a
   plain background. References are never cropped from `real_dev` or `real_test` photos.
   The manifest check rejects shared sessions and reused image files.
6. **15 unseen SKUs** (the existing `unseen_skus`) never enter synthesis or training. The
   harness enrols them only at evaluation time from `ref_session` photos. Unseen-SKU
   metrics are reported, but they are not used to pick hypotheses. `--hide-unseen` moves
   them from tuning output into a `.unseen.json` sidecar.
7. **Decision rule.** The primary metric is `real_dev_seen_f1`: end-to-end micro F1 over
   seen-SKU items on `real_dev`, using a k=4 gallery of all 100 SKUs. A candidate is
   **kept** only when the 95% CI lower bound of the paired, per-scene bootstrap ΔF1
   against the current best is above 0. A CI containing 0 is a **tie**. A CI entirely
   below 0 is a **discard**. Ties and discards both count toward the five-trial plateau.
   The bootstrap uses 2,000 resamples, seed 0, and the scene as the resampling unit.
8. **Old scores are not comparable.** `results.tsv` and its archived copy
   `ml/autoresearch/archive/results_gemini_benchmark_era.tsv` measure Gemini-generated
   scenes. Never compare or chart them against `results_real.tsv`.

## Consequences

- `eval_harness.py` stays byte-identical. Its SHA is locked in `benchmark_manifest.json`,
  and the Gemini-era loop still appends to `results.tsv`. Real mode lives in
  `real_eval.py`, which imports the shared detector, embedder, matching and config code.
  The real-photo manifest locks both harness files.
- `loop_controller.py --mode real` writes `results_real.tsv` with harness SHAs, model SHAs
  and Git commits, the gallery SHA, and the metrics path and SHA. It has no unseen-SKU
  columns. It recomputes the paired bootstrap from per-scene counts and does not trust
  the report's summary numbers.
- Every report includes per-scene TP/FP/FN counts and breakdowns by basket size, crop
  size, look-alike group, phone, lighting and session. It also includes a k = 1, 2, 4
  few-shot curve and full-pipeline latency as the median of at least 20 runs.
- With about 60 `real_dev` scenes, the paired CI is wide. Small real gains will often be
  ties. That is the intended price of not overfitting a small set.
- The placeholder set (`make_placeholder_real.py`) exists only to exercise the code. Its
  manifest is marked `placeholder: true`, and the controller refuses it without
  `--allow-placeholder`.

## Open decisions

- Whether to include the empty background photos in `real_dev` and `real_test` as
  zero-item scenes (current default, so false positives count) or to keep them as a
  separate false-positive split.
- Whether `real_dev` should get one more session after the first full capture if its
  seen-SKU coverage is thin.
