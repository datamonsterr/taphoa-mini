import { renderHook } from '@testing-library/react-native';
import {
  normalizeObjectBox,
  type FrameRotation,
  type ObjectBox,
} from './objectDetectionGeometry';
import { useObjectDetector as useWebObjectDetector } from './objectDetection.web';
import type { Frame } from 'react-native-vision-camera';

const input = { x: 16, y: 12, width: 32, height: 12 };
const frame = { width: 128, height: 96 };

test.each<[FrameRotation, ObjectBox, ObjectBox]>([
  [
    0,
    { x: 0.125, y: 0.125, width: 0.25, height: 0.125 },
    { x: 0.625, y: 0.125, width: 0.25, height: 0.125 },
  ],
  [
    90,
    { x: 0.75, y: 0.125, width: 0.125, height: 0.25 },
    { x: 0.125, y: 0.125, width: 0.125, height: 0.25 },
  ],
  [
    180,
    { x: 0.625, y: 0.75, width: 0.25, height: 0.125 },
    { x: 0.125, y: 0.75, width: 0.25, height: 0.125 },
  ],
  [
    270,
    { x: 0.125, y: 0.625, width: 0.125, height: 0.25 },
    { x: 0.75, y: 0.625, width: 0.125, height: 0.25 },
  ],
])(
  'normalizes rotation %i with and without horizontal mirroring',
  (rotation, upright, mirrored) => {
    expect(
      normalizeObjectBox(input, { ...frame, rotation, isMirrored: false }),
    ).toEqual(upright);
    expect(
      normalizeObjectBox(input, { ...frame, rotation, isMirrored: true }),
    ).toEqual(mirrored);
  },
);

test('clips boxes crossing the frame edges before normalizing', () => {
  expect(
    normalizeObjectBox(
      { x: -16, y: 72, width: 48, height: 48 },
      { ...frame, rotation: 90, isMirrored: false },
    ),
  ).toEqual({ x: 0, y: 0, width: 0.25, height: 0.25 });
});

test('returns an empty box for a frame with no dimensions', () => {
  expect(
    normalizeObjectBox(input, {
      ...frame,
      width: 0,
      rotation: 0,
      isMirrored: false,
    }),
  ).toEqual({ x: 0, y: 0, width: 0, height: 0 });
});

test('web returns no detections', async () => {
  const { result } = await renderHook(() => useWebObjectDetector());
  expect(result.current.detectObjects({} as Frame)).toEqual([]);
});
