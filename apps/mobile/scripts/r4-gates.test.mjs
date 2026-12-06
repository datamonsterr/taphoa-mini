import assert from 'node:assert/strict';
import { test } from 'node:test';

import * as r4 from './r4-gates.mjs';

const { gates, percentile, readTimings } = r4;

const logcat = `
11-25 10:00:01.000  1234  5678 I ReactNativeJS: 'enroll.one_trip_completed', { duration_ms: 12400, shot_count: 3, voice_used: true }
11-25 10:00:02.000  1234  5678 I ReactNativeJS: 'scan.tap_to_result', { duration_ms: 2100, ok: true, detection_count: 2 }
11-25 10:00:03.000  1234  5678 I ReactNativeJS: 'scan.tap_to_result', { duration_ms: 20004, ok: false, detection_count: 0 }
11-25 10:00:04.000  1234  5678 I ReactNativeJS: 'receipt.tap_to_navigation', { duration_ms: 900 }
enroll.one_trip_completed {"duration_ms":15000,"shot_count":3,"voice_used":false}
enroll.video_completed {"duration_ms":15000,"keyframe_count":6,"capture_ms":4200,"voice_used":false}
11-25 10:00:08.000  1234  5678 I ReactNativeJS: 'enroll.video_completed', { duration_ms: 12400, keyframe_count: 3, capture_ms: 8000, voice_used: true }
`;

test('reads enrollment and scan events from logcat and browser console lines', () => {
  assert.deepEqual(readTimings(logcat), {
    enroll: [12400, 15000],
    video: [
      {
        duration_ms: 15000,
        keyframe_count: 6,
        capture_ms: 4200,
        voice_used: false,
      },
      {
        duration_ms: 12400,
        keyframe_count: 3,
        capture_ms: 8000,
        voice_used: true,
      },
    ],
    scan: [2100, 20004],
    scanFailures: 1,
  });
});

test('ignores negative and fractional timing fields', () => {
  const valid = validVideoSample(14000, 3);
  const invalid = ['duration_ms', 'keyframe_count', 'capture_ms'].flatMap(
    (key) => [-3, 3.5].map((value) => ({ ...valid, [key]: value })),
  );
  const events = [...invalid, valid]
    .map((sample) => `enroll.video_completed ${JSON.stringify(sample)}`)
    .join('\n');
  assert.deepEqual(readTimings(events).video, [valid]);
});

test('percentile uses the nearest rank', () => {
  const values = Array.from({ length: 20 }, (_, i) => (i + 1) * 100);
  assert.equal(percentile(values, 50), 1000);
  assert.equal(percentile(values, 95), 1900);
  assert.equal(percentile([], 95), undefined);
});

const validVideoSample = (duration_ms, keyframe_count = 6) => ({
  duration_ms,
  keyframe_count,
  capture_ms: 4200,
  voice_used: false,
});

test('C1 averages the middle pair and fails at a median of 16,000 ms', () => {
  const durations = [...Array(5).fill(18_000), ...Array(5).fill(14_000)];
  const [c1] = gates({ video: durations.map((ms) => validVideoSample(ms)) });
  assert.equal(c1.value, 16_000);
  assert.equal(c1.pass, false);
  assert.equal(r4.median(durations), 16_000);
});

test('C1 needs ten valid video enrollments with a median of 15 s or less; C3 a p95 of 8 s or less', () => {
  const ten = {
    enroll: Array(10).fill(14000),
    video: Array.from({ length: 10 }, () => validVideoSample(14000)),
    scan: Array(20).fill(3000),
    scanFailures: 0,
  };
  assert.deepEqual(
    gates(ten).map((g) => [g.id, g.pass]),
    [
      ['C1', true],
      ['C3', true],
    ],
  );
  const few = {
    enroll: [1000],
    video: [validVideoSample(1000)],
    scan: [9000, 9000],
    scanFailures: 0,
  };
  assert.deepEqual(
    gates(few).map((g) => [g.id, g.pass]),
    [
      ['C1', false],
      ['C3', false],
    ],
  );
});

test('C1 passes at 15,000 ms and fails at 15,001 ms', () => {
  const results = (ms) =>
    gates({
      enroll: Array(10).fill(ms),
      video: Array.from({ length: 10 }, () => validVideoSample(ms)),
      scan: [],
    });
  assert.equal(results(15_000)[0].pass, true);
  assert.equal(results(15_001)[0].pass, false);
});

test('C1 rejects 10 fast fallback enrolls with zero video samples', () => {
  const fallbackOnly = gates({
    enroll: Array(10).fill(5000),
    video: [],
    scan: [],
  });
  assert.equal(fallbackOnly[0].pass, false);
});

test('C1 rejects 6 valid video samples plus 4 fallback enrolls', () => {
  const mixed = gates({
    enroll: Array(10).fill(5000),
    video: Array.from({ length: 6 }, () => validVideoSample(5000)),
    scan: [],
  });
  assert.equal(mixed[0].pass, false);
});

test('C1 accepts 3..15 keyframes and ignores video samples outside that range', () => {
  const inRange = gates({
    enroll: Array(10).fill(5000),
    video: [
      ...Array.from({ length: 8 }, () => validVideoSample(5000, 6)),
      validVideoSample(5000, 3),
      validVideoSample(5000, 15),
    ],
    scan: [],
  });
  assert.equal(inRange[0].pass, true);

  const outOfRange = gates({
    enroll: Array(12).fill(5000),
    video: [
      ...Array.from({ length: 9 }, () => validVideoSample(5000, 6)),
      validVideoSample(5000, 2),
      validVideoSample(5000, 16),
    ],
    scan: [],
  });
  assert.equal(outOfRange[0].pass, false);
});

test('exports the C1 and C3 limits in milliseconds', () => {
  assert.equal(r4.C1_LIMIT_MS, 15_000);
  assert.equal(r4.C3_LIMIT_MS, 8_000);
});

test('joins an event that logcat wrapped over several lines', () => {
  const wrapped = `
11-30 15:50:25.069  7472  7519 I ReactNativeJS: 'enroll.video_completed', { duration_ms: 130156,
11-30 15:50:25.069  7472  7519 I ReactNativeJS:   keyframe_count: 6,
11-30 15:50:25.069  7472  7519 I ReactNativeJS:   capture_ms: 5223,
11-30 15:50:25.069  7472  7519 I ReactNativeJS:   voice_used: false }
11-30 15:50:38.973  7472  7519 I ReactNativeJS: 'scan.tap_to_result', { duration_ms: 4156, ok: true, detection_count: 1 }
`;
  assert.deepEqual(readTimings(wrapped).video, [
    {
      duration_ms: 130156,
      keyframe_count: 6,
      capture_ms: 5223,
      voice_used: false,
    },
  ]);
  assert.deepEqual(readTimings(wrapped).scan, [4156]);
});
