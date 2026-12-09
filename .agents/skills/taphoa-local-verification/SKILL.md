---
name: taphoa-local-verification
description: Run taphoa-mini formatting, package, Rust, and workflow checks locally and safely remove merged worktrees.
---

# Local verification

Use Node 24 and pnpm 11.5.0. Run workspace commands from the repository root.

```sh
pnpm format:check
pnpm lint && pnpm lint:api && pnpm typecheck && pnpm test
pnpm check:rules
```

The current root package lacks a `check:rules` script. Report that gate as unavailable when absent. Run root tasks sequentially to limit Cargo lock and host contention. For a narrower check, use `pnpm --filter <package> <task>`.

```sh
pnpm --filter @taphoa/mobile test:coverage
pnpm --filter @taphoa/mobile check:bundle
mise exec actionlint@1.7.12 -- actionlint
```

Run mobile checks for app changes and actionlint for workflow edits. Run Rust checks from `apps/backend` with the worktree's isolated Cargo target.

```sh
cargo fmt --all --check
cargo clippy --locked --all-targets -- -D warnings
cargo nextest run --locked --workspace
cargo deny check advisories
```

Report filtered, ignored, and skipped tests. For a real-service claim, confirm the intended integration tests ran with the required database, Redis, or other service configuration.

## Worktree cleanup

1. Confirm the PR merged into `main` with `gh pr view <branch> --json state -q .state` or check the branch is merged into `origin/main`. Apply the same check to nested worktrees.
2. Run `cargo metadata --format-version 1 --no-deps --manifest-path apps/backend/Cargo.toml` from that worktree. Run `cargo clean --manifest-path apps/backend/Cargo.toml` only when `target_directory` is that worktree's private `apps/backend/target`. A shared target must be preserved.
3. From the main checkout, run `git worktree remove <path>`. If Git refuses, report the blocker and preserve the worktree. After successful removal, run `git branch -d <branch>`, `git worktree prune`, and `git worktree list`. Report remaining worktrees.
