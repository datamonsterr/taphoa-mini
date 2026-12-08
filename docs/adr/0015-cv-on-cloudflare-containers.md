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
4. Gates in CI: accuracy (Val F1 >= 80%, Top-5 >= 97%), CPU latency (4 threads, basket p95 <= 1.2 s),
   Rust/Python parity (cosine >= 0.999), size (<= 600 MB total).

## Consequences

- Hosting stays scale-to-zero; the first scan after sleep pays a container cold start plus model load.
- About 1.4 pp F1 is traded for speed against the SO400M champion; GPU tiers remain possible when
  Workers AI opens custom models.
- Requires Workers Paid ($5/month) for Containers.
