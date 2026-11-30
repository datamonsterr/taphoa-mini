import { useEffect, useMemo, useState } from 'react';
import {
  createObjectDetector,
  type ObjectDetector,
} from '@taphoa/mlkit-object-detection';
import type { Frame } from 'react-native-vision-camera';
import {
  getObjectDetectionFrameMetadata,
  normalizeObjectBox,
  type DetectedObject,
} from './objectDetectionGeometry';

export * from './objectDetectionGeometry';

/** Capture detectObjects in a frame worklet. The caller owns the frame. */
export function useObjectDetector(enabled = true) {
  const [detector, setDetector] = useState<ObjectDetector | null>(null);
  useEffect(() => {
    if (!enabled) return;
    let detector: ObjectDetector | null = null;
    try {
      detector = createObjectDetector();
    } catch (error) {
      console.warn('Camera object detector unavailable', error);
    }
    // eslint-disable-next-line react-hooks/set-state-in-effect -- Create the native resource after commit and publish it to the frame worklet.
    setDetector(detector);
    return () => detector?.dispose();
  }, [enabled]);

  return useMemo(
    () => ({
      detectObjects(frame: Frame): DetectedObject[] {
        'worklet';
        if (!enabled || detector == null) return [];
        const metadata = getObjectDetectionFrameMetadata(frame);
        const objects: DetectedObject[] = [];
        for (const result of detector.detectObjects(frame)) {
          const box = normalizeObjectBox(result, metadata);
          // In STREAM_MODE the first frames may contain incomplete detections.
          if (box.width > 0 && box.height > 0) {
            objects.push({ trackingId: result.trackingId, box });
          }
        }
        return objects;
      },
    }),
    [detector, enabled],
  );
}
