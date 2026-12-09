# ADR 0015: Recognition runs a distilled model in a Cloudflare Container

Status: Accepted · Date: 2026-12-08 · Plan: `docs/plans/cv-edge-recognition.md` · Issue #502

## Context

The autoresearch champions (SO400M-384, 1.1-1.7 GB embedders; 800 px fused detectors) need a GPU to
answer a basket in about 2 s. Cloudflare offers no public GPU hosting for custom models: Workers AI
bring-your-own-model is design-partner only, and Containers are CPU only (largest default 4 vCPU,
12 GiB). Dynamic INT8 on a ViT-B embedder cost 19 pp Top-1 in November, so quantization alone does
not close the gap.

## Decision

1. `taphoa-infer` runs in a Cloudflare Container (`standard-4`) behind a Worker that checks the
   bearer token and lets the container sleep when idle. The API keeps calling it through
   `INFERENCE_URL` with the existing bincode wire format and keeps its local fallback.
2. Production serves a distilled student: a ViT-B-class embedder at 224 px (768-D) taught by
   SO400M-384, and a small single-stage class-agnostic detector at 640 px. Champions stay the
   teachers and the offline reference.
3. Embeddings are stored with the embedder model id; switching models re-indexes store references
   in the background, and search only compares vectors of the active model.
4. Gates in CI: accuracy (Val F1 >= 80%, Top-5 >= 97%), CPU latency (4 threads, basket p95 <= 1.6 s),
   Rust/Python parity (cosine >= 0.999), size (<= 600 MB total).

## Consequences

- Hosting stays scale-to-zero; the first scan after sleep pays a container cold start plus model load.
- About 1.4 pp F1 is traded for speed against the SO400M champion; GPU tiers remain possible when
  Workers AI opens custom models.
- Requires Workers Paid ($5/month) for Containers.

## Outcome (2026-12-09)

The owner accepted edge-v1 (YOLO11s-640 + KD student B/16 @192, 768-D, 391 MB) below the original
accuracy targets. On R1 `val_dev` (Gallery v3):

| Mode                                         | Val F1 |  Top-1 |  Top-5 |
| -------------------------------------------- | -----: | -----: | -----: |
| Vision only (offline or API fallback)        | 76.63% | 89.19% | 98.20% |
| Hybrid, gated System-1 (`system1_high` 0.60) | 81.06% | 92.17% |      - |

- The hybrid passes the plan gate (F1 >= 80%) but misses issue #502 acceptance 3 (>= 83% F1,
  > = 94% Top-1). Vision only misses F1 >= 80% by 3.4 pp and Top-1 >= 91% by 1.8 pp.
- The gate escalates 59% of baskets and cuts System-1 calls on clean baskets by 64% (target >= 50%).
- Reasons for accepting: larger detectors, 256 px embedders and extra KD fine-tunes each moved F1 by
  < 0.5 pp inside the CPU budget (`ml/edge/RESULTS.md`), and 98.2% Top-5 makes most misses a
  one-tap fix in checkout.
- CI accuracy gates track the edge-v1 baseline, not the 80% target. Closing the gap needs a GPU tier.
