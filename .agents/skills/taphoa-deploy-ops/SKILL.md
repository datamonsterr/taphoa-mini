---
name: taphoa-deploy-ops
description: Verify taphoa-mini Railway backend, Clerk and Gemini configuration, Cloudflare edge inference, and PostHog deployment operations.
---

# Deploy and verify

## Railway

- `test` runs ephemeral backend, Postgres, and Redis services using its own data. `production` runs those services plus landing and the telemetry collector. Keep bucket, volume, and service declarations aligned with [Railway IaC](../../../.railway/railway.ts). Mobile releases use [EAS workflows](../../../apps/mobile/.eas/workflows/).
- Run [the deploy workflow](../../../.github/workflows/deploy.yml) for an authorized rollout. It deploys to `test` and runs E2E before sending the same revision to production. Backend uploads use the repository root as the Docker build context. Check deployment `SUCCESS`, `/readyz`, and the expected version. An upload receipt only confirms queueing.
- IaC uses `preserve()` for per-environment values and secrets. The workflow checks drift and leaves application of variables to the operator. Keep credentials out of Git, terminal output, and bundled Expo public variables.
- For variable drift, inspect the redacted plan, align the named variable or IaC declaration, and repeat the check. A project-wide `railway config apply` can delete buckets or change volume and service sources. Review the full plan and stop on deletes, region changes, or source changes.

```sh
railway link --project taphoa-mini --environment test
python3 -I scripts/ci/railway_drift.py test
railway environment link production
python3 -I scripts/ci/railway_drift.py production
```

## Clerk and voice

- Keep `CLERK_PUBLISHABLE_KEY` and `CLERK_SECRET_KEY` on each Railway backend and the corresponding values in CI secrets when needed. Mobile uses `EXPO_PUBLIC_CLERK_PUBLISHABLE_KEY` in EAS. Use matching Clerk instances per environment. See [Clerk identity](../../../docs/specs/assistant/auth-clerk.md).
- Direct Gemini voice uses `VOICE_MODEL_PROVIDER=gemini` and `GEMINI_API_KEY`. Startup rejects missing keys and `VOICE_REQUIRE_ZDR=1` in this mode. Use the OpenRouter provider when ZDR is required.

## Cloudflare edge inference

1. Verify the pinned model revision and detector/embedder SHA-256 hashes in the [edge card](../../../ml/edge/models.json).
2. For an authorized rollout use [Edge inference](../../../.github/workflows/edge-infer.yml) from `main`. The [Worker and container](../../../infra/edge-infer/) build uses `HF_TOKEN` as a BuildKit secret for private artifacts and provisions the `EDGE_INFER_TOKEN` Worker secret. The workflow also needs `CLOUDFLARE_API_TOKEN` and `CLOUDFLARE_ACCOUNT_ID`.
3. Check the Worker's `/healthz` for container state and send an authenticated `GET /v2/capabilities` to exercise the Rust service. The latter can wake a sleeping container.
4. Stage `INFERENCE_URL` (Worker HTTPS URL) and `INFERENCE_TOKEN` (matching `EDGE_INFER_TOKEN`) on Railway `test` first. Preserve `HF_TOKEN` for backend model fetches and verify `EMBEDDER=edge`, `SEGMENTER=edge`, and `EDGE_MODELS_CARD=/opt/models/models.json` against IaC. Deploy the Worker before switching the backend card. Verify a real checkout scan and its active model. Backend local fallback needs the corresponding edge artifacts.

## PostHog

Run offline validation, then a credentialed plan for the target project. Set `POSTHOG_PERSONAL_API_KEY` and `POSTHOG_PROJECT_ID` securely. Use the apply command with authorization and verify the resulting dashboards.

```sh
node infra/posthog/apply.mjs --dry-run --offline --only dashboards
node infra/posthog/apply.mjs --dry-run --only dashboards
node infra/posthog/apply.mjs --only dashboards
```

For direct OTLP, set `OTEL_EXPORTER_OTLP_ENDPOINT=https://us.i.posthog.com/i` and `OTEL_EXPORTER_OTLP_HEADERS=Authorization=Bearer%20<project-token>`. Cut over `test` before production. Send a request and check its trace and log in PostHog for the expected environment, service version, correlation, and redaction.

Keep [otel-collector](../../../infra/otel-collector/) available during the production observation week. To roll back, restore the collector endpoint and bearer header, then redeploy. Production uses the collector's private domain on port 4318. Test uses its public HTTPS endpoint. Retire the collector in a later reviewed change.
