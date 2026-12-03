/* eslint-disable @typescript-eslint/no-require-imports -- Jest mock factories run before imports. */
import { act, render, waitFor } from '@testing-library/react-native';
import { useRef } from 'react';
import { Platform } from 'react-native';
import { createObjectDetector } from '@taphoa/mlkit-object-detection';
import {
  NativeLivePreview,
  OBJECT_DETECTION_INTERVAL_MS,
  type ObjectDetectionProps,
} from './NativeLivePreview';
import { useBarcodeScanner } from './useBarcodeScanner';
import type { PictureTaker } from './capture';

const timestampPerMs = Platform.OS === 'android' ? 1e6 : 1e-3;
const mockFrame = {
  dispose: jest.fn(),
  timestamp: 1_000 * timestampPerMs,
  width: 128,
  height: 96,
  orientation: 'left',
  isMirrored: false,
  isPlanar: false,
};
let mockOnFrame: (frame: typeof mockFrame) => void;
const mockScan = jest.fn(() => ({
  barcodes: [{ rawValue: '4006381333931', formatName: 'EAN_13' }],
}));
const mockText = jest.fn(() => ({ text: '' }));
jest.mock('@taphoa/mlkit-object-detection');
jest.mock('react-native-vision-camera', () => {
  const { View } = require('react-native');
  const output = { dispose: jest.fn() };
  return {
    Camera: View,
    usePhotoOutput: () => output,
    useFrameOutput: ({ onFrame }: { onFrame: typeof mockOnFrame }) => {
      mockOnFrame = onFrame;
      return output;
    },
  };
});
jest.mock('react-native-vision-camera-mlkit', () => ({
  useBarcodeScanning: () => ({ barcodeScanning: mockScan }),
  useTextRecognition: () => ({ textRecognition: mockText }),
}));
jest.mock('react-native-worklets', () => ({
  createSynchronizable: <T,>(initial: T) => {
    let value = initial;
    return {
      getBlocking: () => value,
      setBlocking: (next: T) => {
        value = next;
      },
    };
  },
  scheduleOnRN: <T extends unknown[]>(fn: (...args: T) => void, ...args: T) =>
    fn(...args),
}));
const lookup = jest.fn().mockResolvedValue({ id: 'known' });
const onResult = jest.fn();

test('caps native object detection at eight frames per second', () => {
  expect(OBJECT_DETECTION_INTERVAL_MS).toBe(125);
});

function Harness({
  codeMode = true,
  ...objectProps
}: { codeMode?: boolean } & ObjectDetectionProps) {
  const ref = useRef<PictureTaker>(null);
  const scanningRef = useRef(true);
  const scanner = useBarcodeScanner({
    enabled: true,
    lookup,
    onResult,
    onError: jest.fn(),
  });
  return (
    <NativeLivePreview
      {...objectProps}
      codeMode={codeMode}
      cameraRef={ref}
      scanningRef={scanningRef}
      onBarcodeScanned={scanner.scan}
      onReadyChange={jest.fn()}
    />
  );
}

test('ML Kit barcode reaches lookup and releases the frame', async () => {
  await render(<Harness />);
  await act(async () => mockOnFrame(mockFrame));
  await waitFor(() => expect(lookup).toHaveBeenCalledWith('4006381333931'));
  expect(onResult).toHaveBeenCalledWith('4006381333931', { id: 'known' });
  expect(mockFrame.dispose).toHaveBeenCalledTimes(1);
});

test('ML Kit numeric text reaches the same lookup', async () => {
  lookup.mockClear();
  onResult.mockClear();
  mockScan.mockReturnValueOnce({ barcodes: [] });
  mockText.mockReturnValueOnce({ text: 'EAN 8931234567890' });
  await render(<Harness />);
  await act(async () => mockOnFrame(mockFrame));
  await waitFor(() => expect(lookup).toHaveBeenCalledWith('8931234567890'));
  expect(onResult).toHaveBeenCalledWith('8931234567890', { id: 'known' });
});

test('does not process frames outside code mode', async () => {
  mockScan.mockClear();
  mockText.mockClear();
  await render(<Harness codeMode={false} />);
  await act(async () => mockOnFrame(mockFrame));
  expect(mockScan).not.toHaveBeenCalled();
  expect(mockText).not.toHaveBeenCalled();
  expect(createObjectDetector).not.toHaveBeenCalled();
  expect(mockFrame.dispose).toHaveBeenCalled();
});

test('object detection is opt-in, throttles on frame time and yields to code mode', async () => {
  const detectObjects = jest.fn(() => [
    { trackingId: 7, x: 16, y: 12, width: 32, height: 12 },
    { trackingId: null, x: 32, y: 24, width: 32, height: 24 },
    { trackingId: null, x: 0, y: 0, width: 0, height: 0 },
  ]);
  const dispose = jest.fn();
  jest.mocked(createObjectDetector).mockReturnValueOnce({
    detectObjects,
    dispose,
    name: 'ObjectDetector',
    equals: jest.fn(),
    toString: () => 'ObjectDetector',
  });
  const onObjects = jest.fn();
  const { rerender } = await render(
    <Harness codeMode={false} onObjects={onObjects} />,
  );
  mockOnFrame(mockFrame);
  expect(detectObjects).not.toHaveBeenCalled();

  await rerender(
    <Harness codeMode={false} objectDetection onObjects={onObjects} />,
  );
  mockOnFrame(mockFrame);
  mockOnFrame({ ...mockFrame, timestamp: 1_100 * timestampPerMs });
  mockOnFrame({ ...mockFrame, timestamp: 1_250 * timestampPerMs });
  expect(detectObjects).toHaveBeenCalledTimes(2);
  expect(onObjects).toHaveBeenNthCalledWith(
    1,
    [
      { trackingId: 7, box: { x: 0.75, y: 0.125, width: 0.125, height: 0.25 } },
      { trackingId: null, box: { x: 0.5, y: 0.25, width: 0.25, height: 0.25 } },
    ],
    1_000,
    undefined,
    { width: 96, height: 128 },
  );
  expect(onObjects).toHaveBeenNthCalledWith(
    2,
    expect.any(Array),
    1_250,
    undefined,
    { width: 96, height: 128 },
  );

  await rerender(<Harness codeMode objectDetection onObjects={onObjects} />);
  mockOnFrame({ ...mockFrame, timestamp: 1_500 * timestampPerMs });
  expect(detectObjects).toHaveBeenCalledTimes(2);
  expect(dispose).toHaveBeenCalledTimes(1);
});

test('forwards sharpness from the Y plane before releasing the frame', async () => {
  jest.mocked(createObjectDetector).mockReturnValueOnce({
    detectObjects: () => [
      { trackingId: 7, x: 0, y: 0, width: 128, height: 96 },
    ],
    dispose: jest.fn(),
    name: 'ObjectDetector',
    equals: jest.fn(),
    toString: () => 'ObjectDetector',
  });
  const bytesPerRow = 132;
  const pixels = new Uint8Array(bytesPerRow * 96).fill(82);
  const dispose = jest.fn();
  const onObjects = jest.fn(() => {
    expect(dispose).toHaveBeenCalledTimes(onObjects.mock.calls.length - 1);
  });
  await render(
    <Harness codeMode={false} objectDetection onObjects={onObjects} />,
  );
  const frame = {
    ...mockFrame,
    dispose,
    isPlanar: true,
    getPlanes: () => [
      {
        isValid: true,
        width: 128,
        height: 96,
        bytesPerRow,
        getPixelBuffer: () => pixels.buffer,
      },
    ],
  };
  mockOnFrame(frame);
  for (let i = 1; i < pixels.length; i += 2) pixels[i] = 220;
  mockOnFrame({ ...frame, timestamp: 1_125 * timestampPerMs });
  const size = { width: 96, height: 128 };
  expect(onObjects).toHaveBeenNthCalledWith(
    1,
    expect.any(Array),
    1000,
    0,
    size,
  );
  expect(onObjects).toHaveBeenNthCalledWith(
    2,
    expect.any(Array),
    1125,
    1,
    size,
  );
  expect(dispose).toHaveBeenCalledTimes(2);
});

test('video worklet delivers Y thumbnails and upright size before releasing the frame', async () => {
  jest.mocked(createObjectDetector).mockReturnValueOnce({
    detectObjects: () => [
      { trackingId: 7, x: 0, y: 0, width: 128, height: 96 },
    ],
    dispose: jest.fn(),
    name: 'ObjectDetector',
    equals: jest.fn(),
    toString: () => 'ObjectDetector',
  });
  const plane = new Uint8Array(132 * 96).fill(82);
  const dispose = jest.fn();
  const onVideoFrame = jest.fn(() => expect(dispose).not.toHaveBeenCalled());
  await render(<Harness codeMode={false} onVideoFrame={onVideoFrame} />);
  const frame = {
    ...mockFrame,
    dispose,
    isPlanar: true,
    getPlanes: () => [
      {
        isValid: true,
        width: 128,
        height: 96,
        bytesPerRow: 132,
        getPixelBuffer: () => plane.buffer,
      },
    ],
  };
  mockOnFrame(frame);
  expect(onVideoFrame).toHaveBeenCalledWith({
    detections: [
      {
        trackingId: 7,
        box: { x: 0, y: 0, width: 1, height: 1 },
        luma: Array(256).fill(82),
      },
    ],
    size: { width: 96, height: 128 },
  });
  expect(dispose).toHaveBeenCalledTimes(1);
});

test('warms the detector before the video shutter and keeps the same tracker across it', async () => {
  const detectObjects = jest.fn(() => []);
  const createDetector = jest.mocked(createObjectDetector);
  createDetector.mockClear();
  createDetector.mockReturnValueOnce({
    detectObjects,
    dispose: jest.fn(),
    name: 'ObjectDetector',
    equals: jest.fn(),
    toString: () => 'ObjectDetector',
  });
  const { rerender } = await render(
    <Harness codeMode={false} prepareVideoDetection />,
  );
  mockOnFrame(mockFrame);
  expect(detectObjects).toHaveBeenCalledTimes(1);

  const onVideoFrame = jest.fn();
  await rerender(
    <Harness
      codeMode={false}
      prepareVideoDetection
      onVideoFrame={onVideoFrame}
    />,
  );
  mockOnFrame({ ...mockFrame, timestamp: 1_150 * timestampPerMs });
  expect(createDetector).toHaveBeenCalledTimes(1);
  expect(detectObjects).toHaveBeenCalledTimes(2);
  expect(onVideoFrame).toHaveBeenCalledTimes(1);
});
