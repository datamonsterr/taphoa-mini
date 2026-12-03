# Production Railway migration: SFO to Singapore

## Current state and owner gate

Production `postgres-volume` and `redis-volume` are in `sfo`; `images-prod` and
`images-sin` are live buckets. Read-only checks on 2026-12-02 passed:

```sh
python3 -I scripts/ci/railway_drift.py production
railway config plan --environment production --detailed-exit-code
```

The plan reported that configuration is up to date. The owner deferred execution
on 2026-12-02 (“keep the database region where it is for now”). Do not run this
migration without explicit owner go-ahead. This document is ready-to-execute
only; it makes no production change.

## Pre-flight and backup

Use a quiet maintenance window. Confirm owner go-ahead, current Railway access,
enough local disk for a full database dump, and that the backend is healthy.
Link production, then inspect the complete plan before proceeding:

```sh
railway environment link production
railway config plan --environment production
```

Take a logical PostgreSQL backup using the production Postgres service's
`DATABASE_URL` injected into the local command environment. Keep credentials out
of terminal output and logs; do not use `--show-values` or print the URL. Store
the dump securely and retain it until migration and rollback are complete.

```sh
railway run --service Postgres --environment production -- sh -c \
  'pg_dump --format=custom --no-owner --no-acl "$DATABASE_URL"' \
  > production-before-sin.dump
pg_restore --list production-before-sin.dump > /dev/null
```

Proceed only if dump creation succeeds and `pg_restore --list` succeeds. Redis
contains ephemeral cache and rate-limit state; it is not durable data and is not
included in the PostgreSQL backup. Expect that state to be lost or reset.

## Configuration change

Apply this exact patch in `.railway/railway.ts`:

```diff
-    region: ctx.isEnvironment('test') ? 'asia-southeast1-eqsg3a' : 'sfo',
+    region: ctx.isEnvironment('test') ? 'asia-southeast1-eqsg3a' : 'sin',
...
-    region: ctx.isEnvironment('test') ? 'sin' : 'sfo',
+    region: 'sin',
```

Keep both bucket declarations (`images-prod` and `images-sin`) and all service
definitions unchanged.

## Apply and verify

Review the full environment plan. Abort if it contains any `- Delete` for a
bucket or service, or any change beyond the intended volume regions. Never pass
`--confirm-destructive` to force an unexpected plan.

```sh
railway environment link production && railway config plan --environment production
railway config apply --environment production
```

Allow Railway to finish the volume moves. If the PostgreSQL volume move resets
or loses database contents, restore the verified dump to the production
PostgreSQL database before declaring recovery. Keep the dump intact. With the
production `DATABASE_URL` injected into the restore command environment, restore
with:

```sh
railway run --service Postgres --environment production -- sh -c \
  'pg_restore --clean --if-exists --no-owner --no-acl --dbname="$DATABASE_URL"' \
  < production-before-sin.dump
```

Verify the production backend domain returns HTTP 200 from both `/healthz` and
`/readyz`; `/readyz` confirms PostgreSQL and Redis connectivity. Then run:

```sh
python3 -I scripts/ci/railway_drift.py production
```

Finally complete the G6 recognition scan latency benchmark with 20 scans from
the deployed production backend. Record p95; pass target is **≤ 2,101 ms**.
Do not close the migration until all checks pass and the dump is retained per
the owner's backup policy.

## Rollback

If migration or verification fails, revert the production volume declarations
in `.railway/railway.ts` to `sfo` (Redis production fallback `sfo`; Postgres
production region `sfo`), preserving the test region expressions and all other
resources. Review the full plan and abort on any bucket or service deletion.
Re-apply the reverted configuration, then restore `production-before-sin.dump`
to PostgreSQL using the restore command above if the volume move reset data.
Recheck `/healthz`, `/readyz`, and production drift before ending rollback.
