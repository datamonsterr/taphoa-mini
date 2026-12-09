---
name: taphoa-api-contract
description: Make schema-first HTTP and event changes across taphoa-mini OpenAPI, AsyncAPI, Rust handlers, and the Expo typed client.
---

# API and event contracts

1. Start with [OpenAPI](../../../docs/api/openapi.yaml) for HTTP and [AsyncAPI](../../../docs/api/asyncapi.yaml) for published events. Keep status codes, auth, payload fields, and event names aligned with callers. Specify retry and idempotency behavior for writes.
2. Lint the changed schemas and regenerate the typed client for OpenAPI changes.

   ```sh
   pnpm lint:api
   pnpm lint:api:async
   pnpm api:generate
   pnpm --filter @taphoa/api-client check:generated
   ```

   Commit [the generated TypeScript schema](../../../packages/api-client/src/schema.d.ts) with its OpenAPI change.

3. Implement the Rust handlers or event producers. Update the matching [HTTP contract tests](../../../apps/backend/crates/api/tests/contract.rs) and [event contract tests](../../../apps/backend/crates/api/tests/asyncapi.rs).

   ```sh
   cd apps/backend
   cargo test --locked -p taphoa-api --test contract --test asyncapi
   ```

4. Use [@taphoa/api-client](../../../packages/api-client/) from mobile. Update the endpoint wrapper and [mobile mock contract test](../../../apps/mobile/__tests__/contract/mock-contract.test.ts) when changing mobile-facing behavior. Run the focused contract suite from the repository root.

   ```sh
   pnpm --filter @taphoa/mobile exec jest --runInBand __tests__/contract/mock-contract.test.ts
   pnpm test:smoke:mock
   ```

Use `pnpm mock:api` to serve the OpenAPI mock on localhost port 4010. Mock and contract checks cover schemas and client behavior. Exercise real database, event delivery, or deployment paths separately when those guarantees change.
