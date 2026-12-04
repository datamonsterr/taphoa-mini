import {
  CAPTURE_LIMIT_MS,
  COVERAGE_TARGET,
  DEFAULT_KEYFRAMES,
  EVALUATE_MS,
  MAX_KEYFRAMES,
  MIN_KEYFRAMES,
  SHARPNESS_FLOOR,
  VIEW_IOU_FLOOR,
  VIEW_MAD_FLOOR,
  boxLumaThumbnail,
  clampKeyframeCount,
  keyframeCoverage,
  laplacianVariance,
  passesSharpnessFloor,
  selectKeyframes,
  viewChanged,
  type KeyframeCandidate,
} from './enrollment';

const box = { x: 0.25, y: 0.25, width: 0.5, height: 0.5 };
const checker = (base: number, amplitude = 20) =>
  Array.from(
    { length: 256 },
    (_, i) => base + ((i + Math.floor(i / 16)) % 2) * amplitude,
  );

const candidate = (
  requestId: number,
  base: number,
  amplitude = 20,
): KeyframeCandidate => {
  const luma = checker(base, amplitude);
  return {
    requestId,
    timestampMs: requestId * 300,
    box,
    luma,
    sharpness: laplacianVariance(luma),
  };
};

it('sets the Android keyframe timing, thresholds and coverage defaults', () => {
  expect({
    CAPTURE_LIMIT_MS,
    COVERAGE_TARGET,
    DEFAULT_KEYFRAMES,
    EVALUATE_MS,
    MAX_KEYFRAMES,
    MIN_KEYFRAMES,
    SHARPNESS_FLOOR,
    VIEW_IOU_FLOOR,
    VIEW_MAD_FLOOR,
  }).toEqual({
    CAPTURE_LIMIT_MS: 15000,
    COVERAGE_TARGET: 0.75,
    DEFAULT_KEYFRAMES: 15,
    EVALUATE_MS: 200,
    MAX_KEYFRAMES: 15,
    MIN_KEYFRAMES: 3,
    SHARPNESS_FLOOR: 65,
    VIEW_IOU_FLOOR: 0.65,
    VIEW_MAD_FLOOR: 10,
  });
});

it('samples only the requested box from an upright packed RGB thumbnail', () => {
  const pixels = new Uint8Array(4 * 4 * 3);
  for (const i of [5, 6, 9, 10]) pixels[i * 3] = 255;
  const thumb = boxLumaThumbnail(pixels, 4, 4, box);
  expect(thumb).toHaveLength(256);
  expect(thumb.every((value) => value === 0.299 * 255)).toBe(true);
  expect(boxLumaThumbnail(pixels.subarray(0, 6), 4, 4, box)).toEqual([]);
});

it('measures luma edge sharpness and rejects malformed or flat thumbnails', () => {
  expect(laplacianVariance(checker(100, 0))).toBe(0);
  expect(laplacianVariance(checker(100))).toBe(6400);
  expect(laplacianVariance([])).toBe(0);
  expect(laplacianVariance(Array(256).fill(NaN))).toBe(0);
  expect(laplacianVariance(checker(200, 100))).toBe(0);
});

it('recognizes a changed box or a changed luma thumbnail', () => {
  const front = candidate(1, 100);
  expect(viewChanged(front, candidate(2, 109))).toBe(false);
  expect(viewChanged(front, candidate(2, 110))).toBe(true);
  // An inset box has an IoU equal to its width as a share of the original.
  expect(viewChanged(front, { ...front, box: { ...box, width: 0.326 } })).toBe(
    false,
  );
  expect(viewChanged(front, { ...front, box: { ...box, width: 0.324 } })).toBe(
    true,
  );
});

it('accepts soft detail at the sharpness floor and rejects flat or blurrier frames', () => {
  expect(passesSharpnessFloor(laplacianVariance(checker(100, 0)))).toBe(false);
  expect(passesSharpnessFloor(laplacianVariance(checker(100, 2)))).toBe(false);
  expect(passesSharpnessFloor(65)).toBe(true);
  expect(passesSharpnessFloor(laplacianVariance(checker(100, 2.25)))).toBe(
    true,
  );
});

it('seeds farthest-point sampling with the front, choosing the sharper view on ties', () => {
  const front = candidate(1, 100);
  const near = candidate(2, 105, 40);
  const far = candidate(3, 0, 22);
  const otherSide = candidate(4, 199);
  const similarToFar = candidate(5, 5, 21);
  const candidates = [front, near, otherSide, far, similarToFar];
  expect(
    selectKeyframes(candidates, 3).map((frame) => frame.requestId),
  ).toEqual([1, 3, 4]);
  expect(candidates).toHaveLength(5);
  expect(selectKeyframes([], 3)).toEqual([]);
});

it('scores selected diversity, with identical views only contributing the initial view', () => {
  const front = candidate(1, 50);
  expect(keyframeCoverage([], 3)).toBe(0);
  expect(keyframeCoverage([front, front, front], 3)).toBeCloseTo(1 / 3);
  expect(keyframeCoverage([front, candidate(2, 70)], 3)).toBeCloseTo(0.5);
  expect(
    keyframeCoverage([front, candidate(2, 100), candidate(3, 200)], 3),
  ).toBe(1);
  expect(clampKeyframeCount(2)).toBe(3);
  expect(clampKeyframeCount(16)).toBe(15);
  expect(clampKeyframeCount(NaN)).toBe(15);
});
