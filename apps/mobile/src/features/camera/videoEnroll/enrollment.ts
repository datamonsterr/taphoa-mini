import { intersectionOverUnion, type Box } from './geometry';

export const MIN_KEYFRAMES = 3;
export const DEFAULT_KEYFRAMES = 15;
export const MAX_KEYFRAMES = 15;
export const THUMB_SIZE = 16;
export const EVALUATE_MS = 200;
export const CAPTURE_LIMIT_MS = 15000;
export const COVERAGE_TARGET = 0.75;

// Thresholds for an 8-bit luma thumbnail in indoor shop lighting.
export const SHARPNESS_FLOOR = 65;
export const VIEW_MAD_FLOOR = 10;
export const VIEW_IOU_FLOOR = 0.65;
const FULL_VIEW_DISTANCE = 0.4;
const LUMA_DISTANCE_SCALE = 100;

export type KeyframeSample = { box: Box; luma: readonly number[] };
export type KeyframeRequest = {
  requestId: number;
  timestampMs: number;
  box: Box;
  sharpness: number;
};
export type KeyframeCandidate = KeyframeRequest & KeyframeSample;

export function clampKeyframeCount(count: number): number {
  if (!Number.isFinite(count)) return DEFAULT_KEYFRAMES;
  return Math.max(MIN_KEYFRAMES, Math.min(MAX_KEYFRAMES, Math.round(count)));
}

/** Samples an upright, tightly packed RGB thumbnail in the same coordinates as box. */
export function boxLumaThumbnail(
  pixels: Uint8Array,
  width: number,
  height: number,
  box: Box,
): number[] {
  'worklet';
  if (
    !Number.isInteger(width) ||
    !Number.isInteger(height) ||
    width <= 0 ||
    height <= 0 ||
    pixels.length < width * height * 3
  )
    return [];

  const result: number[] = [];
  for (let y = 0; y < THUMB_SIZE; y++) {
    for (let x = 0; x < THUMB_SIZE; x++) {
      const px = Math.max(
        0,
        Math.min(
          width - 1,
          Math.floor((box.x + ((x + 0.5) / THUMB_SIZE) * box.width) * width),
        ),
      );
      const py = Math.max(
        0,
        Math.min(
          height - 1,
          Math.floor((box.y + ((y + 0.5) / THUMB_SIZE) * box.height) * height),
        ),
      );
      const i = (py * width + px) * 3;
      result.push(
        0.299 * pixels[i]! + 0.587 * pixels[i + 1]! + 0.114 * pixels[i + 2]!,
      );
    }
  }
  return result;
}

export function laplacianVariance(luma: readonly number[]): number {
  'worklet';
  if (luma.length !== THUMB_SIZE ** 2) return 0;
  for (const value of luma) {
    if (!Number.isFinite(value) || value < 0 || value > 255) return 0;
  }
  let sum = 0;
  let squares = 0;
  let count = 0;
  for (let y = 1; y < THUMB_SIZE - 1; y++) {
    for (let x = 1; x < THUMB_SIZE - 1; x++) {
      const i = y * THUMB_SIZE + x;
      const lap =
        luma[i - 1]! +
        luma[i + 1]! +
        luma[i - THUMB_SIZE]! +
        luma[i + THUMB_SIZE]! -
        4 * luma[i]!;
      sum += lap;
      squares += lap * lap;
      count++;
    }
  }
  return Math.max(0, squares / count - (sum / count) ** 2);
}

function lumaDifference(a: readonly number[], b: readonly number[]): number {
  'worklet';
  if (a.length !== THUMB_SIZE ** 2 || b.length !== a.length) return 0;
  let diff = 0;
  for (let i = 0; i < a.length; i++) diff += Math.abs(a[i]! - b[i]!);
  return diff / a.length;
}

export function viewChanged(
  current: KeyframeSample,
  last: KeyframeSample,
): boolean {
  'worklet';
  return (
    intersectionOverUnion(current.box, last.box) < VIEW_IOU_FLOOR ||
    lumaDifference(current.luma, last.luma) >= VIEW_MAD_FLOOR
  );
}

export function passesSharpnessFloor(sharpness: number): boolean {
  'worklet';
  return sharpness >= SHARPNESS_FLOOR;
}

/** A normalized diversity proxy combining box geometry and appearance. */
function viewDistance(a: KeyframeSample, b: KeyframeSample): number {
  return Math.min(
    1,
    Math.max(
      1 - intersectionOverUnion(a.box, b.box),
      lumaDifference(a.luma, b.luma) / LUMA_DISTANCE_SCALE,
    ),
  );
}

function distanceToSet(
  sample: KeyframeSample,
  selected: readonly KeyframeSample[],
): number {
  return selected.reduce(
    (nearest, frame) => Math.min(nearest, viewDistance(sample, frame)),
    1,
  );
}

/** Seed farthest-point sampling with the frontal candidate used by the duplicate check. */
export function selectKeyframes(
  candidates: readonly KeyframeCandidate[],
  targetCount: number,
): KeyframeCandidate[] {
  const [front, ...rest] = candidates;
  if (!front) return [];
  const kept = [front];
  const limit = Math.min(clampKeyframeCount(targetCount), candidates.length);

  while (kept.length < limit) {
    let bestIndex = 0;
    let bestDistance = -1;
    for (let i = 0; i < rest.length; i++) {
      const candidate = rest[i]!;
      const distance = distanceToSet(candidate, kept);
      if (
        distance > bestDistance ||
        (distance === bestDistance &&
          candidate.sharpness > rest[bestIndex]!.sharpness)
      ) {
        bestIndex = i;
        bestDistance = distance;
      }
    }
    kept.push(rest.splice(bestIndex, 1)[0]!);
  }
  return kept;
}

/** Each selected view contributes based on how much space it adds to the preceding views. */
export function keyframeCoverage(
  kept: readonly KeyframeSample[],
  targetCount: number,
): number {
  const diversity = kept.reduce(
    (sum, frame, i) =>
      sum +
      Math.min(1, distanceToSet(frame, kept.slice(0, i)) / FULL_VIEW_DISTANCE),
    0,
  );
  return Math.min(1, diversity / clampKeyframeCount(targetCount));
}
