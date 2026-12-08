# Edge recognition test pyramid

Run commands from the repository root. The [model card](edge-models.md) and the
[recognition plan](../plans/cv-edge-recognition.md#quality-and-speed-gates-definition-of-done)
define the serving contract and promotion gates.

| Layer            | Owner and coverage                                                                                                                                                                       | Command                                                                                                                                                                                                                                                             | CI job                                                                            |
| ---------------- | ---------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------- | ------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------- | --------------------------------------------------------------------------------- |
| Unit             | Backend owns RGB letterboxing, normalization, detector decoding and class-agnostic NMS. API owns the checkout match gate and score/margin boundaries.                                    | `cargo nextest run --manifest-path apps/backend/Cargo.toml -p taphoa-recognition --lib` and `cargo nextest run --manifest-path apps/backend/Cargo.toml -p taphoa-api --lib -E 'test(recognition::classify)'`                                                        | `ci.yml / rust-test`                                                              |
| Unit             | ML owns the Python evaluation harness, including one-to-one matching, accuracy counts, digest verification and gate decisions on tiny fixtures.                                          | `python -m pytest ml/gate/tests`                                                                                                                                                                                                                                    | `ml-accuracy-gate.yml / contract-and-unit-tests`                                  |
| Contract         | Backend owns bincode request/response bounds and ordering. Backend and ML share the fixture card and check parser rules and the JSON Schema.                                             | `cargo nextest run --manifest-path apps/backend/Cargo.toml -p taphoa-recognition -E 'test(wire::) or binary(edge_models)'` and `python -m pytest ml/gate/tests/test_edge_gate.py`                                                                                   | `ci.yml / rust-test` and `ml-accuracy-gate.yml / contract-and-unit-tests`         |
| Contract         | Edge Infra owns the Worker proxy routes, auth, and forwarding behavior in Vitest.                                                                                                        | `pnpm --filter @taphoa/edge-infer test`                                                                                                                                                                                                                             | `edge-infer.yml / check`                                                          |
| Integration      | Backend owns API scans through the edge card and tiny ONNX models. Real pgvector verifies enrollment, re-indexing and model-ID isolation with Postgres, Redis and S3-compatible storage. | `cargo nextest run --manifest-path apps/backend/Cargo.toml -p taphoa-api --test recognition --run-ignored only -E 'test(edge_scan_reindexes_references_and_excludes_same_dim_legacy_vectors)'` with the `rust-integration` service environment and `ORT_DYLIB_PATH` | `ci.yml / rust-integration`                                                       |
| Model parity     | ML supplies Python ONNX Runtime references. Backend runs Rust with the same card and crops and requires cosine ≥ 0.999 for every embedding and a complete box match at IoU ≥ 0.99.       | `cargo nextest run --manifest-path apps/backend/Cargo.toml -p taphoa-recognition --test edge_parity --run-ignored only` with `EDGE_MODELS_CARD` and `ORT_DYLIB_PATH`                                                                                                | `ml-accuracy-gate.yml / edge`                                                     |
| Accuracy         | ML owns Gallery v2 CI and Gallery v3 internal F1, Top-1 and Top-5.                                                                                                                       | `python -m ml.gate.edge_gate --model-dir /tmp/edge-models --output-json /tmp/edge-result.json`                                                                                                                                                                      | `ml-accuracy-gate.yml / edge` for CI. ML runs the internal profile for promotion. |
| Latency and size | ML owns the warm four-thread ORT CPU basket benchmark and both ONNX file sizes.                                                                                                          | Same `edge_gate` command and JSON report                                                                                                                                                                                                                            | `ml-accuracy-gate.yml / edge`                                                     |
| E2E              | Mobile owns checkout-fix enroll, scan and correction in Maestro.                                                                                                                         | `apps/mobile/scripts/e2e-android.sh /path/to/app-release.apk .maestro/checkout-fix.yaml` against the emulator and test backend                                                                                                                                      | `android-e2e.yml / maestro (b)`                                                   |
| E2E              | Edge Infra and Backend own the Worker smoke and warm API scan after edge deployment.                                                                                                     | Run the [post-deploy checks](#post-deploy-checks).                                                                                                                                                                                                                  | After `edge-infer.yml / deploy`. The smoke is manual.                             |

## Gate inputs and thresholds

Install Python dependencies using `python -m pip install -r ml/gate/requirements-ci.txt`.
The `edge` preset is available on PRs touching the gate, edge models, recognition or infer,
and through manual dispatch with mode `edge`. Fixture parity runs without credentials.
With `ml/edge/models.json` and `HF_TOKEN`, the job downloads both ONNX files from the
card's full Hugging Face commit SHA, verifies both SHA-256 digests even on cache hits, and
runs the real-model gates. The PR cache key includes the SHA-256 of the card. A manual
edge dispatch requires both the card and token.

The CI accuracy profile enrolls the Gallery v2 seen references and uses the same seed (42),
48-scene cap and multiclass checkout validation data as the existing smoke evaluator. Accuracy
uses one-to-one box matching at IoU ≥ 0.50 and requires a correct SKU for an F1 true positive.
Top-1 and Top-5 are measured on localized items. The internal profile uses Gallery v3 and the
locked R1 `val_dev` split through the benchmark manifest. Run it with
`--profile internal --benchmark-dir /path/to/r1 --gallery-dir /path/to/gallery-v3`.

| Metric              | Gallery v2 CI subset         | R1 internal `val_dev`        |
| ------------------- | ---------------------------- | ---------------------------- |
| End-to-end F1       | ≥ 0.65                       | ≥ 0.80                       |
| Top-1 / Top-5       | ≥ 0.80 / ≥ 0.90              | ≥ 0.91 / ≥ 0.97              |
| Warm CPU basket p95 | ≤ 1200 ms                    | ≤ 1200 ms                    |
| Combined model size | ≤ 600 MB (600,000,000 bytes) | ≤ 600 MB (600,000,000 bytes) |

The CI accuracy thresholds in [thresholds.yaml](../../ml/edge/thresholds.yaml) are provisional
lower bounds until the first published pair is evaluated. The benchmark times one detector pass
and one five-crop embedding batch on each sample, including preprocessing and box decoding.
It cycles through up to 20 labeled images, repeats annotated crops as needed for a fixed workload,
and reports nearest-rank p95 over 20 samples after three warmups. Image I/O, gallery search,
transport, and startup are outside the timed interval.

## Parity fixtures

Regenerate the ONNX fixtures, then regenerate [parity.json](../../ml/edge/fixtures/parity.json)
with Python and run the Rust parity test.

```sh
python apps/backend/crates/recognition/tests/fixtures/generate_edge.py
python -m ml.edge.fixtures.generate_parity
pnpm exec prettier --write ml/edge/fixtures/parity.json
export EDGE_MODELS_CARD="$PWD/apps/backend/crates/recognition/tests/fixtures/edge-models.json"
export ORT_DYLIB_PATH=/path/to/libonnxruntime.so.1.23.2
cargo nextest run --locked --manifest-path apps/backend/Cargo.toml -p taphoa-recognition \
  --test edge_parity --run-ignored only
```

The parity JSON binds the exact card digest to relative PNG paths, normalized Python embeddings
and detector boxes in photo-pixel `[x, y, width, height]` order. The edge job also asks
`edge_gate` for a temporary `--parity-output` from the evaluated V2 photos. It passes that
file as `EDGE_PARITY_FIXTURE` and the downloaded model directory as `MODEL_DIR` to nextest.

## Post-deploy checks

Use a test store, an authenticated API session and an API instance configured to route edge
inference to the deployed Worker. Check Worker health, then fetch the authenticated bincode
capabilities and confirm both model IDs from the deployed card.

```sh
curl --fail --silent --show-error "$EDGE_URL/healthz"
printf 'Authorization: Bearer %s\n' "$EDGE_INFER_TOKEN" |
  curl --fail --silent --show-error --header @- "$EDGE_URL/v2/capabilities" --output /tmp/edge-capabilities.bin
grep -aFq -- "${EDGE_DETECTOR_ID:?}" /tmp/edge-capabilities.bin
grep -aFq -- "${EDGE_EMBEDDER_ID:?}" /tmp/edge-capabilities.bin
```

Submit a basket photo via `POST /v1/recognition/scans` and verify HTTP 201, detections and the
edge model IDs in `pipeline`. After a warmup request, record 20 successful requests with
`curl --write-out '%{time_total}\n'` and check that the nearest-rank p95 stays at or below 2.1 s.

```sh
printf 'Authorization: Bearer %s\n' "$API_SESSION_TOKEN" |
  curl --fail --silent --show-error --header @- \
    --form "image=@${BASKET_PHOTO:?}" --form mode=multi \
    --output /tmp/edge-scan.json --write-out '%{http_code} %{time_total}\n' \
    "$API_URL/v1/recognition/scans"
```
