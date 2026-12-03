import assert from 'node:assert/strict';
import { spawnSync } from 'node:child_process';
import {
  chmodSync,
  mkdtempSync,
  readFileSync,
  rmSync,
  writeFileSync,
} from 'node:fs';
import { tmpdir } from 'node:os';
import { dirname, join, resolve } from 'node:path';
import { test } from 'node:test';
import { fileURLToPath } from 'node:url';

const scriptsDir = dirname(fileURLToPath(import.meta.url));
const mobileDir = resolve(scriptsDir, '..');
const scriptPath = join(scriptsDir, 'e2e-expo-go.sh');
const previewYamlPath = join(mobileDir, '.maestro', 'expo-go', 'preview.yaml');

function runScriptWithStubs({ failAttempts = [] } = {}) {
  const binDir = mkdtempSync(join(tmpdir(), 'e2e-expo-go-test-'));
  const logFile = join(binDir, 'calls.log');
  const countFile = join(binDir, 'maestro.count');
  writeFileSync(logFile, '');

  const writeStub = (name, body) => {
    const file = join(binDir, name);
    writeFileSync(file, `#!/usr/bin/env bash\nset -euo pipefail\n${body}\n`);
    chmodSync(file, 0o755);
  };

  writeStub('adb', 'echo "adb $*" >> "$STUB_LOG"');
  writeStub('curl', 'echo "curl $*" >> "$STUB_LOG"');
  writeStub(
    'maestro',
    [
      'echo "maestro $*" >> "$STUB_LOG"',
      'n=0',
      'if [ -f "$STUB_COUNT" ]; then n="$(cat "$STUB_COUNT")"; fi',
      'n=$((n + 1))',
      'echo "$n" > "$STUB_COUNT"',
      'case ",${MAESTRO_FAIL_ATTEMPTS:-}," in',
      '  *,"$n",*) exit 1 ;;',
      'esac',
    ].join('\n'),
  );

  try {
    const result = spawnSync('bash', [scriptPath], {
      env: {
        ...process.env,
        PATH: `${binDir}:${process.env.PATH ?? ''}`,
        EXPO_GO_APK_URL: 'https://example.test/expo-go.apk',
        STUB_LOG: logFile,
        STUB_COUNT: countFile,
        MAESTRO_FAIL_ATTEMPTS: failAttempts.join(','),
      },
      encoding: 'utf8',
    });
    const calls = readFileSync(logFile, 'utf8')
      .trim()
      .split('\n')
      .filter(Boolean);
    return { result, calls };
  } finally {
    rmSync(binDir, { recursive: true, force: true });
    for (const artifact of [
      'expo-go.apk',
      'maestro-expo-go-report.xml',
      'maestro-expo-go-debug',
    ]) {
      rmSync(join(mobileDir, artifact), { recursive: true, force: true });
    }
  }
}

test('retries once after force-stop when attempt 1 fails and attempt 2 succeeds', () => {
  const { result, calls } = runScriptWithStubs({ failAttempts: [1] });

  assert.equal(result.status, 0, result.stderr);
  assert.equal(
    calls.some((line) => line.includes('api.expo.dev')),
    false,
  );
  const launches = calls.filter(
    (line) =>
      line.startsWith('adb shell am start ') &&
      line.includes('exp://10.0.2.2:8081'),
  );
  assert.equal(launches.length, 2);

  const maestroIndices = calls
    .map((line, i) => (line.startsWith('maestro test ') ? i : -1))
    .filter((i) => i !== -1);
  assert.equal(maestroIndices.length, 2);

  const forceStopIndex = calls.findIndex(
    (line) => line === 'adb shell am force-stop host.exp.exponent',
  );
  assert.ok(
    forceStopIndex > maestroIndices[0] && forceStopIndex < maestroIndices[1],
    `expected force-stop between attempts, got calls:\n${calls.join('\n')}`,
  );
});

test('succeeds on attempt 1 without force-stop and calls maestro once', () => {
  const { result, calls } = runScriptWithStubs({ failAttempts: [] });

  assert.equal(result.status, 0, result.stderr);
  assert.equal(
    calls.filter((line) => line.startsWith('maestro test ')).length,
    1,
  );
  assert.equal(
    calls.some((line) => line.includes('am force-stop')),
    false,
  );
});

test('exits non-zero after 2 attempts when both attempts fail', () => {
  const { result, calls } = runScriptWithStubs({ failAttempts: [1, 2] });

  assert.notEqual(result.status, 0);
  assert.equal(
    calls.filter((line) => line.startsWith('maestro test ')).length,
    2,
  );
});

test('preview.yaml sets initial extendedWaitUntil timeout to 90000', () => {
  const content = readFileSync(previewYamlPath, 'utf8');
  const match = content.match(
    /- extendedWaitUntil:\s*\n(?:\s+.*\n)*?\s+timeout:\s*(\d+)/,
  );
  assert.ok(match, 'expected an initial extendedWaitUntil step with timeout');
  assert.equal(Number(match[1]), 90000);
});
