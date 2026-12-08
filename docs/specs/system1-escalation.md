# Checkout System-1 escalation

Multi-item checkout scans skip System-1 when every proposal has top-1 similarity at
least 0.72 and leads its runner-up by at least 0.10. A single enrolled candidate
has no competing runner-up. An extra proposal meeting the relaxed detector and
background cutoffs (0.25 and 0.35) can trigger a call even when the ordinary
proposals are confident. This check uses proposals the configured segmenter
returns. A detector that filters at 0.50 cannot supply detections below that
cutoff.

Each uncertain basket can submit one request to the selected provider. TypeSafe
receives a letterboxed 512px basket and 384px crops as base64 JPEGs, with two
questions per item that has a SKU shortlist. OpenRouter is an alternate provider
selected at startup. Checkout uses the local result after any provider failure.
Images and OCR text stay out of event payloads. [TypeSafe image contract](https://docs.typesafe.ai/images) · [OpenRouter vision input](https://openrouter.ai/blog/tutorials/send-image-to-llm/)

The shortlist starts with five vision candidates. When receipt OCR is available
within its 200ms sub-budget, the API reads 640px crops and reuses the receipt
catalog name lookup for Vietnamese text hints and additional matches. Remaining
slots can use visual candidates and further text matches, up to eight total.
The research harness's separate SigLIP text encoder is outside this backend
path. Accepted choices move to the front of the scan's candidates and preserve
the original visible alternatives in order. A winning choice outside the
original list adds one entry. Gallery entries marked suggest-only stay ambiguous.
The independent foreground result can suppress a proposal.

## Configuration

| Environment variable                                                       | Default and behavior                                                                                                       |
| -------------------------------------------------------------------------- | -------------------------------------------------------------------------------------------------------------------------- |
| `SYSTEM1_PROVIDER`                                                         | `off`. Set to `typesafe` or `openrouter` to enable.                                                                        |
| `SYSTEM1_HIGH_THRESHOLD`                                                   | `0.72`. A matching edge model card overrides it through `embedder.thresholds.system1_high`.                                |
| `SYSTEM1_TIMEOUT_MS`                                                       | `1500` for preparation and HTTP together. The API also reserves 500ms for persistence under its 18s request deadline.      |
| `SYSTEM1_DAILY_CALL_LIMIT`                                                 | `1000` attempted calls per API process per UTC day. Set to `0` to prevent calls.                                           |
| `SYSTEM1_ESTIMATED_COST_USD`                                               | `0.001` per attempt as a planning estimate. Set from billing data for the chosen provider.                                 |
| `TYPESAFE_API_KEY`, `JEV_URL`, `JEV_MODEL`                                 | TypeSafe key, endpoint (defaults to `https://api.typesafe.ai/v1/systemone`), model (defaults to `jev-1.14.0`).             |
| `OPENROUTER_API_KEY`, `SYSTEM1_OPENROUTER_URL`, `SYSTEM1_OPENROUTER_MODEL` | OpenRouter key, endpoint (defaults to `https://openrouter.ai/api/v1/chat/completions`), required image-capable model slug. |

The in-memory call cap is shared by concurrent requests in a process. It resets at
UTC midnight and on restart. Total allowance scales with replicas and restarts.
Attempts consume a slot even when the response is slow or fails. A missing key
or invalid configuration leaves System-1 off. The receipt `DECISIONS_MODEL` is
configured independently.

The committed `scan.completed` envelope and PostHog `scan_completed` carry
`escalated`, `api_provider`, `api_latency_ms`, `estimated_cost_usd`, and
`fallback_reason`. `escalated` means the API attempted an external call. Latency is
null when no call started. Checkout still creates the scan with HTTP 201 and it
can be fetched with HTTP 200 on budget exhaustion, timeout, offline transport,
rate limiting, provider HTTP errors, or invalid responses.

## Offline call-reduction and quality replay

Use the locked v3 `val_dev` split and a clean-basket scene-ID list defined before
looking at the results. Reuse the cached dual-head run with
`python ml/autoresearch/hybrid_jev_reranker.py --gallery v3 --split val_dev --mode dual_head_scene_batch --offline`.
A missing cached response stops that run. Count-only analysis can read the local
`visual/<fingerprint>/galleries/v3/<fingerprint>/dual_head_scene_batch/val_dev-0.25-0.35.json`
cache directly, without model or provider calls.

```python
import json
import sys
from pathlib import Path

scenes = json.loads(Path(sys.argv[1]).read_text())["scenes"]
clean_ids = set(Path(sys.argv[2]).read_text().splitlines())
high = float(sys.argv[3]) if len(sys.argv) > 3 else 0.72
clean = [scene for scene in scenes if scene["scene_id"] in clean_ids]
assert clean and {scene["scene_id"] for scene in clean} == clean_ids
baseline_calls = gated_calls = 0
for scene in clean:
    proposals = scene["predictions"]
    relaxed = [p for p in proposals if p["det_conf"] >= 0.25 and p["top1_sim"] >= 0.35]
    strict = [p for p in relaxed if p["det_conf"] >= 0.50 and p["top1_sim"] >= 0.48]
    mismatch = len(relaxed) != len(strict)
    baseline_calls += bool(relaxed)
    gated_calls += mismatch or any(
        p["top1_sim"] < high or p["gap"] < 0.10 - 2**-23 for p in proposals
    )
assert baseline_calls, "Need at least one callable clean basket"
reduction = 1 - gated_calls / baseline_calls
print(f"{gated_calls}/{baseline_calls} calls, {reduction:.1%} reduction")
```

For quality, replay the locked split using local vision output on skipped baskets
and cached dual-head answers on escalated baskets. Apply the production
foreground cutoffs (0.20 strict, 0.50 relaxed) and promote the cached choice
when valid. Use the harness's `_scene_counts` and `_summarize` across all scenes for
micro F1 and top-1. Record the embedder, gallery fingerprint, threshold, cohort
and missing cache entries. Issue #502 targets at least 50% fewer clean-basket
calls, 83% validation F1 and 94% top-1. The Rust mocks verify orchestration without
establishing benchmark results.
