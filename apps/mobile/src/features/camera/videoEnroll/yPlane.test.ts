import { yPlaneThumbnail } from './yPlane';

const pixels = Uint8Array.of(10, 20, 0, 30, 40);
const box = { x: 0, y: 0, width: 1, height: 1 };

test.each([
  [0, false, [10, 20, 30, 40]],
  [90, false, [30, 10, 40, 20]],
  [180, false, [40, 30, 20, 10]],
  [270, false, [20, 40, 10, 30]],
  [90, true, [10, 30, 20, 40]],
] as const)(
  'samples padded Y at rotation %i, mirror %s',
  (rotation, isMirrored, expected) => {
    const result = yPlaneThumbnail(
      pixels,
      { width: 2, height: 2, rotation, isMirrored },
      3,
      box,
    );
    expect(result).toHaveLength(256);
    expect([result[0], result[15], result[240], result[255]]).toEqual(expected);
  },
);

test('samples only the upright detection box and rejects a short buffer', () => {
  const frame = {
    width: 2,
    height: 2,
    rotation: 90,
    isMirrored: false,
  } as const;
  expect(
    yPlaneThumbnail(pixels, frame, 3, {
      x: 0,
      y: 0.5,
      width: 0.5,
      height: 0.5,
    }),
  ).toEqual(Array(256).fill(40));
  expect(yPlaneThumbnail(pixels.subarray(0, 4), frame, 3, box)).toEqual([]);
});
