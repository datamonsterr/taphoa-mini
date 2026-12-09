# Plan: snap checkout (photo → full cart → payment)

Status: in progress · Date: 2026-12-10 · Builds on: [cv-edge-recognition](cv-edge-recognition.md),
ADR 0013/0014/0015, `ml/autoresearch/STATE.md`

## Problem

A tạp hóa seller should point the phone at the counter, take one photo (or a short sweep), and
get the full cart with prices and a VietQR total. This replaces the POS machine. Three rules:

1. Input is as easy as possible: one capture, no typing.
2. Mistakes are easy to spot: each detected item is outlined with a colored segment and labeled
   with name and price; uncertain items look different from confident ones.
3. Mistakes are cheap to fix: one tap on a segment opens Top-5 chips; one tap fixes it.

Today SKU data comes only from what the seller enrolls. A global product database, filled by a
weekly crawler, prefills name, image and a predicted price, so enrollment becomes a confirmation.

## Success metrics (definition of done)

| ID  | Metric                                                                                                                 | Target                     |
| --- | ---------------------------------------------------------------------------------------------------------------------- | -------------------------- |
| M1  | Item-level end-to-end F1 (detect + identify) of the production pipeline (vision + gated System-1) on R1 `val_dev`      | **>= 95%**                 |
| M2  | Same metric on `real_dev` real phone photos (ADR 0013), reported next to M1                                            | >= 90%, reported per round |
| M3  | Interactions per basket from open checkout to payment confirmed, by the replay simulator (S5.1) over `val_dev` baskets | median <= 3, p90 <= 4      |
| M4  | Crawler: weekly scheduled run completes, adds new products, and is idempotent on rerun                                 | green 2 consecutive runs   |
| M5  | Price prefill: median absolute percentage error of the predicted shelf price on held-out seller prices                 | <= 10%                     |

Locked benchmarks stay locked: `eval_harness.py` is byte-identical, `real_test` is unlocked once.

## Epics

### E1 Recognition to 95% (ML, `ml/autoresearch`)

Compute: local GTX 1060 6 GB, Kaggle (`KAGGLE_API_TOKEN`), Colab (`train_iteration.py --backend
colab`). LLM/VLM: Gemini (`GEMINI_API_KEY`), Jev via OpenRouter (`OPENROUTER_API_KEY`), z.ai GLM
vision (`ZAI_API_KEY`), Meta PE-Core / Llama vision via HF or OpenRouter, Cloudflare Workers AI.

Ideas to test, each as one autoresearch iteration with a `results.tsv` row:

- **Closed-set per store.** A store has 200-2000 SKUs; restrict and re-weight the gallery to the
  store's catalog plus its co-purchase prior.
- **Multi-frame voting.** The video sweep gives several views per item; track boxes across frames
  and vote embeddings (S1.2).
- **Text cues.** OCR on each crop (brand, flavor, size) fused with the embedding score; most
  confusions are same-brand variants.
- **Crawled references.** Product images from E2 enlarge the gallery and the KD set.
- **VLM verifier.** Gemini / GLM / Jev verify only low-margin crops with the Top-5 as options.
- **Detector recall.** Detector misses cost two taps; tune for recall, let the matcher reject.

- **S1.1** As a seller, I want the recognized cart to be right, so I rarely fix anything.
  - AC1: M1 >= 95% with a committed config, ONNX/HF pinned revision and `results.tsv` row.
  - AC2: M2 reported for every kept iteration; no `real_test` unlock before the final check.
  - AC3: CPU tier stays inside ADR 0015 gates, or the GPU/VLM tier is gated and its cost per
    basket is reported.
- **S1.2** As a seller sweeping a video, I want each item counted once across frames.
  - AC1: track-and-vote module with unit tests on synthetic tracks; duplicate-count rate reported.
- **S1.3** As a seller, I want uncertain items marked, so I check only those.
  - AC1: calibrated confidence per item; at the chosen threshold, >= 98% of unmarked items are
    correct on `val_dev`.

### E2 Product database and weekly crawler (backend + infra)

- **S2.1** As the system, I want a global product table (barcode, name, brand, size, category,
  images, source URLs) separate from each store's catalog.
  - AC1: SQLx migration, repository with integration tests, dedupe by barcode then normalized
    name + size.
- **S2.2** As the system, I want a crawler that pulls public product listings and prices from
  Vietnamese online grocery sites weekly.
  - AC1: one adapter per source behind a trait, fixture-based tests (saved HTML/JSON), robots.txt
    respected, rate-limited, user agent without personal data.
  - AC2: scheduled weekly (cron) on existing infra; a run stores `crawl_runs` stats; rerun is
    idempotent; price observations are append-only with timestamp and source.
  - AC3: new products are crawled first, then linked to store-imported products (S2.3).
- **S2.3** As a seller enrolling a product, I want it linked to the global product so name and
  image come prefilled.
  - AC1: barcode match, else embedding + name similarity candidates; link stored with score.
  - AC2: crawled images become recognition reference candidates (license flag respected).

### E3 Price prediction

- **S3.1** As a seller adding a product, I want a suggested price, so I just confirm.
  - AC1: predictor uses online price observations plus this store's markup over online prices on
    its other products (by category/brand), with a fallback chain and confidence.
  - AC2: M5 met on a held-out evaluation set; unit tests for each fallback.
  - AC3: API returns `{suggested_price, confidence, basis}`; the seller's own price always wins.

### E4 Snap checkout UX (mobile + API)

Status: S4.1–S4.4 implemented in the app with Jest coverage ([spec](../specs/snap-checkout-ux.md)).
Scripted Jest flows give 2 (happy), 3 (uncertain chip fix, false positive, quantity, method
change) and 4 (confident-wrong fix, missed item, remove + undo) interactions. Maestro flows
`snap-checkout.yaml` and `snap-checkout-fix.yaml` pass syntax checks; device runs are pending.
M3 over `val_dev` waits on the S5.1 simulator. Enrollment prefill runs against a typed test
double until `GET /v1/products/prefill` ships.

- **S4.1** As a seller, I want one capture to produce the cart with colored, labeled segments.
  - AC1: each segment has a distinct color shared with its cart row; tap segment ↔ row highlight.
  - AC2: uncertain items get a dashed outline and float to the top of the list.
- **S4.2** As a seller, I want to fix a wrong item with one tap.
  - AC1: tap segment → Top-5 chips with name, price, thumbnail; tap chip replaces; undo available.
  - AC2: tap empty area → "add missed item" using the point-prompt segment.
- **S4.3** As a seller, I want to go from cart to VietQR in one tap.
  - AC1: total visible on the camera result; "Thanh toán" opens the QR with the exact amount.
- **S4.4** As the owner, I want interactions counted.
  - AC1: `checkout.interactions` PostHog event per basket; Jest + Maestro flow tests.

### E5 Measurement

- **S5.1** As the team, I want an interaction simulator that replays eval outputs through the UX
  rules (correct = 0 taps, Top-5 fix = 1, miss = 2, false positive = 1, capture + pay = 2).
  - AC1: script in `ml/autoresearch`, unit-tested, reports M3 next to F1 in each `results.tsv` row.

## Order and ownership

E5 first (small, gives M3). E1 runs continuously. E2 → S2.3 and E3 depend on the S2.1 schema.
E4 depends on existing recognition API and S3.1 response shape. Each epic is one Orca worker that
delegates implementation through SO, writes failing tests first, and lands one draft PR to `main`.
