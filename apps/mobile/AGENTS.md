# Mobile development

Prioritize mobile-first patterns, performance, and cross-platform behavior. For Expo, EAS, or React Native changes, check the Expo major in [package.json](package.json). Use the matching `https://docs.expo.dev/versions/v<major>.0.0/` docs and find other topics in the [Expo docs index](https://docs.expo.dev/llms.txt).

Run commands from `apps/mobile` with pnpm 11.5.0.

```sh
pnpm exec expo install <package>
pnpm start
pnpm lint
pnpm typecheck
pnpm dlx expo-doctor
pnpm exec expo install --fix
```

Use Expo Install for SDK-compatible dependencies. Prefer Expo modules and check [project skills](../../.agents/skills/) before adding dependencies. Run lint and typecheck before finishing mobile work.

## Routing and native code

- Use Expo Router for navigation. Keep screens and `_layout.tsx` navigators in `src/app/`. Keep components, hooks, and utilities outside it. Import `Link`, `router`, and `useLocalSearchParams` from `expo-router`. See the [Expo Router guide](https://docs.expo.dev/router/introduction.md).
- Continuous Native Generation owns the generated `ios/` and `android/` directories. Configure native behavior in `app.json`, `app.config.ts`, and config plugins.
- For native modules beyond those bundled in Expo Go, use `pnpm exec expo run:android` or `pnpm exec expo run:ios` locally, or `pnpm dlx eas-cli@latest build --profile development`.

## EAS and GitHub Actions

- Use EAS for cloud builds, signing, submissions, and over-the-air updates. Run `pnpm dlx eas-cli@latest <command>`. See the [EAS guide](https://docs.expo.dev/eas/index.md).
- The linked Expo project loads workflows from [.eas/workflows](.eas/workflows/). Keep triggers narrow to conserve EAS minutes and builds.
- [Android preview](.eas/workflows/build-preview.yml) reuses the last matching native fingerprint. [Web deploy](.eas/workflows/deploy-web.yml) exports to EAS Hosting. Both trigger on app changes pushed to `main`.
- GitHub Actions runs [Maestro](../../.github/workflows/android-e2e.yml) and owns [lint, typecheck, Jest, bundle budgets, Expo Doctor, and web E2E](../../.github/workflows/ci.yml). EAS Maestro jobs require a paid plan.
- Use `[eas skip]` in the commit message to skip EAS runs for that push.
- Validate edited workflows from `apps/mobile` with `pnpm dlx eas-cli@latest workflow:validate .eas/workflows/<file>.yml --non-interactive`.

Follow the [root rules](../../AGENTS.md#finishing-a-task) for merge and worktree cleanup.
