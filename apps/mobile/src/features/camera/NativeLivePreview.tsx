import {
  useCallback,
  useEffect,
  useImperativeHandle,
  useMemo,
  useRef,
} from 'react';
import { StyleSheet } from 'react-native';
import {
  Camera,
  useFrameOutput,
  usePhotoOutput,
} from 'react-native-vision-camera';
import {
  useBarcodeScanning,
  useTextRecognition,
} from 'react-native-vision-camera-mlkit';
import { createSynchronizable, scheduleOnRN } from 'react-native-worklets';
import { ImageManipulator, SaveFormat } from 'expo-image-manipulator';
import { discardProbePhoto } from './capture';
import type { BarcodeScanningResult } from 'expo-camera';
import type { Size } from '@/lib/bbox';
import { PostHogMaskView } from '@/components/ui/ReplayMask';
import type { PictureTaker } from './capture';
import {
  getObjectDetectionFrameMetadata,
  useObjectDetector,
  type DetectedObject,
} from './vision/objectDetection';
import { frameSharpness } from './vision/frameSharpness';
import { addDetectionLuma } from './videoEnroll/yPlane';
import type { CameraVideoFrame } from './videoEnroll/useVideoKeyframes';

export const OBJECT_DETECTION_INTERVAL_MS = 125;

export type ObjectDetectionProps = {
  objectDetection?: boolean;
  /** Called on the React Native thread with the camera's timestamp in milliseconds. */
  onObjects?: (
    objects: DetectedObject[],
    timestampMs: number,
    sharpness: number | undefined,
    size: Size,
  ) => void;
  /** Warm the detector while the seller lines up the product before pressing the shutter. */
  prepareVideoDetection?: boolean;
  /** Include Y thumbnails and upright dimensions while taking enrollment keyframes. */
  onVideoFrame?: (frame: CameraVideoFrame) => void;
};

export function NativeLivePreview({
  cameraRef,
  onReadyChange,
  onBarcodeScanned,
  scanningRef,
  codeMode = false,
  objectDetection = false,
  onObjects,
  prepareVideoDetection = false,
  onVideoFrame,
}: {
  cameraRef: React.RefObject<PictureTaker | null>;
  onReadyChange: (ready: boolean) => void;
  onBarcodeScanned: (result: BarcodeScanningResult) => void;
  scanningRef: React.RefObject<boolean>;
  codeMode?: boolean;
} & ObjectDetectionProps) {
  const { barcodeScanning } = useBarcodeScanning({
    formats: ['EAN_13', 'EAN_8', 'UPC_A', 'UPC_E', 'CODE_128'],
  });
  const { textRecognition } = useTextRecognition({ language: 'LATIN' });
  const deliver = useCallback(
    (data: string, type: string) => {
      if (codeMode && scanningRef.current)
        onBarcodeScanned({ data, type } as BarcodeScanningResult);
    },
    [scanningRef, onBarcodeScanned, codeMode],
  );
  const codeEnabled = useMemo(() => createSynchronizable(false), []);
  useEffect(() => {
    codeEnabled.setBlocking(codeMode);
  }, [codeEnabled, codeMode]);
  const sampleLuma = onVideoFrame != null;
  const reportObjects = objectDetection && onObjects != null;
  const detectEnabled =
    !codeMode && (prepareVideoDetection || sampleLuma || reportObjects);
  const objectsEnabled = useMemo(() => createSynchronizable(false), []);
  const lastObjectFrame = useMemo(
    () => createSynchronizable<number | null>(null),
    [],
  );
  useEffect(() => {
    lastObjectFrame.setBlocking(null);
    objectsEnabled.setBlocking(detectEnabled);
    return () => objectsEnabled.setBlocking(false);
  }, [detectEnabled, lastObjectFrame, objectsEnabled]);
  const { detectObjects } = useObjectDetector(detectEnabled);
  const onObjectsRef = useRef(onObjects);
  const onVideoFrameRef = useRef(onVideoFrame);
  useEffect(() => {
    onObjectsRef.current = onObjects;
    onVideoFrameRef.current = onVideoFrame;
  }, [onObjects, onVideoFrame]);
  const deliverObjects = useCallback(
    (
      objects: DetectedObject[],
      timestampMs: number,
      sharpness: number | undefined,
      size: Size,
    ) => {
      if (objectsEnabled.getBlocking()) {
        onObjectsRef.current?.(objects, timestampMs, sharpness, size);
      }
    },
    [objectsEnabled],
  );
  const deliverVideoFrame = useCallback(
    (frame: CameraVideoFrame) => {
      if (objectsEnabled.getBlocking()) onVideoFrameRef.current?.(frame);
    },
    [objectsEnabled],
  );
  const lastFrame = useMemo(() => createSynchronizable(0), []);
  const frames = useFrameOutput({
    pixelFormat: 'yuv',
    dropFramesWhileBusy: true,
    onFrame(frame) {
      'worklet';
      try {
        if (!codeEnabled.getBlocking()) {
          if (!objectsEnabled.getBlocking()) return;
          const metadata = getObjectDetectionFrameMetadata(frame);
          const { timestampMs } = metadata;
          const last = lastObjectFrame.getBlocking();
          if (last != null && timestampMs - last < OBJECT_DETECTION_INTERVAL_MS)
            return;
          lastObjectFrame.setBlocking(timestampMs);
          try {
            const objects = detectObjects(frame);
            const sideways =
              metadata.rotation === 90 || metadata.rotation === 270;
            const size = {
              width: sideways ? metadata.height : metadata.width,
              height: sideways ? metadata.width : metadata.height,
            };
            if (sampleLuma) {
              scheduleOnRN(deliverVideoFrame, {
                detections: addDetectionLuma(frame, metadata, objects),
                size,
              });
            }
            if (reportObjects) {
              const sharpness = objects.length
                ? frameSharpness(frame)
                : undefined;
              scheduleOnRN(
                deliverObjects,
                objects,
                timestampMs,
                sharpness,
                size,
              );
            }
          } catch (error) {
            console.warn('Camera object detection failed', error);
          }
          return;
        }
        const now = Date.now();
        if (now - lastFrame.getBlocking() < 500) return;
        lastFrame.setBlocking(now);
        const result = barcodeScanning(frame);
        for (const code of result.barcodes) {
          if (code.rawValue)
            scheduleOnRN(deliver, code.rawValue, code.formatName);
        }
        if (!result.barcodes.length) {
          const text = textRecognition(frame).text;
          const match = text.match(/\b\d{6,20}\b/);
          if (match) scheduleOnRN(deliver, match[0], 'text');
        }
      } finally {
        frame.dispose();
      }
    },
  });
  const photos = usePhotoOutput({ containerFormat: 'jpeg', quality: 0.6 });
  const outputs = useMemo(() => [photos, frames], [photos, frames]);
  useImperativeHandle(
    cameraRef,
    () => ({
      async takePictureAsync(options) {
        const photo = await photos.capturePhotoToFile(
          {
            flashMode: 'off',
            enableShutterSound: options.shutterSound !== false,
          },
          {},
        );
        const uri = `file://${photo.filePath}`;
        try {
          const image = await ImageManipulator.manipulate(uri, {
            maxWidth: 1280,
            maxHeight: 1280,
          }).renderAsync();
          return await image.saveAsync({
            format: SaveFormat.JPEG,
            compress: options.quality ?? 0.6,
          });
        } finally {
          discardProbePhoto(uri);
        }
      },
    }),
    [photos],
  );
  useEffect(
    () => () => {
      frames.dispose();
      photos.dispose();
      onReadyChange(false);
    },
    [frames, photos, onReadyChange],
  );
  const ready = useCallback(() => onReadyChange(true), [onReadyChange]);
  const stopped = useCallback(() => onReadyChange(false), [onReadyChange]);
  return (
    <PostHogMaskView style={StyleSheet.absoluteFill}>
      <Camera
        style={StyleSheet.absoluteFill}
        device="back"
        isActive
        outputs={outputs}
        orientationSource={detectEnabled ? 'interface' : 'device'}
        implementationMode="compatible"
        resizeMode="cover"
        onPreviewStarted={ready}
        onPreviewStopped={stopped}
      />
    </PostHogMaskView>
  );
}
