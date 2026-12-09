import assert from 'node:assert/strict';
import { test } from 'node:test';
import { fileURLToPath } from 'node:url';

import { ESLint } from 'eslint';

const eslint = new ESLint({
  cwd: fileURLToPath(new URL('..', import.meta.url)),
});
const feature = 'src/features/fixture/Fixture.tsx';
const ui = 'src/components/ui/Fixture.tsx';
const theme = 'src/theme/fixture.ts';
const testPaths = [
  'src/test/fixture.ts',
  'src/features/fixture/Fixture.test.tsx',
  'src/components/ui/Fixture.test.tsx',
  'src/theme/fixture.test.ts',
];

async function lint(code, filePath = feature) {
  const [result] = await eslint.lintText(code, { filePath });
  assert.equal(result.fatalErrorCount, 0, JSON.stringify(result.messages));
  return result.messages
    .filter((message) => message.ruleId?.startsWith('no-restricted-'))
    .map(({ severity, ruleId, message }) => ({ severity, ruleId, message }));
}

async function rejects(code, filePath, ruleId, message, count = 1) {
  const errors = await lint(code, filePath);
  assert.equal(errors.length, count, JSON.stringify(errors));
  for (const error of errors) {
    assert.equal(error.severity, 2);
    assert.equal(error.ruleId, ruleId);
    assert.match(error.message, message);
  }
}

test('fontSize requires a token in production styles', async () => {
  const literal = 'export const s = { fontSize: 17, lineHeight: 22 };';
  await rejects(literal, ui, 'no-restricted-syntax', /fontSize/);
  for (const path of [theme, ...testPaths]) {
    assert.deepEqual(await lint(literal, path), []);
  }
  assert.deepEqual(
    await lint(
      "import { fontSize } from '@/theme'; export const s = { fontSize: fontSize[17] };",
      ui,
    ),
    [],
  );
});

test('hardcoded colors require tokens in production styles and JSX', async () => {
  const literals = [
    'export const colors = ["#fff", "#abcd", "#AABBCC", "#01020380"];',
    'export const colors = ["rgb(10 20 30)", "rgba(0, 0, 0, 0.5)", "hsl(0 0% 0%)", "HSLA(0, 0%, 0%, 1)"];',
    'export const icon = <Icon color="#fff" />;',
    'export const color = `#ffffff`;',
    'export const color = (alpha: number) => `rgba(0, 0, 0, ${alpha})`;',
  ];
  for (const [index, literal] of literals.entries()) {
    await rejects(
      literal,
      feature,
      'no-restricted-syntax',
      /color token/,
      index < 2 ? 4 : 1,
    );
  }
  for (const path of [theme, ...testPaths]) {
    assert.deepEqual(await lint(literals[0], path), []);
  }
  assert.deepEqual(
    await lint(
      "import { colors } from '@/theme'; export const styles = { color: colors.ink, testID: '#person' };",
    ),
    [],
  );
});

test('production source cannot import test helpers or relative mocks', async () => {
  const imports =
    "import '@/test/fixture'; import '../../test/mockFetch'; import '../../test/mock/fetch';";
  for (const path of [feature, ui, theme, 'src/components/icons.ts']) {
    await rejects(imports, path, 'no-restricted-imports', /test helpers/, 3);
  }
  for (const path of testPaths) {
    assert.deepEqual(await lint(imports, path), []);
  }
  assert.deepEqual(await lint("import '@/lib/date'; import './mocks';"), []);
});

test('theme and shared UI cannot import features or API modules', async () => {
  const imports =
    "import '@/features/camera/cameraSegmentation'; import type { Product } from '@/lib/api/types';";
  for (const path of [theme, ui]) {
    await rejects(
      imports,
      path,
      'no-restricted-imports',
      /shared UI and theme/,
      2,
    );
    assert.deepEqual(await lint("import '@/lib/i18n';", path), []);
  }
  for (const path of [feature, ...testPaths]) {
    assert.deepEqual(await lint(imports, path), []);
  }
});

test('only the icon module can import Lucide directly', async () => {
  const directImport = "import 'lucide-react-native';";
  for (const path of [feature, ui, theme, ...testPaths]) {
    await rejects(
      directImport,
      path,
      'no-restricted-imports',
      /components\/icons/,
    );
  }
  assert.deepEqual(await lint(directImport, 'src/components/icons.ts'), []);
});
