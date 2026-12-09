# Tạp Hóa Mini

Phone-first point of sale for neighborhood stores in Vietnam. Tạp Hóa Mini recognizes products from checkout photos and supports barcode and voice sales, inventory, receipts, debt tracking, and daily close.

## Layout

- [apps/mobile](apps/mobile/) contains the Expo app for Android, iOS, and web.
- [apps/backend](apps/backend/) contains the Rust API, recognition and inference services, and Postgres migrations.
- [apps/landing](apps/landing/) contains the marketing site.
- [packages](packages/) contains the typed API client, end-to-end tests, and assistant evaluations.
- [ml](ml/) contains recognition training, evaluation, and model cards. [infra](infra/) contains deployment and observability tooling.

## Local development

Use Node 24, pnpm 11.5.0, and Docker Compose. Run from the repository root.

```sh
pnpm install
cp .env.example .env
cp apps/mobile/.env.example apps/mobile/.env
docker compose up -d --wait
curl http://localhost:8080/readyz
pnpm --filter @taphoa/mobile start
```

Set `EXPO_PUBLIC_API_URL` to a URL the device can reach. Use `http://10.0.2.2:8080` in the Android emulator. For real local inference, follow the [edge model spec](docs/specs/edge-models.md).

Run `pnpm format:check`, `pnpm lint`, `pnpm lint:api`, `pnpm typecheck`, and `pnpm test` before review. Run `pnpm api:generate` after changing OpenAPI.

## Docs

- [Project rules](AGENTS.md), [mobile rules](apps/mobile/AGENTS.md), and [project skills](.agents/skills/).
- [Product requirements](docs/PRD.md), [glossary](CONTEXT.md), [living specs](docs/specs/), and [architecture decisions](docs/adr/).
- [OpenAPI](docs/api/openapi.yaml), [AsyncAPI](docs/api/asyncapi.yaml), and [deployment operations](.agents/skills/taphoa-deploy-ops/SKILL.md).
