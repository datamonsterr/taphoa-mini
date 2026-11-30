import type { Frame } from 'react-native-vision-camera';
import type { DetectedObject } from './objectDetectionGeometry';

export * from './objectDetectionGeometry';

const detector = {
  detectObjects(_frame: Frame): DetectedObject[] {
    'worklet';
    return [];
  },
};

export function useObjectDetector(_enabled = true) {
  return detector;
}
