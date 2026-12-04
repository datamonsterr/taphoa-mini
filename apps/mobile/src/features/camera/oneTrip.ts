import { capture } from '@/lib/analytics';

import { voiceFixturesEnabled } from '../voice/fixture';
import { MAX_SHOTS, type QuickPoint } from './quickEnroll';

/**
 * One-trip enrollment (roadmap R4, split from #301): one shutter press takes the angles, each is
 * cut out from a centre point in the background, and the sheet opens at once for name and price
 * (spoken or typed). Off by default: `EXPO_PUBLIC_ONE_TRIP_ENROLL=1` turns it on in a build;
 * development and e2e builds also honour the camera route param `one_trip=1`.
 */
export function oneTripEnabled(param: string | undefined): boolean {
  return (
    process.env.EXPO_PUBLIC_ONE_TRIP_ENROLL === '1' ||
    (param === '1' && voiceFixturesEnabled())
  );
}

export const ONE_TRIP_SHOTS = MAX_SHOTS;
export const ONE_TRIP_GAP_MS = 450;
export const ONE_TRIP_ANGLE_TIPS = [
  'Hướng mặt trước về máy ảnh',
  'Xoay sang mặt bên trái',
  'Xoay sang mặt bên phải',
  'Hướng mặt sau về máy ảnh',
  'Nghiêng để thấy mặt trên và mặt dưới',
];

/** The seller holds the product in the middle of the frame: prompt SAM there. */
export const centerPoint = (width: number, height: number): QuickPoint => ({
  x: Math.round(width / 2),
  y: Math.round(height / 2),
  label: 1,
});

// --- Spoken name and price -------------------------------------------------------------------

const DIGITS: Record<string, number> = {
  không: 0,
  một: 1,
  mốt: 1,
  hai: 2,
  ba: 3,
  bốn: 4,
  tư: 4,
  năm: 5,
  lăm: 5,
  nhăm: 5,
  sáu: 6,
  bảy: 7,
  bẩy: 7,
  tám: 8,
  chín: 9,
};
const SCALES: Record<string, number> = {
  nghìn: 1000,
  ngàn: 1000,
  chục: 10_000,
  triệu: 1_000_000,
};
const FILLERS = new Set(['linh', 'lẻ', 'đồng', 'đ']);
const NUMERIC = /^(\d{1,3}(?:[.,]\d{3})+|\d+)(k|đ)?$/;

const isPriceWord = (word: string) =>
  word in DIGITS ||
  word in SCALES ||
  FILLERS.has(word) ||
  word === 'mười' ||
  word === 'mươi' ||
  word === 'trăm' ||
  word === 'rưỡi' ||
  NUMERIC.test(word);

/** Evaluates spoken price words; undefined when they do not name an amount in đồng. */
function priceOf(words: string[]): number | undefined {
  let total = 0;
  let hundreds = 0;
  let current = 0;
  let lastScale = 0;
  let scaled = false;
  for (const word of words) {
    const numeric = NUMERIC.exec(word);
    if (numeric) {
      const value = Number(numeric[1]!.replace(/[.,]/g, ''));
      if (numeric[2] === 'k') {
        total += value * 1000;
        lastScale = 1000;
        scaled = true;
      } else {
        current += value;
        if (value >= 1000) scaled = true;
      }
    } else if (word in DIGITS) current += DIGITS[word]!;
    else if (word === 'mười') current += 10;
    else if (word === 'mươi') current *= 10;
    else if (word === 'trăm') {
      hundreds += current * 100;
      current = 0;
    } else if (word in SCALES) {
      const scale = SCALES[word]!;
      total += (hundreds + current || 1) * scale;
      hundreds = current = 0;
      lastScale = scale;
      scaled = true;
    } else if (word === 'rưỡi' && lastScale) total += lastScale / 2;
  }
  const amount = total + hundreds + current;
  return scaled && amount > 0 ? amount : undefined;
}

const capitalize = (text: string) =>
  text ? text[0]!.toLocaleUpperCase('vi') + text.slice(1) : text;

const splitWords = (segment: string) =>
  segment
    .split(/\s+/)
    .map((word) => word.replace(/[.,;!?]+$/, ''))
    .filter(Boolean);

/**
 * Splits one utterance such as "mì hảo hảo năm nghìn" into a name and a price in đồng. The price
 * is the trailing run of number words; it needs a scale word ("nghìn", "chục", "k"…) or at least
 * four digits, so "coca 330" stays a name. A comma or semicolon (outside grouped thousands like
 * "12,000đ") bounds the price suffix so trailing product numbers like "Coca 330, 5k" stay in
 * the name.
 */
export function parseNamePrice(text: string): { name: string; price?: number } {
  // Split on `;` and non-grouping `,`, preserving grouped thousands like `12,000` or `12.000,000`.
  const clauses: string[][] = [];
  const pattern = /(?<!\d)\d{1,3}(?:[.,]\d{3})+(?!\d)|[,;]/g;
  let lastIndex = 0;
  for (const match of text.matchAll(pattern)) {
    if (match[0] !== ',' && match[0] !== ';') continue;
    const idx = match.index!;
    const words = splitWords(text.slice(lastIndex, idx));
    if (words.length > 0) clauses.push(words);
    lastIndex = idx + 1;
  }
  const tail = splitWords(text.slice(lastIndex));
  if (tail.length > 0) clauses.push(tail);

  if (clauses.length === 0) return { name: '' };

  const lastClause = clauses.at(-1)!;
  let start = lastClause.length;
  while (
    start > 0 &&
    isPriceWord(lastClause[start - 1]!.toLocaleLowerCase('vi'))
  )
    start--;
  const price = priceOf(
    lastClause.slice(start).map((w) => w.toLocaleLowerCase('vi')),
  );
  if (price === undefined)
    return { name: capitalize(clauses.flat().join(' ')) };
  const nameWords = [
    ...clauses.slice(0, -1).flat(),
    ...lastClause.slice(0, start),
  ];
  if (nameWords.at(-1)?.toLocaleLowerCase('vi') === 'giá') nameWords.pop();
  return { name: capitalize(nameWords.join(' ')), price };
}

// --- Timing (gate C1: one product in 15 s or less) ------------------------------------------

let startedAt: number | undefined;
let videoCaptureMs: number | undefined;

/** The first shutter press of a one-trip enrollment. */
export function markOneTripStart(): void {
  startedAt = performance.now();
  videoCaptureMs = undefined;
}

export function markVideoCaptureFinished(): void {
  if (startedAt !== undefined)
    videoCaptureMs = Math.round(performance.now() - startedAt);
}

export function cancelOneTrip(): void {
  startedAt = undefined;
  videoCaptureMs = undefined;
}

/**
 * The product was saved: logs `enroll.one_trip_completed` (logcat / browser console) and the
 * `one_trip_enrollment_completed` product event with the time since the shutter press.
 */
export function finishOneTrip(props: {
  shot_count: number;
  voice_used: boolean;
  keyframe_count?: number;
}): void {
  if (startedAt === undefined) return;
  const { shot_count, voice_used, keyframe_count = 0 } = props;
  const duration_ms = Math.round(performance.now() - startedAt);
  const payload = {
    duration_ms,
    shot_count,
    voice_used,
  };
  const capture_ms = videoCaptureMs;
  cancelOneTrip();
  console.info('enroll.one_trip_completed', payload);
  capture('one_trip_enrollment_completed', payload);
  if (capture_ms !== undefined && keyframe_count > 0) {
    const video = { duration_ms, keyframe_count, capture_ms, voice_used };
    console.info('enroll.video_completed', video);
    capture('enroll.video_completed', video);
  }
}
