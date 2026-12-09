---
name: taphoa-cv-edge-ml
description: Evaluate, validate, and package taphoa-mini edge ONNX recognition models with reproducible accuracy, latency, and Rust/Python parity checks.
---

# CV edge models

## Data and decisions

- Use [autoresearch program](../../../ml/autoresearch/program.md) and [ADR 0013](../../../docs/adr/0013-synthetic-train-real-photo-eval.md). Fit detector and embedder weights only on synthetic data from the 85 seen SKUs. Keep the 15 unseen SKUs out of synthesis, training, and tuning. Enroll them only for evaluation from independent references.
- Split real checkout photos by capture session. Keep/discard using `real_dev_seen_f1` on the ~30% dev sessions. Hide unseen scores during tuning. Keep a candidate only if the lower bound of the paired per-scene bootstrap 95% CI for ΔF1 exceeds zero. Unlock sealed `real_test` for the final score with a recorded reason. Use an independent `ref_session` for four reference angles per SKU.
- For the generated benchmark, explicitly pass `--gallery "$HOME/.cache/taphoa-ml/references_100_v3"` for internal Gallery v3 evaluation. See [ADR 0014](../../../docs/adr/0014-reference-gallery-v3.md). Record provenance, use exact-pack verified sources, derive generated views only from verified real images, and exclude benchmark images. Keep retailer references internal and archive publication pending licensing review.
- Compare scores within the same gallery and benchmark. CI uses pinned Gallery v2 artifacts. Generated benchmark and placeholder results exercise the pipeline. Real-photo promotion evidence comes from real sessions.

## Card and gates

- [`ml/edge/models.json`](../../../ml/edge/models.json) pins the full Hugging Face revision, model IDs, paths relative to `MODEL_DIR`, and both ONNX SHA-256 hashes. Keep preprocessing, tensor shapes/layout, embedding dimensions, and thresholds paired with the artifacts. Verify hashes before building. Keep weights outside Git.
- [ADR 0015](../../../docs/adr/0015-cv-on-cloudflare-containers.md) specifies the 4-thread CPU tier, basket p95 ≤ 1.6 s, total size ≤ 600 MB and cosine parity ≥ 0.999. Read its accepted edge-v1 outcome and use the workflow's current baseline gates for CI.
- The zero-PyTorch ONNX gate validates tensor contracts, outputs, accuracy, latency, size, and baseline regressions. Use `smoke` during iteration and `full` before promotion. [The CI workflow](../../../.github/workflows/ml-accuracy-gate.yml) also runs the card-specific `ml.gate.edge_gate`. A credential-free fixture run covers wiring; private artifact proof needs authorized `HF_TOKEN` access.

```sh
python -m pip install -r ml/gate/requirements-ci.txt
python ml/gate/evaluate_gate.py \
  --detector "$MODEL_DIR/yolo11s-640-w2a.onnx" --detector-preset onnx-nms-640 \
  --embedder "$MODEL_DIR/siglip2-b16-192-kd-so400m.onnx" --embedder-preset siglip2-b16-224 \
  --contract-override-json "$(jq -c .extra.ci_gate_override ml/edge/models.json)" \
  --dataset v2 --tier smoke --output-json /tmp/taphoa-edge-gate.json
```

For [Rust/Python parity](../../../apps/backend/crates/recognition/tests/edge_parity.rs), set
`ORT_DYLIB_PATH` to the pinned runtime and supply the absolute model-card, model directory,
and Python fixture paths. Follow the CI fixture generation for the tested revision.

```sh
cd apps/backend
EDGE_MODELS_CARD=/path/to/models.json MODEL_DIR=/path/to/models \
  EDGE_PARITY_FIXTURE=/path/to/parity.json \
  cargo nextest run --locked -p taphoa-recognition --test edge_parity --run-ignored only
```

Verify the parity test used the requested artifacts and ran without skips. Model rollouts re-index product references by active embedder ID. Follow the [deployment skill](../taphoa-deploy-ops/SKILL.md) for Worker-first rollout and local fallback.
