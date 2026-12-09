#!/usr/bin/env bash
# End-to-end run against a deployed backend.
#   BACKEND_URL        required; base URL, no trailing path
#   E2E_DIR            suite directory (default packages/e2e, created by epic E1)
#   LATENCY_P95_MS     network-adjusted hot-endpoint p95 budget in ms (default 200)
#   RECOGNITION_RUNS   recognition samples per probe (default 12; p90 ignores one outlier)
#   RECOGNITION_BUDGET_MS recognition p90 budget in ms (default 3000)
#   HEALTHZ_P95_MS     /healthz probe p95 budget in ms (default 400); latency_check.py applies it
#                      to the backend's Server-Timing app duration, so runner-to-Railway jitter
#                      (200+ ms happens) cannot fail it; client round trips are printed too
#   READYZ_P95_MS      /readyz p95 budget in ms (default 500); it pings Postgres, Redis and the
#                      bucket, so it is a dependency check, not a hot endpoint
#   LATENCY_SAMPLES    samples per latency probe (default 20)
#   CLERK_SECRET_KEY   required when the suite exists: the helpers create Clerk users and session
#                      tokens through the Clerk Backend API. The suite also reads CLERK_API_URL
#                      (optional); CLERK_PUBLISHABLE_KEY is for the Playwright specs only.
#   E2E_SOFT_STRICT   set to 1 to make the soft run (below) blocking too
#   E2E_SKIP_VOICE    set to 1 where the deployed voice provider is unavailable
# The suite runs twice: the blocking run covers the contract specs; the soft run covers the
# latency and live-model specs (tests/latency, recognition-latency, assistant-live, voice), whose
# budgets and shared free-model quota on Railway fail without a regression. A soft failure only
# emits a warning and a red entry in the job summary (exit 0) unless E2E_SOFT_STRICT=1.
# When the suite exists it runs through pnpm (`pnpm --filter @taphoa/e2e test:e2e`); until then a
# notice is emitted and a smoke check plus latency probe runs so the pipeline stays meaningful.
set -euo pipefail
here="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
repo="$(cd "$here/../.." && pwd)"
if [ -z "${BACKEND_URL:-}" ]; then
  echo "BACKEND_URL must be set" >&2
  exit 1
fi
base="${BACKEND_URL%/}"
suite="${E2E_DIR:-$repo/packages/e2e}"
samples="${LATENCY_SAMPLES:-20}"
budget="${LATENCY_P95_MS:-200}"
readyz_budget="${READYZ_P95_MS:-500}"
healthz_budget="${HEALTHZ_P95_MS:-400}"

if [ -f "$suite/package.json" ]; then
  if [ -z "${CLERK_SECRET_KEY:-}" ]; then
    echo "CLERK_SECRET_KEY must be set: the e2e suite creates Clerk users and session tokens (GitHub secret CLERK_SECRET_KEY, see .agents/skills/taphoa-deploy-ops/SKILL.md)" >&2
    exit 1
  fi
  echo "Running e2e suite in $suite against $base"
  export BACKEND_URL="$base"
  export LATENCY_P95_MS="$budget"
  export HOT_P95_MS="${HOT_P95_MS:-$budget}"
  script="$(node -e 'const s=require(process.argv[1]).scripts||{};console.log(s["test:e2e"]?"test:e2e":"test")' "$suite/package.json")"
  # No `--` before the vitest flags: pnpm would pass it on and vitest would read what follows
  # as file filters.
  soft_specs=(tests/latency.test.ts tests/recognition-latency.test.ts tests/assistant-live.test.ts tests/voice.test.ts)
  exclude_args=()
  for spec in "${soft_specs[@]}"; do exclude_args+=(--exclude "$spec"); done
  if [ "${E2E_SKIP_VOICE:-}" = "1" ]; then
    echo "::notice::Skipping live voice specs because the test environment voice provider is unavailable."
    exclude_args+=(--exclude tests/voice.test.ts)
  fi
  (cd "$repo" && pnpm --filter @taphoa/e2e run "$script" "${exclude_args[@]}")
  soft_log="$(mktemp)"
  if ! (cd "$repo" && pnpm --filter @taphoa/e2e run "$script" "${soft_specs[@]}") 2>&1 | tee "$soft_log"; then
    python3 -I "$here/soft_failure_summary.py" "$soft_log" || true
    if [ "${E2E_SOFT_STRICT:-}" = "1" ]; then
      echo "::error title=Deploy e2e::latency or live-model specs failed (E2E_SOFT_STRICT=1)"
      exit 1
    fi
    echo "::warning title=Deploy e2e::latency or live-model specs failed on the test environment (non-blocking); see this step’s log"
  fi
else
  echo "::notice::packages/e2e not present yet; running smoke and latency probes only."
  WAIT_ATTEMPTS=3 WAIT_INTERVAL=5 bash "$here/wait-healthy.sh" "$base"
fi

echo "Latency probes (/healthz p95 <= ${healthz_budget}ms; /readyz <= ${readyz_budget}ms)"
python3 -I "$here/latency_check.py" "$base" /healthz "$samples" "$healthz_budget"
python3 -I "$here/latency_check.py" "$base" /readyz "$samples" "$readyz_budget"
