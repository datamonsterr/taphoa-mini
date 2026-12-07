# Real-photo capture protocol

This protocol produces the evaluation set for [ADR 0013](../../docs/adr/0013-synthetic-train-real-photo-eval.md).
`real_eval.py` reads the layout and manifest described below. Nothing captured here is
used for training.

## 1. Reference session (`ref_session`)

- Capture all 100 SKUs (85 seen + 15 unseen), **4 photos each**: `front`, `back`,
  `angle45` (rotated about 45°), and `tilted` (lying down or leaning).
- Use a plain matte background (white or light grey card) and diffuse light, with one
  product per photo filling roughly 50–80% of the frame.
- Shoot on a **separate day** from every checkout session. Do not reuse products that have
  been opened or damaged in a way that would also appear in scenes.
- Any phone works; record its model in the manifest. Optionally add a tight `bbox` per
  photo; without it the whole image is embedded.

## 2. Empty backgrounds

- Take about **50 photos with no products**: counters, trays, baskets, cash drawer, and
  clutter (receipts, phones, keys, plastic bags).
- Spread them across the checkout sessions and phones. They become zero-item scenes, so
  false detections count against precision.

## 3. Checkout scenes

- Take about **200 scenes** with **1–6 products** each, spread across basket sizes.
- Spread scenes across **at least 4–6 sessions**. A session is one day plus one setup. Use
  **≥2 phones**, including a low-end Android, and record the phone for every photo.
- Vary lighting (daylight, fluorescent, warm LED, mixed or dim) and record it per scene.
- Include realistic clutter, occlusion, products touching, and products held in a hand.
- **Group look-alikes** in the same basket (for example Coca-Cola variants, Hảo Hảo
  flavours, or UHT milk boxes; see `lookalike_group` in `ml/data/catalog_100_vn_skus.json`).
- Put at least one of the 15 **unseen SKUs** in about **25% of scenes**.
- Shoot handheld from the cashier's viewpoint. Do not stage a product to look like its
  catalog photo.

## 4. Labelling

- Label in **CVAT or Label Studio** with axis-aligned boxes in pixel `[x1, y1, x2, y2]`
  coordinates on the original image, plus `sku_id` from the catalog.
- Label every product that is at least ~50% visible. Skip products cut off by the frame
  edge below that.
- **Double-label a random 20%** of scenes independently. Agreement is the share of boxes
  that match at IoU ≥ 0.5 with the same `sku_id`. Require **≥95%**. Below that, revise the
  guidelines, relabel, and measure again.
- Export, convert to the scene schema below, then freeze. Labels never change after
  `real_manifest.sha256` is written.

## 5. Splits

- Assign **whole sessions**: about 30% to `real_dev` and 70% to `real_test`, with
  `split_sessions(sessions, 0.3, seed)` in `make_placeholder_real.py`.
- `ref_session` sessions must not appear in either scene split. The manifest check rejects
  shared sessions and reused image files.

## 6. Directory layout

```text
~/.cache/taphoa-ml/real_benchmark/          # --real-root
  scenes/<session_id>/<scene_id>.jpg       # checkout and empty-background photos
  refs/<sku_id>/<view>.jpg                 # ref_session photos, view ∈ front|back|angle45|tilted
  splits/real_dev.json
  splits/real_test.json
  splits/ref_session.json
ml/autoresearch/real_manifest.json         # committed once the capture is frozen
ml/autoresearch/real_manifest.sha256
```

Build the manifest with `real_eval.write_manifest(root, manifest_path, scenes=…, refs=…,
seen=…, unseen=…, lookalike_groups=…, placeholder=False)`. It writes the split files,
records their SHA-256s and both harness SHAs, writes the `.sha256` lock, and verifies the
result.

## 7. Formats

Scene row (`real_dev.json` and `real_test.json` are lists of these):

```json
{
  "scene_id": "s03_0042",
  "session_id": "2026-12-14_shopA",
  "phone": "redmi-note-12",
  "lighting": "fluorescent",
  "image_path": "scenes/2026-12-14_shopA/s03_0042.jpg",
  "image_sha256": "<sha256 of the file>",
  "items": [{ "sku_id": "coca-cola-can-320ml", "bbox": [412, 318, 590, 702] }]
}
```

Reference row (`ref_session.json`):

```json
{
  "sku_id": "coca-cola-can-320ml",
  "view": "front",
  "session_id": "2026-12-20_refs",
  "image_path": "refs/coca-cola-can-320ml/front.jpg",
  "image_sha256": "<sha256>",
  "bbox": [0, 0, 900, 1600]
}
```

Manifest (`real_manifest.json`; `real_manifest.sha256` holds its digest):

```json
{
  "schema_version": 1,
  "kind": "real_photo",
  "placeholder": false,
  "harness_sha256": {
    "eval_harness.py": "<sha256>",
    "real_eval.py": "<sha256>"
  },
  "seen_skus": ["…85…"],
  "unseen_skus": ["…15…"],
  "lookalike_groups": {
    "cocacola_cans": ["coca-cola-can-320ml", "coca-cola-zero-can-320ml"]
  },
  "few_shot": { "ks": [1, 2, 4], "seed": 0 },
  "splits": {
    "real_dev": {
      "path": "splits/real_dev.json",
      "sha256": "…",
      "sessions": ["…"],
      "rows": 60
    },
    "real_test": {
      "path": "splits/real_test.json",
      "sha256": "…",
      "sessions": ["…"],
      "rows": 140
    },
    "ref_session": {
      "path": "splits/ref_session.json",
      "sha256": "…",
      "sessions": ["…"],
      "rows": 400
    }
  }
}
```

The check requires each of the 100 SKUs to have at least `max(ks)` references, with
unique `(sku_id, view)` pairs, and requires every scene to record its `phone`.
