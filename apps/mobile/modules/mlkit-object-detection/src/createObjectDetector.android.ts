import { TurboModuleRegistry } from 'react-native';
import type { ObjectDetector } from './ObjectDetector.nitro';

/** Capture this HybridObject in a worklet; dispose after stopping the frame output. */
export function createObjectDetector(): ObjectDetector | null {
  if (!TurboModuleRegistry.get('NitroModules')) return null;
  // eslint-disable-next-line @typescript-eslint/no-require-imports -- Expo Go can import the hook without Nitro.
  const { NitroModules } =
    require('react-native-nitro-modules') as typeof import('react-native-nitro-modules');
  if (!NitroModules.hasHybridObject('ObjectDetector')) return null;
  return NitroModules.createHybridObject<ObjectDetector>('ObjectDetector');
}
