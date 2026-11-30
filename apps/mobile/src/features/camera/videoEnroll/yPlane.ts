import type { Frame } from 'react-native-vision-camera';

import type { ObjectDetectionFrameMetadata } from '../vision/objectDetectionGeometry';
import { THUMB_SIZE } from './enrollment';
import type { Box, DetectedObject } from './geometry';

export type VideoFrameDetection = DetectedObject & { luma?: number[] };

/** Sample Y in upright, unmirrored coordinates, honoring Android's row padding. */
export function yPlaneThumbnail(
  pixels: Uint8Array,
  {
    width,
    height,
    rotation,
    isMirrored,
  }: Omit<ObjectDetectionFrameMetadata, 'timestampMs'>,
  bytesPerRow: number,
  box: Box,
): number[] {
  'worklet';
  if (
    width <= 0 ||
    height <= 0 ||
    bytesPerRow < width ||
    pixels.length < (height - 1) * bytesPerRow + width
  )
    return [];

  const result: number[] = [];
  for (let row = 0; row < THUMB_SIZE; row++) {
    const y = box.y + ((row + 0.5) / THUMB_SIZE) * box.height;
    for (let col = 0; col < THUMB_SIZE; col++) {
      const x = box.x + ((col + 0.5) / THUMB_SIZE) * box.width;
      const uprightX = isMirrored ? 1 - x : x;
      let rawX = uprightX;
      let rawY = y;
      switch (rotation) {
        case 90:
          rawX = y;
          rawY = 1 - uprightX;
          break;
        case 180:
          rawX = 1 - uprightX;
          rawY = 1 - y;
          break;
        case 270:
          rawX = 1 - y;
          rawY = uprightX;
          break;
      }
      const px = Math.min(width - 1, Math.max(0, Math.floor(rawX * width)));
      const py = Math.min(height - 1, Math.max(0, Math.floor(rawY * height)));
      result.push(pixels[py * bytesPerRow + px]!);
    }
  }
  return result;
}

export function addDetectionLuma(
  frame: Frame,
  metadata: ObjectDetectionFrameMetadata,
  objects: DetectedObject[],
): VideoFrameDetection[] {
  'worklet';
  if (objects.length === 0 || !frame.isPlanar) return objects;
  // VisionCamera 5.2.4 exposes the Android YUV_420_888 planes in Y, U, V order.
  const y = frame.getPlanes()[0];
  if (!y || !y.isValid) return objects;
  const pixels = new Uint8Array(y.getPixelBuffer());
  const bytesPerRow = y.bytesPerRow;
  const plane = { ...metadata, width: y.width, height: y.height };
  return objects.map((object) => ({
    ...object,
    luma: yPlaneThumbnail(pixels, plane, bytesPerRow, object.box),
  }));
}
