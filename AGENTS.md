# taphoa-mini

Rust backend in [apps/backend](apps/backend/), Expo app in [apps/mobile](apps/mobile/), and shared packages in [packages](packages/). Read [mobile rules](apps/mobile/AGENTS.md) for Expo work and [project vocabulary](CONTEXT.md) for domain terms. See [specs](docs/specs/), [ADRs](docs/adr/), and [project skills](.agents/skills/).

Cache or optimize expensive test setup such as RSA key generation. The backend uses `opt-level = 3` overrides for `rsa` and `num-bigint-dig` in [Cargo.toml](apps/backend/Cargo.toml).

## Local checks and CI

- Before pushing, run `pnpm lint && pnpm lint:api && pnpm typecheck && pnpm test && pnpm check:rules`. The current root package has no `check:rules` script. See [local verification](.agents/skills/taphoa-local-verification/SKILL.md) for targeted checks.
- Treat CI as a final gate. Batch commits into locally verified milestones. The account shares 40 concurrent GitHub Actions slots and 3,000 private-repo minutes per month.
- Open PRs as drafts. Mark ready once implementation and local checks pass. Add heavy `e2e` or `bench` labels only on request.
- New workflows require concurrency with `cancel-in-progress: true`, path filters, and `timeout-minutes` on each job. Use Linux runners for new private PR jobs.

## Finishing a task

Each task uses an isolated git worktree. After verifying the PR merged into `main`, follow [worktree cleanup](.agents/skills/taphoa-local-verification/SKILL.md#worktree-cleanup) for the worktree and any nested worktrees.
