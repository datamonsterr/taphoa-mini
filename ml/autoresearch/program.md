# Vision autoresearch for Vietnamese tạp hóa

Improve class-agnostic detection and SKU retrieval on 1–5 item checkout photos. Optimize `val_end_to_end_f1` on `val_dev`. Use the unseen-index measurements to track enrollment of 15 held-out SKUs from reference images at evaluation time.

## Editable files

Edit `train_iteration.py`, `synth_config.yaml`, and candidate synthesis or inference configs under `ml/autoresearch/`. Commit one hypothesis at a time. Keep run metrics, model artifacts, and generated images in the cache outside Git. Append `results.tsv` through the controller.

## Immutable files

Keep `eval_harness.py`, `benchmark_manifest.json`, `benchmark_manifest.sha256`, all split manifests and their scene images, and the evaluation reference assets fixed. Keep `locked_test` sealed until the stopping rule fires. Use only the 85 seen SKUs and `photoreal_train` for fitting detector and embedder weights, plus seen-only deterministic cut-paste. Keep `val_dev`, `unseen_index_test`, and the 15 unseen SKUs out of weight training. Use the same evaluation reference assets for every candidate. Reserve the unseen-index results for reporting rather than hypothesis selection.

The benchmark combines a stratified 100-scene Gemini Lite batch with 45 pre-existing Banana families. Banana scenes also include six-item baskets. The canonical V3 unseen SKUs occur in 25 Banana families, so those families belong to `unseen_index_test`. The Lite plan reserves one unseen family at each requested basket size. The manifest records actual family counts and item-count histograms. Use it to verify family membership and SHA-256 locks.

## Set up a run

Run from the repository root with a Python environment containing Pillow, NumPy, ONNX Runtime, and PyYAML. The training runtime also needs PyTorch, Ultralytics, OpenCV, and the V2 embedder dependencies used by `ml/train/`. Reuse the local benchmark cache or download the archive from Hugging Face. On Colab, use a GPU runtime and set `benchmark` to its cache or mounted archive path. The Hugging Face benchmark archive still extracts `references_100_v2/`. Gallery v3 is internal-evaluation-only under [ADR 0014](../../docs/adr/0014-reference-gallery-v3.md); archive publication remains pending licensing review.

```bash
cache="$HOME/.cache/taphoa-ml"
revision=$(python -c 'import json; print(json.load(open("ml/autoresearch/hf_artifacts.json"))["benchmark"]["revision"])')
hf download datamonsterr/taphoa-vn-100sku-dataset autoresearch/benchmark.tar.gz \
  --repo-type dataset --revision "$revision" --local-dir "$cache/hf"
tar -xzf "$cache/hf/autoresearch/benchmark.tar.gz" -C "$cache"
benchmark="$cache/autoresearch_benchmark"
python ml/autoresearch/loop_controller.py --benchmark-root "$cache/autoresearch_benchmark" verify-integrity
```

The archive extracts `references_100_v2/` beside `autoresearch_benchmark/`; CI remains on v2 pending licensing review. For local evaluation, pass `--gallery "$HOME/.cache/taphoa-ml/references_100_v3"` to `eval_harness.py`; Gallery v3 is for internal evaluation only. CI uses the pinned HF dataset and model revisions recorded in `hf_artifacts.json`.

## Run one hypothesis

1. Start from a clean, dedicated experiment worktree. Save the current Git commit as `start=$(git rev-parse HEAD)`. State the hypothesis and expected effect, edit the allowed files, and commit the candidate. Record its SHA as `candidate=$(git rev-parse HEAD)`.
2. Run that source revision in Colab with a new iteration work directory. For `--track detector` supply the incumbent `--embedder` ONNX. For `--track embedder` supply the incumbent `--detector` ONNX. For `--track postprocess` supply both plus the candidate `--inference-config` JSON/YAML. Use `--backend local` for a local run. The iteration script exports trained ONNX artifacts and calls `eval_harness.py --include-index-test`. Check the resulting `metrics.json` and save it and the ONNX files off the runtime. Set local `$run` to the directory containing the copied artifacts. The report's `inference_config` object contains the effective settings for reproduction.

   ```bash
   python ml/autoresearch/train_iteration.py --backend colab --track both \
     --work-dir /content/autoresearch/iter_001 \
     --benchmark-root /content/autoresearch_benchmark \
     --gallery /content/references_100_v2
   ```

3. Back in the local worktree, append the result and commit the ledger by itself. Use the returned `decision` provisionally. Keep the candidate commit only when F1 strictly improves. Ties count toward the plateau. If `decision` is `discard`, preserve the ledger commit across the reset so the next iteration counts the regression.

   ```bash
   python ml/autoresearch/loop_controller.py --benchmark-root "$benchmark" record \
     --iteration iter_001 --commit "$candidate" --metrics "$run/metrics.json" \
     --hypothesis 'Reduce synthetic edge halos to improve box recall'
   ml/.venv/bin/python ml/autoresearch/plot_progress.py
   git add ml/autoresearch/results.tsv ml/autoresearch/progress.png ml/autoresearch/README.md
   git commit -m 'chore(ml): record autoresearch iteration 001'
   ```

   For CI reproduction, name each inference config `configs/<iteration>.json`. Add a `models` object with the immutable HF model `repo_id`, full `revision` SHA, and `detector_path` / `embedder_path`. `hf_artifacts.json` pins the dataset revision and manifest digest. The gate removes this metadata before calling the evaluator. Push the candidate and ledger commits on the PR branch; the PR workflow downloads the pinned artifacts, checks their SHA-256 values, reruns the row on `val_dev`, and checks the controller decision. Treat keep/discard as verified only after this job passes. A row whose config does not pin its model revision and paths fails the gate.

   ```json
   {
     "models": {
       "repo_id": "datamonsterr/taphoa-vn-recognition-models",
       "revision": "<full HF commit SHA>",
       "detector_path": "autoresearch/<iteration>/detector.onnx",
       "embedder_path": "autoresearch/<iteration>/embedder.onnx"
     }
   }
   ```

   For `discard` only, after confirming the worktree is clean and the last commit contains only `results.tsv`:

   ```bash
   ledger=$(git rev-parse HEAD)
   git reset --hard "$start"
   git cherry-pick "$ledger"
   ```

4. Check `python ml/autoresearch/loop_controller.py --benchmark-root "$benchmark" check-stop` before another trial. Exit 0 means stop, 1 means continue, and 2 means fix the reported integrity or input error. `status` prints the best iteration and consecutive non-improvements.

Stop at **`val_end_to_end_f1 >= 0.95`** or **five consecutive non-improving iterations**. Evaluate the winning detector, embedder, and inference config once with `--unlock-test --include-index-test` and save that report outside `results.tsv`. Use exactly the winning config, or omit `--config` if that run used evaluator defaults.

```bash
python ml/autoresearch/eval_harness.py --benchmark-root "$benchmark" \
  --detector "$best_detector" --embedder "$best_embedder" \
  --gallery "$HOME/.cache/taphoa-ml/references_100_v3" --config "$best_config" \
  --unlock-test --include-index-test --output "$run/final_metrics.json"
```

## Phase 1 research order

1. Synthesis. Match countertop material and phone optics. Test alpha-edge blending and contact shadows first, then perspective warps and actual size ratios, then hard-negative clutter. Keep the cut-paste share at 85–90% and `photoreal_train` at 10–15%.
2. Detector. Slice precision, recall, and exact count by basket size. Try threshold and NMS changes, then resolution or tiling for small products, then detector architectures with class-agnostic ONNX export.
3. Embedder. Inspect look-alike confusions. Try stronger backbones, balanced sampling, metric losses, and DoRA with unchanged evaluation enrollments.
4. Post-processing. Compare crop TTA, cosine rejection, and Top-K re-ranking. Test OCR on the shortlist for near-identical Vietnamese variants after establishing an image-only baseline.

**Jev top-5 reranker.** On synthetic `val_dev`, compare the incumbent ranking with a `jev-1.14.0` Choice on each accepted detector crop. Give Jev the crop, an instruction to identify the exact product, and five SKU names shuffled with a fixed seed. Omit the original ranks and confidence scores. Keep the detector, gallery, candidate set, and rejection thresholds fixed. Report end-to-end F1, top-1 on matched boxes, and added p50 and p95 latency per scene.

The annotated-crop pilot improved top-1 from 93/134 (69.4%) to 104/134 (77.6%). The shortlist covered 117/134 (87.3%), and median Jev latency was 380 ms per crop. End-to-end F1 on detector-generated crops is pending.

## Phase 2 latency and Phase 3 Rust

Once the accuracy phase stops, freeze the winning model pair, inference config, and gallery. Profile detector and five-crop embedder latency with CPU ONNX Runtime and the target hardware. Use `val_dev` for latency/accuracy trade-offs and preserve the sealed test record.

Hand off the selected ONNX detector and embedder, input normalization and letterboxing, gallery embeddings, conf/NMS and cosine thresholds, and parity fixtures to native Rust `taphoa-infer`. Compare box coordinates, ranked SKUs, and output parity against ONNX Runtime before changing production inference.

## Real-photo mode (ADR 0013)

When `ml/autoresearch/real_manifest.json` lands, the loop switches to training on synthetic data and evaluating on real phone photos. The rules are in [ADR 0013](../../docs/adr/0013-synthetic-train-real-photo-eval.md), and the capture format is in [CAPTURE_PROTOCOL.md](CAPTURE_PROTOCOL.md). Treat `real_eval.py`, `real_manifest.json`, `real_manifest.sha256`, `real_test_unlocks.jsonl`, and the real-photo split files as immutable, alongside `eval_harness.py`. Gemini-era scores in `results.tsv` and `archive/results_gemini_benchmark_era.tsv` are not comparable to `results_real.tsv`.

```bash
real="$HOME/.cache/taphoa-ml/real_benchmark"
python ml/autoresearch/real_eval.py --real-root "$real" \
  --detector "$run/detector.onnx" --embedder "$run/embedder.onnx" --config "$config" \
  --hide-unseen --compare-to "$best_run/metrics.json" --output "$run/metrics.json"
python ml/autoresearch/loop_controller.py --mode real --benchmark-root "$real" record \
  --iteration real_001 --commit "$candidate" --metrics "$run/metrics.json" --hypothesis '...'
python ml/autoresearch/loop_controller.py --mode real --benchmark-root "$real" check-stop
```

The controller keeps a candidate only when the paired per-scene bootstrap ΔF1 95% CI lower bound on `real_dev_seen_f1` is above 0. Otherwise it records `tie` or `discard`, and both count toward the five-trial plateau. Always pass `--hide-unseen` while tuning. Unseen-SKU metrics go to `metrics.unseen.json` for reporting only. Score `real_test` once, after the stopping rule fires: add `--unlock-test --unlock-reason 'final: <iteration>'`, then commit the appended `real_test_unlocks.jsonl` line.

Before the photos arrive, `python ml/autoresearch/make_placeholder_real.py` builds a tiny PLACEHOLDER set in `~/.cache/taphoa-ml/real_placeholder` from Gemini-era scenes. Run it after any change to `real_eval.py`, because the manifest locks the harness SHA. Use it only to exercise the code. Its manifest is marked `placeholder: true`, and the controller refuses it unless you pass `--allow-placeholder`.
