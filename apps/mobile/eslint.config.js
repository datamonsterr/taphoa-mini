const { defineConfig } = require('eslint/config');
const { fixupPluginRules } = require('@eslint/compat');
const expoConfig = require('eslint-config-expo/flat');

// eslint-plugin-react still uses context APIs removed in ESLint 10.
const compatibleExpoConfig = expoConfig.map((config) =>
  config.plugins?.react
    ? {
        ...config,
        plugins: {
          ...config.plugins,
          react: fixupPluginRules(config.plugins.react),
        },
      }
    : config,
);

const sourceFiles = ['src/**/*.{ts,tsx}'];
const testFiles = ['src/test/**', 'src/**/*.test.*'];
const restrictImports = (...patterns) => ['error', { patterns }];
const lucideImport = {
  group: ['lucide-react-native', 'lucide-react-native/*'],
  message: 'Import icons from @/components/icons to keep the bundle small.',
};
const testImports = {
  group: ['@/test', '@/test/**', '**/test/mock*'],
  message: 'Import test helpers only from tests.',
};
const layeredImports = {
  group: ['@/features', '@/features/**', '@/lib/api', '@/lib/api/**'],
  message: 'Keep shared UI and theme independent of features and API modules.',
};
const colorLiteral =
  /^\s*(?:#(?:[\da-f]{3,4}|[\da-f]{6}|[\da-f]{8})\s*$|(?:rgba?|hsla?)\()/i;

module.exports = defineConfig([
  compatibleExpoConfig,
  {
    ignores: [
      'dist/*',
      'dist-*/*',
      'coverage/*',
      'playwright-report/*',
      'e2e-web/test-results/*',
      'e2e-web/screenshots/*',
    ],
  },
  {
    files: sourceFiles,
    ignores: ['src/components/icons.ts'],
    rules: {
      'no-restricted-imports': restrictImports(lucideImport),
    },
  },
  {
    files: sourceFiles,
    ignores: [...testFiles, 'src/components/icons.ts'],
    rules: {
      'no-restricted-imports': restrictImports(lucideImport, testImports),
    },
  },
  {
    files: ['src/components/icons.ts'],
    rules: {
      'no-restricted-imports': restrictImports(testImports),
    },
  },
  {
    files: ['src/theme/**/*.{ts,tsx}', 'src/components/ui/**/*.{ts,tsx}'],
    ignores: testFiles,
    rules: {
      'no-restricted-imports': restrictImports(
        lucideImport,
        testImports,
        layeredImports,
      ),
    },
  },
  {
    files: sourceFiles,
    ignores: ['src/theme/**', ...testFiles],
    rules: {
      'no-restricted-syntax': [
        'error',
        {
          selector: "Property[key.name='fontSize'] > Literal[raw=/^[0-9.]/]",
          message:
            'No numeric fontSize literals. Use typography.* or fontSize[n] from @/theme.',
        },
        {
          selector: `:matches(Literal[value=/${colorLiteral.source}/i], TemplateElement[value.cooked=/${colorLiteral.source}/i])`,
          message: 'Use a color token from @/theme.',
        },
      ],
    },
  },
  {
    files: ['scripts/**/*.mjs'],
    languageOptions: {
      globals: { Buffer: 'readonly', process: 'readonly', console: 'readonly' },
    },
  },
]);
