import type { HybridObject } from 'react-native-nitro-modules';
import type { Frame } from 'react-native-vision-camera';

export interface DetectedObject {
  trackingId: number | null;
  x: number;
  y: number;
  width: number;
  height: number;
}

export interface ObjectDetector extends HybridObject<{ android: 'kotlin' }> {
  /** Raw buffer pixel boxes. Synchronous on the frame worklet thread. */
  detectObjects(frame: Frame): DetectedObject[];
}
