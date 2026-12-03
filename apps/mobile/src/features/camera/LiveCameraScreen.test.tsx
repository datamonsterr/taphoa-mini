import { act, fireEvent, screen, waitFor } from '@testing-library/react-native';

import * as images from '@/lib/api/images';
import type { Scan } from '@/lib/api/types';
import { useCartStore } from '@/stores/cart';
import { resetMockDb } from '@/test/mock';
import { createTestQueryClient, renderWithProviders } from '@/test/render';

import { CameraScreen } from './CameraScreen';
import type { ObjectDetectionProps } from './NativeLivePreview';

const mockPush = jest.fn();
const mockStartVoice = jest.fn().mockResolvedValue(undefined);
const mockStopVoice = jest.fn();
const mockCancelVoice = jest.fn();
const mockTakePicture = jest
  .fn()
  .mockResolvedValue({ uri: 'file:///live.jpg', width: 1080, height: 1440 });
const mockPreview = jest.fn();
const mockGranted = { granted: true, canAskAgain: true };

jest.mock('expo-router', () => {
  const router = { push: (...args: unknown[]) => mockPush(...args) };
  return {
    useRouter: () => router,
    useLocalSearchParams: () => ({ live: '1' }),
    useIsFocused: () => true,
  };
});

jest.mock('expo-camera', () => ({
  useCameraPermissions: () => [mockGranted, jest.fn()],
}));

jest.mock('@/features/assistant/voice/useVoiceInput', () => ({
  useVoiceInput: () => ({
    available: true,
    start: mockStartVoice,
    stop: mockStopVoice,
    cancel: mockCancelVoice,
    listening: true,
    partial: '',
    error: null,
  }),
}));

/* eslint-disable @typescript-eslint/no-require-imports -- Jest factories load React lazily. */
jest.mock('./LivePreview', () => {
  const { memo, useEffect, useImperativeHandle } = require('react');
  const { View } = require('react-native');
  return {
    useNativeCameraEnabled: () => true,
    isNativeObjectDetectorAvailable: () => true,
    LivePreview: memo(function Preview({
      cameraRef,
      onReadyChange,
      ...props
    }: {
      cameraRef: React.Ref<unknown>;
      onReadyChange: (ready: boolean) => void;
    } & ObjectDetectionProps) {
      mockPreview(props);
      useImperativeHandle(cameraRef, () => ({
        takePictureAsync: mockTakePicture,
      }));
      useEffect(() => onReadyChange(true), [onReadyChange]);
      return <View testID="live-camera-preview" />;
    }),
  };
});
/* eslint-enable @typescript-eslint/no-require-imports */

const scene = [
  { trackingId: 1, box: { x: 0.2, y: 0.2, width: 0.3, height: 0.4 } },
];
const frameSize = { width: 1080, height: 1440 };

beforeEach(() => {
  jest.clearAllMocks();
  resetMockDb();
  useCartStore.setState({ lines: [] });
});

afterEach(() => jest.restoreAllMocks());

async function renderCamera(
  props: React.ComponentProps<typeof CameraScreen> = {},
) {
  const queryClient = createTestQueryClient();
  await renderWithProviders(<CameraScreen {...props} />, queryClient);
  await waitFor(() => expect(queryClient.isFetching()).toBe(0));
  await act(async () => {
    await new Promise((resolve) => setTimeout(resolve, 0));
  });
}

const scanResult: Scan = {
  id: 'scan-live',
  image: {
    id: 'image-live',
    object_key: 'live.jpg',
    content_type: 'image/jpeg',
    byte_size: 1024,
    url: 'https://example.test/live.jpg',
    url_expires_at: '2026-12-04T00:00:00Z',
  },
  mode: 'multi',
  purpose: 'checkout',
  pipeline: { segmenter: 'test', embedder: 'test' },
  created_at: '2026-12-03T00:00:00Z',
  document: {
    detected: false,
    score: 0,
    text_lines: 0,
    line_boxes: [],
  },
  detections: [
    {
      id: 'detection-live',
      bbox: [100, 100, 300, 400],
      score: 0.9,
      crop_url: 'https://example.test/crop.jpg',
      match: 'matched',
      candidates: [
        {
          product_id: 'cola',
          name: 'Coca bàn',
          price: 12000,
          similarity: 0.95,
        },
        { product_id: 'tea', name: 'Trà bàn', price: 15000, similarity: 0.7 },
      ],
    },
  ],
};

test('keeps the camera open, puts automatic scans in the cart, and pays directly', async () => {
  const scan = jest.spyOn(images, 'createScan').mockResolvedValue(scanResult);
  const onFeedbackEdit = jest.fn();
  await renderCamera({ onFeedbackEdit });

  expect(screen.getByTestId('live-camera-preview')).toBeOnTheScreen();
  expect(mockPreview).toHaveBeenLastCalledWith(
    expect.objectContaining({ objectDetection: false }),
  );
  const start = screen.getByRole('button', { name: 'Bắt đầu quét trực tiếp' });
  await fireEvent.press(start);
  expect(mockStartVoice).toHaveBeenCalledTimes(1);
  const preview = mockPreview.mock.lastCall?.[0] as ObjectDetectionProps;
  expect(preview.objectDetection).toBe(true);
  await fireEvent(screen.getByTestId('live-camera-finder'), 'layout', {
    nativeEvent: { layout: { width: 360, height: 420 } },
  });
  await act(async () => {
    for (const timestamp of [0, 325, 650]) {
      preview.onObjects?.(scene, timestamp, frameSize);
    }
  });

  expect(await screen.findByText('Coca bàn')).toBeOnTheScreen();
  expect(scan).toHaveBeenCalledTimes(1);
  expect(scan).toHaveBeenCalledWith({
    image: { uri: 'file:///live.jpg', name: 'scan.jpg', type: 'image/jpeg' },
    mode: 'multi',
  });
  expect(screen.getByTestId('live-camera-preview')).toBeOnTheScreen();
  expect(screen.getByTestId('live-object-box')).toBeOnTheScreen();
  expect(screen.queryByTestId('scan-busy')).toBeNull();

  mockPreview.mockClear();
  await fireEvent.press(
    screen.getByRole('button', { name: /tăng.*Coca bàn/i }),
  );
  expect(onFeedbackEdit).toHaveBeenCalledWith(
    expect.objectContaining({
      type: 'qty_change',
      scanId: 'scan-live',
      detectionId: 'detection-live',
      quantity: 2,
      source: 'ui_list',
    }),
  );
  expect(useCartStore.getState().lines[0]?.qty).toBe(2);

  await fireEvent.press(screen.getByRole('button', { name: 'Đổi Coca bàn' }));
  await fireEvent.press(screen.getByRole('button', { name: 'Trà bàn' }));
  expect(screen.getByText('Trà bàn')).toBeOnTheScreen();
  expect(onFeedbackEdit).toHaveBeenLastCalledWith({
    type: 'swap',
    scanId: 'scan-live',
    detectionId: 'detection-live',
    originalProductId: 'cola',
    selectedProductId: 'tea',
    source: 'ui_list',
  });
  expect(useCartStore.getState().lines[0]).toMatchObject({
    productId: 'tea',
    suggestedProductId: 'cola',
    qty: 2,
    price: 15000,
  });
  await waitFor(() => expect(mockPreview).not.toHaveBeenCalled());

  await fireEvent.press(
    screen.getByRole('button', { name: 'Thanh toán, 2 món, 30.000đ' }),
  );
  expect(mockPush).toHaveBeenCalledWith('/pay');
});

test('stopping live mode stops voice and drops a late scan result', async () => {
  let finish!: (scan: Scan) => void;
  const scan = jest.spyOn(images, 'createScan').mockImplementation(
    () =>
      new Promise((resolve) => {
        finish = resolve;
      }),
  );
  await renderCamera();
  await fireEvent.press(
    screen.getByRole('button', { name: 'Bắt đầu quét trực tiếp' }),
  );
  const preview = mockPreview.mock.lastCall?.[0] as ObjectDetectionProps;
  await act(async () => {
    for (const timestamp of [0, 325, 650]) {
      preview.onObjects?.(scene, timestamp, frameSize);
    }
  });
  expect(scan).toHaveBeenCalledTimes(1);
  await fireEvent.press(
    screen.getByRole('button', { name: 'Dừng quét trực tiếp' }),
  );
  expect(mockStopVoice).toHaveBeenCalledTimes(1);
  expect(mockPreview).toHaveBeenLastCalledWith(
    expect.objectContaining({ objectDetection: false }),
  );
  await act(async () => finish(scanResult));
  expect(useCartStore.getState().lines).toEqual([]);
  expect(screen.getByTestId('live-camera-preview')).toBeOnTheScreen();
});
