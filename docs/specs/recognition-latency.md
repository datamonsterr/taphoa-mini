# Recognition latency

Status: Accepted. This spec covers checkout recognition, point segmentation, receipt OCR,
and model lifecycle. See [edge model selection](edge-models.md),
[recognition test levels](recognition-test-pyramid.md), and [ADR 0015](../adr/0015-cv-on-cloudflare-containers.md).

## Service levels

| Path                                                        | Fixture and budget                                                                                                                   |
| ----------------------------------------------------------- | ------------------------------------------------------------------------------------------------------------------------------------ |
| `POST /v1/recognition/scans` (multi) and `POST /v1/segment` | 1600 px photo, each under 3 s client p90 over 12 successful samples.                                                                 |
| `POST /v1/segment/points`                                   | 1024 px photo, upload plus first point segment under 3 s client p90 over 12 samples. Measure the cached correction separately.       |
| `POST /v1/receipts`                                         | Real receipt photo, warm draft under 6 s client p95 over five samples. Take one untimed cold draft first.                            |
| Hot read/write endpoints                                    | Under 200 ms client p95. Report server timing or a health RTT baseline separately when diagnosing network latency.                   |
| Edge model pair                                             | ADR CPU target of basket p95 ≤ 1.6 s with four threads, and model artifacts ≤ 600 MB total. Measure container cold start separately. |

Run samples sequentially. The recognition latency suite times successful attempts and retries
busy 503s separately. Record client wall time, server stages, inference location, CPU allocation,
and host load. Compare warm variants on the same fixtures and cores, with at least 20 samples
per endpoint. The lifecycle regression limit is 5% in warm median latency.

## Compute and concurrency

- Budget at least four vCPUs for local MobileSAM CPU fallback. Its coarse prompt pass skips
  already-covered fine points. Decode 256 px masks with single-threaded sessions. Set
  `SAM_THREADS=4`, `SAM_DECODERS=4`, and `OCR_THREADS=4` for a four-core reference run.
- Leave `ORT_SPINNING` off to avoid burning CPU quota between tasks. The legacy DINOv2
  latency configuration uses `EMBED_SIDE=112`. Edge models use the dimensions in their card.
- The legacy worker budget is one inference in flight with two queued requests. The shared
  remote connect timeout is 500 ms, and the cap per RPC is 10 s, including the queue.
  Keep crop batches within 64 crops and 4 MiB.
- Recognition POSTs share an 18 s request deadline covering upload, remote attempts, local
  fallback, and storage. The mobile scan timeout is 20 s. Busy or unavailable model paths
  use a retryable 503 with `Retry-After: 1`.
- The standalone worker reference limits are `CPUQuota=200%`, `MemoryHigh=infinity`,
  `MemoryMax=2G`, and `MemorySwapMax=0`. The Cloudflare tier uses `standard-4` (4 vCPU,
  12 GiB). Track worker cgroup memory and API process RSS separately.

## Model lifecycle

- The API serves health/readiness before local model sessions load. First callers share one
  load per model family. Authenticated warm-up prepares sessions and is idempotent. The
  first real local inference pays arena allocation and checks the actual output.
- Local sessions unload once idle and lease-free. `MODEL_IDLE_UNLOAD_SECS` defaults to 900.
  New acquisitions wait for unload before starting a shared reload. The local lifecycle
  target is under 200 MB API RSS 30 s after the last unload, measured with point caches empty.
- A slow or unavailable remote worker opens a 30 s circuit and uses the local fallback within
  the remaining deadline. One half-open probe checks recovery. Optional scan document
  detection overlaps the required stages, with at most 50 ms of extra inference wait.
- Receipt OCR runs outside the database transaction. The handler checks the request hash and
  idempotency again inside the write transaction. A temporary recognition outage requeues
  index jobs without consuming their real-failure allowance.

## Cost per scan

The 2026-10-28 Railway test measured about 6.2 vCPU-seconds per scan, or
$0.05 per 1,000 scans at the then-current compute rate. Measure storage and
idle memory separately. See the [serverless cost spec](serverless-cost.md).

## Reproduce

Run the API against an isolated local stack with real models, or point the tests at an
authorized Railway `test` deployment. The [edge model spec](edge-models.md) covers edge
artifacts. For local MobileSAM, fetch the runtime and models, export the printed
`ORT_DYLIB_PATH`, and set service URLs using the backend environment template.

```sh
apps/backend/scripts/fetch-onnxruntime.sh
apps/backend/scripts/fetch-models.sh
docker compose up -d postgres redis storage
(cd apps/backend && SAM_THREADS=4 SAM_DECODERS=4 OCR_THREADS=4 \
  SAM_ENCODER_PATH=models/mobile_sam_image_encoder.onnx \
  SAM_DECODER_PATH=models/sam_mask_decoder_multi.onnx \
  DINO_MODEL_PATH=models/dinov2_small.onnx \
  cargo run --release -p taphoa-api --bin taphoa-api)
```

After `/readyz` returns 200, use the matching API URL and disposable test data.

```sh
export BACKEND_URL=http://localhost:8080
pnpm --filter @taphoa/e2e exec vitest run --config vitest.e2e.config.ts \
  tests/recognition-latency.test.ts tests/segment-points.test.ts tests/receipts.test.ts
```

Use the [lifecycle harness](../../apps/backend/scripts/model-lifecycle.py) with a release
binary, a disposable migrated database, pinned weights, and Python `cryptography`.
Set `DATABASE_URL`, `MODEL_DIR`, and `ORT_DYLIB_PATH` before running it.

```sh
python3 apps/backend/scripts/model-lifecycle.py /path/to/taphoa-api \
  --idle 15 --output /tmp/recognition-memory.json
python3 apps/backend/scripts/model-lifecycle.py /path/to/taphoa-api \
  --compare /path/to/baseline-api --latency 20 --idle 15 \
  --output /tmp/recognition-comparison.json
```

For remote parity, use the API crate's `inference_worker_parity` example with
`INFERENCE_URL` and its secret `INFERENCE_TOKEN`. Use `--inference-pid` in the lifecycle
harness to collect worker resources. Keep raw samples and JSONL outside the repo.
