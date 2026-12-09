# ADR 0014: Adopt corrected reference gallery v3

Status: Accepted · Date: 2026-12-08 · Protocol: [Autoresearch program](../../ml/autoresearch/program.md)

## Context

The v2 gallery was scraped and inconsistently matched to exact retail packs. Its
audit found only **42/280 enrolled references correct**. Gallery v3 records
reference provenance in `PROVENANCE.json` and applies stricter pack matching.
Real web images must show the exact product and pack; generated views may be
derived only from verified real images. Benchmark images are never reference
sources. Retailer imagery is for internal evaluation only.

The v3 audit predates the final merge of 48 seen-SKU fixes from
`~/.cache/taphoa-ml/gallery_v3_work/staging/b0..b3`. After that merge, nine SKUs
still use v2 references: `ao-mua-tien-loi-dung-1-lan`,
`c2-tra-xanh-dao-pet-360ml`, `dau-goi-xmen-for-boss-goi-6g`,
`hao-hao-suon-heo-toi-phi-74g`, `ostar-khoai-tay-tu-nhien-56g`,
`solite-bong-lan-cuon-kem-bo`, `xuc-xich-cp-heo-40g`, `cosy-marie-136g`, and
`dau-phong-tan-tan-cot-dua-90g`. The first seven are seen SKUs; the last two
are unseen.

With the iter_013 detector, embedder, and inference config held fixed, the v3
rebaseline scored **78.49% val_dev F1**, compared with **72.73%** on v2. Seen
top-1 rose from **84.96%** to **91.15%**; unseen top-1 from **56.52%** to
**73.08%**; unseen F1 from **34.21%** to **45.78%**. V3 also improved in the
partial evaluation when only 17 SKUs had been updated: F1 was **74.24%**.

## Decision

1. Use `~/.cache/taphoa-ml/references_100_v3` as the evaluation gallery from
   this rebaseline forward. Pass it explicitly with
   `eval_harness.py --gallery ~/.cache/taphoa-ml/references_100_v3`; do not
   change benchmark defaults as part of this decision.
2. Keep provenance rules: exact-pack real web images are eligible; generated
   views must derive from verified real images; benchmark images are never
   reference sources. Retailer images remain internal-evaluation-only.
3. Record `iter_014_gallery_v3_rebaseline` as a new `baseline`. Detector,
   embedder, and inference settings remain the iter_013 pair and configuration.
4. Do not compare v2-era `results.tsv` rows against this baseline on
   identification or unseen-SKU metrics. They remain historical results under
   a different gallery. Compare trials only within a gallery baseline.
5. Keep HF archive publication pending a licensing decision. Do not upload
   gallery images or archive artifacts until that decision is made.

## Consequences

- `results.tsv` marks a metric comparability boundary at
  `iter_014_gallery_v3_rebaseline`; loop tracking restarts there.
- The nine remaining v2-reference SKUs are documented for follow-up. Their
  presence does not delay adopting v3 as the fixed gallery.
- The gallery and evaluation code remain external to Git. Reproduction requires
  the explicit `--gallery ~/.cache/taphoa-ml/references_100_v3` argument.
- Archive distribution remains blocked on licensing review.
