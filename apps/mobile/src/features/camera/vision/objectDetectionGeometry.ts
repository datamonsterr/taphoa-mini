import { Platform } from 'react-native';
import type { Frame } from 'react-native-vision-camera';

export type ObjectBox = { x: number; y: number; width: number; height: number };
export type DetectedObject = { trackingId: number | null; box: ObjectBox };
export type FrameRotation = 0 | 90 | 180 | 270;
export type ObjectDetectionFrameMetadata = {
  /** Raw (before rotation) frame dimensions in pixels. */
  width: number;
  height: number;
  /** Clockwise rotation from the buffer to the upright output. */
  rotation: FrameRotation;
  /** Whether to flip horizontally after rotation. */
  isMirrored: boolean;
  /** Presentation timestamp in milliseconds on the camera's clock. */
  timestampMs: number;
};

const uprightRotation = { up: 0, left: 90, down: 180, right: 270 } as const;
// VisionCamera 5.2.4 exposes Android ImageProxy nanoseconds and iOS seconds.
const timestampScale = Platform.OS === 'android' ? 1e-6 : 1e3;

/** Read this while the frame is valid. It is safe to retain the returned values. */
export function getObjectDetectionFrameMetadata(
  frame: Frame,
): ObjectDetectionFrameMetadata {
  'worklet';
  return {
    width: frame.width,
    height: frame.height,
    rotation: uprightRotation[frame.orientation],
    isMirrored: frame.isMirrored,
    timestampMs: frame.timestamp * timestampScale,
  };
}

function clampUnit(value: number): number {
  'worklet';
  return Math.max(0, Math.min(1, value));
}

/** Convert a raw pixel box to upright, unmirrored unit coordinates. */
export function normalizeObjectBox(
  box: ObjectBox,
  frame: Omit<ObjectDetectionFrameMetadata, 'timestampMs'>,
): ObjectBox {
  'worklet';
  if (frame.width <= 0 || frame.height <= 0) {
    return { x: 0, y: 0, width: 0, height: 0 };
  }
  const x0 = clampUnit(box.x / frame.width);
  const x1 = clampUnit((box.x + box.width) / frame.width);
  const y0 = clampUnit(box.y / frame.height);
  const y1 = clampUnit((box.y + box.height) / frame.height);
  let left = x0;
  let top = y0;
  let right = x1;
  let bottom = y1;
  switch (frame.rotation) {
    case 90:
      [left, top, right, bottom] = [1 - y1, x0, 1 - y0, x1];
      break;
    case 180:
      [left, top, right, bottom] = [1 - x1, 1 - y1, 1 - x0, 1 - y0];
      break;
    case 270:
      [left, top, right, bottom] = [y0, 1 - x1, y1, 1 - x0];
      break;
  }
  return {
    x: frame.isMirrored ? 1 - right : left,
    y: top,
    width: Math.max(0, right - left),
    height: Math.max(0, bottom - top),
  };
}
