// Reads gate C1 and C3 timings out of a device log and checks them (roadmap R4).
//   adb logcat -d -s ReactNativeJS:I > r4.log && node scripts/r4-gates.mjs r4.log
// Browser console exports work too. Exit code 1 when a gate fails or lacks samples.
import { readFileSync } from 'node:fs';
import { fileURLToPath } from 'node:url';

export const C1_LIMIT_MS = 15_000;
export const C3_LIMIT_MS = 8_000;

const LINE =
  /(enroll\.(?:one_trip|video)_completed|scan\.tap_to_result)\W.*?\bduration_ms["']?\s*:\s*(-?\d+(?:\.\d+)?)(?=\s*[,}]|\s*$)(.*)/;

const isCount = (value) => Number.isInteger(value) && value >= 0;

export function readTimings(text) {
  const out = { enroll: [], video: [], scan: [], scanFailures: 0 };
  // Metro wraps long objects over several logcat lines; join those continuations first.
  const joined = text.replace(
    /\n(?:\d\d-\d\d [\d:.]+ +\d+ +\d+ \w ReactNativeJS:)?\s{2,}(?=\w+\W)/g,
    ' ',
  );
  for (const line of joined.split('\n')) {
    const match = LINE.exec(line);
    if (!match) continue;
    const ms = Number(match[2]);
    if (!isCount(ms)) continue;
    if (match[1] === 'enroll.one_trip_completed') out.enroll.push(ms);
    else if (match[1] === 'enroll.video_completed') {
      const keyframes = Number(
        /\bkeyframe_count["']?\s*:\s*(-?\d+(?:\.\d+)?)(?=\s*[,}]|\s*$)/.exec(
          match[3],
        )?.[1],
      );
      const capture = Number(
        /\bcapture_ms["']?\s*:\s*(-?\d+(?:\.\d+)?)(?=\s*[,}]|\s*$)/.exec(
          match[3],
        )?.[1],
      );
      const voice = /voice_used\W+(true|false)/.exec(match[3]);
      if (isCount(keyframes) && isCount(capture) && voice) {
        out.video.push({
          duration_ms: ms,
          keyframe_count: keyframes,
          capture_ms: capture,
          voice_used: voice[1] === 'true',
        });
      }
    } else {
      out.scan.push(ms);
      if (/ok\W+false/.test(match[3])) out.scanFailures++;
    }
  }
  return out;
}

/** Nearest-rank percentile; undefined without samples. */
export function percentile(values, p) {
  if (values.length === 0) return undefined;
  const sorted = [...values].sort((a, b) => a - b);
  return sorted[Math.max(0, Math.ceil((p / 100) * sorted.length) - 1)];
}

/** Middle value, or the mean of the middle pair. Undefined without samples. */
export function median(values) {
  if (values.length === 0) return undefined;
  const sorted = [...values].sort((a, b) => a - b);
  const mid = Math.floor(sorted.length / 2);
  return sorted.length % 2 ? sorted[mid] : (sorted[mid - 1] + sorted[mid]) / 2;
}

/** C1: median of at least 10 video enrollments (3..15 keyframes) ≤ 15 s. C3: p95 of all scans (failures included) ≤ 8 s. */
export function gates({ video = [], scan = [] }) {
  const validVideo = video
    .filter((v) => v.keyframe_count >= 3 && v.keyframe_count <= 15)
    .map((v) => v.duration_ms);
  const c1 = median(validVideo);
  const c3 = percentile(scan, 95);
  return [
    {
      id: 'C1',
      label: `video enroll median (n=${validVideo.length}, need ≥ 10)`,
      value: c1,
      limit: C1_LIMIT_MS,
      pass: validVideo.length >= 10 && c1 <= C1_LIMIT_MS,
    },
    {
      id: 'C3',
      label: `identify p95 (n=${scan.length}, need ≥ 20)`,
      value: c3,
      limit: C3_LIMIT_MS,
      pass: scan.length >= 20 && c3 <= C3_LIMIT_MS,
    },
  ];
}

if (process.argv[1] === fileURLToPath(import.meta.url)) {
  const file = process.argv[2];
  const timings = readTimings(readFileSync(file ?? 0, 'utf8'));
  const results = gates(timings);
  for (const g of results)
    console.log(
      `${g.pass ? 'PASS' : 'FAIL'} ${g.id} ${g.label}: ${g.value ?? '-'} ms (limit ${g.limit} ms)`,
    );
  for (const sample of timings.video) {
    console.log(`enroll.video_completed ${JSON.stringify(sample)}`);
  }
  console.log(
    `scan failures (timeouts/errors, counted in p95): ${timings.scanFailures}`,
  );
  process.exit(results.every((g) => g.pass) ? 0 : 1);
}
