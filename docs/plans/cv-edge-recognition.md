# Plan: best CV recognition on Cloudflare (issue #502)

Status: accepted below target (see ADR 0015 Outcome) · Date: 2026-12-08 · ADR: `docs/adr/0015-cv-on-cloudflare-containers.md`

## Findings (investigation, 2026-12-08)

- Cloudflare has no public GPU hosting for custom models. Workers AI bring-your-own-model (Cog
  containers) is design-partner only. Workers AI has no CLIP/SigLIP model; its only image embedder
  is `@cf/google/embeddinggemma-2` (768-D, general purpose, not tuned to our SKUs).
- Cloudflare Containers are CPU only: largest default instance `standard-4` = 4 vCPU, 12 GiB,
  20 GB disk; cold start 1-3 s plus model load; scale to zero via `sleepAfter`/inactivity timeout;
  requires Workers Paid.
- Champions do not fit 4 vCPU at <= 2.1 s: SO400M-384 is about 0.4 B params at 576 tokens per crop
  (hundreds of GFLOPs per crop); det_2way (YOLO11m + D-FINE at 800 px) is about 200 GFLOPs.
- Dynamic INT8 on SigLIP2-B/16 cost 19 pp Top-1 (`apps/backend/eval/results/2026-11-02-*`), so
  quantization alone is not the answer.
- Backend already calls a remote worker (`taphoa-infer`) over bincode HTTP (`RemoteModels`), with
  local lazy fallback. Its remote embedder is hardcoded to 384-D DINOv2; pgvector columns exist only
  for 384 and 768.

## Decision

Serve an **edge tier** from `taphoa-infer` in a Cloudflare Container (`standard-4`), fronted by a
Worker that checks the bearer token and wakes the container. Champion SO400M-384 stays the
**teacher**; production runs a **distilled student**:

- Embedder: ViT-B/16 (or smaller) student, 224 px, letterbox, mean = std = 0.5, output 768-D
  L2-normalized, distilled from SO400M-384 (cosine + relational KD on gallery and synthetic crops),
  FP32 or FP16-stored weights; INT8 only if parity holds (see gates).
- Detector: one single-stage class-agnostic detector (YOLO11s or YOLO11n, 640 px, xyxy + score,
  NMS IoU 0.30, conf 0.50), fine-tuned/distilled from det_2way pseudo-labels on synthetic scenes.
- Optional Tier 0 bonus: Workers AI `embeddinggemma-2` is evaluated as a baseline only.

## Quality and speed gates (definition of done)

Measured on the locked R1 `val_dev` split (Gallery v3, internal) and mirrored on Gallery v2 in CI:

| Gate                                                                   | Target                     |
| ---------------------------------------------------------------------- | -------------------------- |
| Val F1 (R1 val_dev)                                                    | >= 80.0% (champion 81.40%) |
| Top-1 / Top-5                                                          | >= 91% / >= 97%            |
| Basket compute, 1 detector pass + 5 crops, ONNX Runtime CPU, 4 threads | p95 <= 1.6 s               |
| Edge end-to-end `POST /v1/recognition/scans` warm                      | p95 <= 2.1 s               |
| Model files total                                                      | <= 600 MB                  |
| Rust vs Python embedding parity                                        | min cosine >= 0.999        |

If the student misses F1 by < 1 pp, try 256 px or a ViT-B teacher-ensemble before relaxing.

## Workstreams

| ID            | Scope                                                                                                                                                                                                                                                                                       | Depends               |
| ------------- | ------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------- | --------------------- |
| W1 ML         | Benchmark candidates on CPU (4 threads), distill student embedder + small detector, export ONNX, parity, publish to HF pinned revision with SHA-256, write results file                                                                                                                     | -                     |
| W2 Backend    | Generic model specs: xyxy detector `Segmenter`, configurable embedder (side, dim, norm, letterbox) in `recognition` + `taphoa-infer` registry with checksum verification at load; `RemoteModels` not hardcoded to 384/dinov2; pgvector versioned embeddings (model id) + re-index on switch | -                     |
| W3 Edge infra | Cloudflare Container + Worker for `taphoa-infer` (CPU Dockerfile, `wrangler.jsonc`, token check, sleep after idle), deploy workflow, docs                                                                                                                                                   | W2 wire stays bincode |
| W4 Tests/CI   | Test pyramid + gates: unit, contract, integration, model parity, accuracy gate (`ml-accuracy-gate.yml` new preset), CPU latency gate                                                                                                                                                        | W1 models, W2         |
| W5 Mobile UX  | 1-tap Top-5 chips, box <-> row highlight, dismiss + undo, tap-to-add missed item, feedback events; Jest + Maestro                                                                                                                                                                           | -                     |
| W6 Escalation | Confidence-gated System-1 (one batched call per uncertain basket), provider abstraction, timeout/offline fallback, PostHog `scan.*` fields                                                                                                                                                  | W2                    |

All work lands on branch `datamonsterr/implement-best-cv-recognition-version-in-product`, one PR
to `main`. TDD: each workstream writes failing tests first.
