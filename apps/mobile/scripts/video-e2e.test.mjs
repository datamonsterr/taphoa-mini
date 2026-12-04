import assert from 'node:assert/strict';
import { spawnSync } from 'node:child_process';
import {
  chmodSync,
  copyFileSync,
  existsSync,
  mkdirSync,
  mkdtempSync,
  readFileSync,
  rmSync,
  writeFileSync,
} from 'node:fs';
import { tmpdir } from 'node:os';
import { dirname, join, resolve } from 'node:path';
import { test } from 'node:test';
import { fileURLToPath } from 'node:url';
import { parseAllDocuments } from 'yaml';

const SCRIPTS_DIR = dirname(fileURLToPath(import.meta.url));
const MOBILE_DIR = resolve(SCRIPTS_DIR, '..');
const ENROLL_FLOW = join(MOBILE_DIR, '.maestro', 'video', 'enroll.yaml');

const videoLogWithKeyframes = (keyframes) =>
  [
    "11-30 15:50:25.069  7472  7519 I ReactNativeJS: 'enroll.video_completed', { duration_ms: 12400,",
    `11-30 15:50:25.069  7472  7519 I ReactNativeJS:   keyframe_count: ${keyframes},`,
    '11-30 15:50:25.069  7472  7519 I ReactNativeJS:   capture_ms: 5200,',
    '11-30 15:50:25.069  7472  7519 I ReactNativeJS:   voice_used: false }',
    "11-30 15:50:38.973  7472  7519 I ReactNativeJS: 'scan.tap_to_result', { duration_ms: 4156, ok: true, detection_count: 1 }",
  ].join('\n');

const VALID_VIDEO_LOG = videoLogWithKeyframes(6);

const FALLBACK_ONLY_LOG = [
  "11-30 15:40:10.000  7472  7519 I ReactNativeJS: 'enroll.one_trip_completed', { duration_ms: 9100, shot_count: 3, voice_used: false }",
  "11-30 15:40:20.000  7472  7519 I ReactNativeJS: 'scan.tap_to_result', { duration_ms: 3000, ok: false, detection_count: 0 }",
].join('\n');

function runE2eAndroid({
  maestroCodes,
  attemptLogs = {},
  videoEnroll = '1',
  gfxFail = false,
}) {
  const root = mkdtempSync(join(tmpdir(), 'video-e2e-'));
  const binDir = join(root, 'bin');
  const scriptsDir = join(root, 'scripts');
  const stateDir = join(root, 'state');
  mkdirSync(binDir);
  mkdirSync(scriptsDir);
  mkdirSync(stateDir);
  mkdirSync(join(root, '.maestro', 'video'), { recursive: true });

  for (const name of [
    'e2e-android.sh',
    'r4-gates.mjs',
    'startup-timing.mjs',
    'gfxinfo-budget.mjs',
  ]) {
    copyFileSync(join(SCRIPTS_DIR, name), join(scriptsDir, name));
  }
  chmodSync(join(scriptsDir, 'e2e-android.sh'), 0o755);

  writeFileSync(join(root, 'app.apk'), 'dummy-apk');
  writeFileSync(join(root, '.maestro', 'smoke.yaml'), 'appId: x\n---\n');
  writeFileSync(
    join(root, '.maestro', 'video', 'enroll.yaml'),
    'appId: x\n---\n',
  );
  writeFileSync(join(stateDir, 'attempt'), '0');

  maestroCodes.forEach((code, idx) => {
    writeFileSync(join(stateDir, `code-${idx + 1}`), String(code));
  });
  for (const [attempt, log] of Object.entries(attemptLogs)) {
    writeFileSync(join(stateDir, `attempt-${attempt}.log`), `${log}\n`);
  }

  const adbStub = join(binDir, 'adb');
  writeFileSync(
    adbStub,
    `#!/usr/bin/env bash
set -euo pipefail
STATE="$STUB_STATE_DIR"
printf '%s\\n' "$*" >> "$STATE/adb.calls"
case "\${1:-}" in
  logcat)
    if [ "\${2:-}" = "-c" ]; then
      : > "$STATE/logcat.buf"
      printf 'logcat_clear\\n' >> "$STATE/events"
    elif [ "\${2:-}" = "-d" ]; then
      cat "$STATE/logcat.buf" 2>/dev/null || true
    fi
    ;;
  shell)
    case "\${2:-}" in
      am)
        if [ "\${3:-}" = "force-stop" ]; then
          printf 'force_stop %s\\n' "\${4:-}" >> "$STATE/events"
          exit 0
        fi
        cat <<'OUT'
Starting: Intent { cmp=com.datamonsterr.taphoamini/.MainActivity }
Status: ok
LaunchState: COLD
TotalTime: 412
WaitTime: 425
ThisTime: 412
Complete
OUT
        ;;
      dumpsys)
        if [ "\${4:-}" = "reset" ]; then
          exit 0
        fi
        if [ "\${STUB_GFX_FAIL:-0}" = "1" ]; then
          printf 'Total frames rendered: 100\\nJanky frames: 99 (99.00%%)\\n90th percentile: 600 ms\\n'
        else
          printf 'Total frames rendered: 100\\nJanky frames: 10 (10.00%%)\\n90th percentile: 20 ms\\n'
        fi
        ;;
    esac
    ;;
esac
`,
  );
  chmodSync(adbStub, 0o755);

  const maestroStub = join(binDir, 'maestro');
  writeFileSync(
    maestroStub,
    `#!/usr/bin/env bash
set -euo pipefail
STATE="$STUB_STATE_DIR"
printf '%s\\n' "$*" >> "$STATE/maestro.calls"
if [[ "$*" == *".maestro/smoke.yaml"* ]]; then
  exit 0
fi
attempt=$(($(cat "$STATE/attempt") + 1))
printf '%s' "$attempt" > "$STATE/attempt"
printf 'maestro_attempt_%s\\n' "$attempt" >> "$STATE/events"
mkdir -p maestro-debug/screenshots
printf 'screenshot attempt %s\\n' "$attempt" > "maestro-debug/screenshots/attempt-\${attempt}.png"
printf '<testsuite name="attempt-%s"/>\\n' "$attempt" > maestro-report.xml
if [ -f "$STATE/attempt-\${attempt}.log" ]; then
  cat "$STATE/attempt-\${attempt}.log" >> "$STATE/logcat.buf"
fi
code=0
if [ -f "$STATE/code-\${attempt}" ]; then
  code=$(cat "$STATE/code-\${attempt}")
fi
exit "$code"
`,
  );
  chmodSync(maestroStub, 0o755);

  const env = { ...process.env };
  delete env.E2E_CLOCK_OFFSET_SECS;
  delete env.RUN_TAG;
  delete env.JANK_MAX_PERCENT;
  delete env.JANK_MAX_P90_MS;
  env.PATH = `${binDir}:${env.PATH ?? ''}`;
  env.E2E_VIDEO_ENROLL = videoEnroll;
  env.GITHUB_STEP_SUMMARY = join(root, 'step-summary.md');
  env.STUB_STATE_DIR = stateDir;
  env.STUB_GFX_FAIL = gfxFail ? '1' : '0';

  const res = spawnSync(
    'bash',
    [
      join(scriptsDir, 'e2e-android.sh'),
      join(root, 'app.apk'),
      '.maestro/video/enroll.yaml',
    ],
    { env, encoding: 'utf8' },
  );

  return {
    root,
    stateDir,
    res,
    cleanup: () => rmSync(root, { recursive: true, force: true }),
  };
}

test('video enroll Maestro flow sets >=18000ms for rotate prompt and >=25000ms for voice prompt', () => {
  const docs = parseAllDocuments(readFileSync(ENROLL_FLOW, 'utf8')).map((d) =>
    d.toJSON(),
  );
  const steps = docs[1];
  assert.ok(Array.isArray(steps), 'expected Maestro flow steps array');

  const findWaitTimeout = (label) => {
    const step = steps.find(
      (entry) =>
        entry?.extendedWaitUntil &&
        (entry.extendedWaitUntil.visible === label ||
          entry.extendedWaitUntil.visible?.text === label),
    );
    assert.ok(step, `missing extendedWaitUntil for "${label}"`);
    return step.extendedWaitUntil.timeout;
  };

  assert.ok(findWaitTimeout('Xoay sản phẩm chậm') >= 18000);
  assert.ok(findWaitTimeout('Nói tên và giá') >= 25000);
});

test('e2e-android.sh backs up attempt 1 artifacts before clearing logcat and passes on attempt 2', () => {
  const run = runE2eAndroid({
    maestroCodes: [1, 0],
    attemptLogs: {
      1: FALLBACK_ONLY_LOG,
      2: VALID_VIDEO_LOG,
    },
  });
  try {
    assert.equal(run.res.status, 0, run.res.stderr);

    const maestroCalls = readFileSync(
      join(run.stateDir, 'maestro.calls'),
      'utf8',
    )
      .trim()
      .split('\n');
    const flowCalls = maestroCalls.filter(
      (line) => !line.includes('.maestro/smoke.yaml'),
    );
    assert.equal(flowCalls.length, 2);

    const events = readFileSync(join(run.stateDir, 'events'), 'utf8')
      .trim()
      .split('\n');
    assert.deepEqual(events, [
      'force_stop com.datamonsterr.taphoamini',
      'force_stop com.datamonsterr.taphoamini',
      'logcat_clear',
      'maestro_attempt_1',
      'force_stop com.datamonsterr.taphoamini',
      'logcat_clear',
      'maestro_attempt_2',
    ]);

    assert.match(
      readFileSync(join(run.root, 'video-enroll-logcat-attempt1.txt'), 'utf8'),
      /enroll\.one_trip_completed/,
    );
    assert.doesNotMatch(
      readFileSync(join(run.root, 'video-enroll-logcat-attempt1.txt'), 'utf8'),
      /enroll\.video_completed/,
    );
    assert.match(
      readFileSync(join(run.root, 'maestro-report-attempt1.xml'), 'utf8'),
      /attempt-1/,
    );
    assert.equal(
      existsSync(
        join(
          run.root,
          'maestro-debug-attempt1',
          'screenshots',
          'attempt-1.png',
        ),
      ),
      true,
    );

    assert.match(
      readFileSync(join(run.root, 'video-enroll-logcat.txt'), 'utf8'),
      /enroll\.video_completed/,
    );
    assert.match(
      readFileSync(join(run.root, 'maestro-report.xml'), 'utf8'),
      /attempt-2/,
    );
    assert.equal(
      existsSync(
        join(run.root, 'maestro-debug', 'screenshots', 'attempt-2.png'),
      ),
      true,
    );
    assert.equal(
      existsSync(
        join(run.root, 'maestro-debug', 'screenshots', 'attempt-1.png'),
      ),
      false,
    );
    assert.match(
      readFileSync(join(run.root, 'step-summary.md'), 'utf8'),
      /enroll\.video_completed \{"duration_ms":12400,"keyframe_count":6,"capture_ms":5200,"voice_used":false\}/,
    );
  } finally {
    run.cleanup();
  }
});

test('e2e-android.sh evaluates the final attempt logcat rather than attempt 1 and skips backups when attempt 1 passes', () => {
  const retryFail = runE2eAndroid({
    maestroCodes: [1, 0],
    attemptLogs: {
      1: VALID_VIDEO_LOG,
      2: FALLBACK_ONLY_LOG,
    },
  });
  try {
    assert.equal(retryFail.res.status, 1);
    assert.match(
      readFileSync(
        join(retryFail.root, 'video-enroll-logcat-attempt1.txt'),
        'utf8',
      ),
      /enroll\.video_completed/,
    );
    assert.doesNotMatch(
      readFileSync(join(retryFail.root, 'video-enroll-logcat.txt'), 'utf8'),
      /enroll\.video_completed/,
    );
  } finally {
    retryFail.cleanup();
  }

  const firstPass = runE2eAndroid({
    maestroCodes: [0],
    attemptLogs: { 1: VALID_VIDEO_LOG },
  });
  try {
    assert.equal(firstPass.res.status, 0, firstPass.res.stderr);
    assert.equal(
      existsSync(join(firstPass.root, 'video-enroll-logcat-attempt1.txt')),
      false,
    );
    assert.equal(
      existsSync(join(firstPass.root, 'maestro-report-attempt1.xml')),
      false,
    );
    assert.equal(
      existsSync(join(firstPass.root, 'maestro-debug-attempt1')),
      false,
    );
  } finally {
    firstPass.cleanup();
  }
});

test('e2e-android.sh performs only one video retry and preserves exit precedence', () => {
  const maestroFirst = runE2eAndroid({
    maestroCodes: [2, 7, 0],
    attemptLogs: { 1: FALLBACK_ONLY_LOG, 2: FALLBACK_ONLY_LOG },
    gfxFail: true,
  });
  try {
    assert.equal(maestroFirst.res.status, 7);
    assert.equal(
      readFileSync(join(maestroFirst.stateDir, 'attempt'), 'utf8'),
      '2',
    );
    assert.equal(
      existsSync(join(maestroFirst.root, 'maestro-report-attempt1.xml')),
      true,
    );
  } finally {
    maestroFirst.cleanup();
  }

  const videoOverBudget = runE2eAndroid({
    maestroCodes: [1, 0],
    attemptLogs: { 1: FALLBACK_ONLY_LOG, 2: FALLBACK_ONLY_LOG },
    gfxFail: true,
  });
  try {
    assert.equal(videoOverBudget.res.status, 1);
  } finally {
    videoOverBudget.cleanup();
  }

  const standardNoRetry = runE2eAndroid({
    maestroCodes: [5, 0],
    videoEnroll: '0',
  });
  try {
    assert.equal(standardNoRetry.res.status, 5);
    assert.equal(
      readFileSync(join(standardNoRetry.stateDir, 'attempt'), 'utf8'),
      '1',
    );
    assert.equal(
      existsSync(join(standardNoRetry.root, 'maestro-report-attempt1.xml')),
      false,
    );
  } finally {
    standardNoRetry.cleanup();
  }
});

test('e2e-android.sh accepts 15-keyframe video enrollment logs and rejects 16-keyframe logs', () => {
  const accepted15 = runE2eAndroid({
    maestroCodes: [0],
    attemptLogs: { 1: videoLogWithKeyframes(15) },
  });
  try {
    assert.equal(accepted15.res.status, 0, accepted15.res.stderr);
    assert.match(
      readFileSync(join(accepted15.root, 'step-summary.md'), 'utf8'),
      /enroll\.video_completed \{"duration_ms":12400,"keyframe_count":15,"capture_ms":5200,"voice_used":false\}/,
    );
  } finally {
    accepted15.cleanup();
  }

  const rejected16 = runE2eAndroid({
    maestroCodes: [0],
    attemptLogs: { 1: videoLogWithKeyframes(16) },
  });
  try {
    assert.equal(rejected16.res.status, 1);
    assert.match(
      rejected16.res.stderr,
      /Expected a completed video enrollment with typed details and a successful scan/,
    );
  } finally {
    rejected16.cleanup();
  }
});
