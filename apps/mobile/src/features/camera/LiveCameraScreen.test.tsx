import { act, fireEvent, screen, waitFor } from '@testing-library/react-native';

import * as images from '@/lib/api/images';
import type { Scan } from '@/lib/api/types';
import { useCartStore } from '@/stores/cart';
import { resetMockDb } from '@/test/mock';
import { createTestQueryClient, renderWithProviders } from '@/test/render';
import { speechMock } from '@/test/speech';

import { CameraScreen } from './CameraScreen';
import type { ObjectDetectionProps } from './NativeLivePreview';
import { initialQuickEnroll, useQuickEnrollStore } from './quickEnroll';
import { uploadPartsAsBlobs } from './testing';

const mockPush = jest.fn();
const mockTakePicture = jest
  .fn()
  .mockResolvedValue({ uri: 'file:///live.jpg', width: 1080, height: 1440 });
const mockPreview = jest.fn();
const mockGranted = { granted: true, canAskAgain: true };
let mockParams: Record<string, string>;

jest.mock('expo-router', () => {
  const router = { push: (...args: unknown[]) => mockPush(...args) };
  return {
    useRouter: () => router,
    useLocalSearchParams: () => mockParams,
    useIsFocused: () => true,
  };
});

jest.mock('expo-camera', () => ({
  useCameraPermissions: () => [mockGranted, jest.fn()],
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
  mockParams = { live: '1' };
  resetMockDb();
  speechMock.reset();
  useCartStore.setState({ lines: [] });
  useQuickEnrollStore.setState(initialQuickEnroll);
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

const startLive = () =>
  fireEvent.press(
    screen.getByRole('button', { name: 'Bắt đầu quét trực tiếp' }),
  );

const sendFrames = (objects = scene, start = 0, sharpness = 0.6) =>
  act(async () => {
    const preview = mockPreview.mock.lastCall?.[0] as ObjectDetectionProps;
    for (const offset of [0, 325, 650]) {
      preview.onObjects?.(objects, start + offset, sharpness, frameSize);
    }
  });

test('keeps the camera open, puts automatic scans in the cart, and pays directly', async () => {
  const scan = jest.spyOn(images, 'createScan').mockResolvedValue(scanResult);
  const onFeedbackEdit = jest.fn();
  await renderCamera({ onFeedbackEdit });

  expect(screen.getByTestId('live-camera-preview')).toBeOnTheScreen();
  expect(mockPreview).toHaveBeenLastCalledWith(
    expect.objectContaining({ objectDetection: false }),
  );
  await startLive();
  expect(speechMock.module.start).toHaveBeenCalledTimes(1);
  const preview = mockPreview.mock.lastCall?.[0] as ObjectDetectionProps;
  expect(preview.objectDetection).toBe(true);
  await fireEvent(screen.getByTestId('live-camera-finder'), 'layout', {
    nativeEvent: { layout: { width: 360, height: 420 } },
  });
  await sendFrames(scene, 0, 0.05);
  expect(scan).not.toHaveBeenCalled();
  await sendFrames(scene, 1000);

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
  await startLive();
  await sendFrames();
  expect(scan).toHaveBeenCalledTimes(1);
  await fireEvent.press(
    screen.getByRole('button', { name: 'Dừng quét trực tiếp' }),
  );
  expect(speechMock.module.stop).toHaveBeenCalledTimes(1);
  expect(mockPreview).toHaveBeenLastCalledWith(
    expect.objectContaining({ objectDetection: false }),
  );
  await act(async () => finish(scanResult));
  expect(useCartStore.getState().lines).toEqual([]);
  expect(screen.getByTestId('live-camera-preview')).toBeOnTheScreen();
});

test('adds only newly visible quantities and re-arms after the scene clears', async () => {
  const cola = scanResult.detections[0]!;
  const tea = {
    ...cola,
    id: 'detection-tea',
    candidates: [cola.candidates[1]!],
  };
  const expandedScan = {
    ...scanResult,
    id: 'scan-expanded',
    detections: [cola, tea],
  };
  const scan = jest
    .spyOn(images, 'createScan')
    .mockResolvedValueOnce(scanResult)
    .mockResolvedValueOnce(expandedScan)
    .mockResolvedValueOnce(scanResult);
  await renderCamera();
  await startLive();
  const now = jest.spyOn(Date, 'now').mockReturnValue(1000);

  await sendFrames();
  now.mockReturnValue(3500);
  const expanded = [
    ...scene,
    { trackingId: 2, box: { ...scene[0]!.box, x: 0.6 } },
  ];
  await sendFrames(expanded, 3000);
  expect(scan).toHaveBeenCalledTimes(2);
  expect(
    useCartStore.getState().lines.map(({ productId, qty }) => [productId, qty]),
  ).toEqual([
    ['cola', 1],
    ['tea', 1],
  ]);

  await sendFrames([], 4000);
  now.mockReturnValue(6000);
  await sendFrames(scene, 5000);
  expect(scan).toHaveBeenCalledTimes(3);
  expect(
    useCartStore.getState().lines.find(({ productId }) => productId === 'cola')
      ?.qty,
  ).toBe(2);
});

test('shows ambiguous alternatives and only bills the candidate the seller chooses', async () => {
  jest.spyOn(images, 'createScan').mockResolvedValue({
    ...scanResult,
    detections: [{ ...scanResult.detections[0]!, match: 'ambiguous' }],
  });
  const onFeedbackEdit = jest.fn();
  await renderCamera({ onFeedbackEdit });
  await startLive();
  await sendFrames();

  expect(screen.getByText('Chọn sản phẩm để thêm')).toBeOnTheScreen();
  expect(
    screen.getByRole('button', { name: 'Thêm Coca bàn, 12.000đ' }),
  ).toBeOnTheScreen();
  expect(useCartStore.getState().lines).toEqual([]);
  await fireEvent.press(
    screen.getByRole('button', { name: 'Thêm Trà bàn, 15.000đ' }),
  );
  expect(useCartStore.getState().lines).toEqual([
    expect.objectContaining({
      productId: 'tea',
      qty: 1,
      price: 15000,
      detectionId: 'detection-live',
    }),
  ]);
  expect(screen.queryByText('Chọn sản phẩm để thêm')).toBeNull();
  expect(onFeedbackEdit).toHaveBeenCalledWith(
    expect.objectContaining({
      type: 'tap_add',
      scanId: 'scan-live',
      detectionId: 'detection-live',
      selectedProductId: 'tea',
    }),
  );
});

test.each(['entry', 'mode'])(
  'explicit receipt %s takes precedence over live checkout',
  async (param) => {
    mockParams[param] = 'receipt';
    await renderCamera();
    expect(
      screen.getByRole('button', { name: 'Chụp và đọc hóa đơn' }),
    ).toBeOnTheScreen();
    expect(screen.queryByTestId('live-camera-screen')).toBeNull();
  },
);

test('searches on live utterances and drains canceled speech before starting enrollment', async () => {
  uploadPartsAsBlobs();
  await renderCamera();
  await startLive();
  await act(() => speechMock.emitResult('cà phê', true));
  expect(screen.getByTestId('voice-search-input')).toHaveDisplayValue('cà phê');
  await act(() => speechMock.emitResult('trà xanh', true));
  expect(screen.getByTestId('voice-search-input')).toHaveDisplayValue(
    'trà xanh',
  );

  const record = screen.getByRole('button', { name: 'Dừng quét trực tiếp' });
  await fireEvent(record, 'longPress');
  expect(speechMock.module.abort).toHaveBeenCalledTimes(1);
  expect(speechMock.module.start).toHaveBeenCalledTimes(1);
  await act(() => speechMock.emitResult('Lời cũ 20000', true));
  expect(screen.queryByTestId('voice-search-input')).toBeNull();
  await act(() => speechMock.emitEnd());
  expect(speechMock.module.start).toHaveBeenCalledTimes(2);
  await act(() => speechMock.emitResult('Bánh gạo 15000', true));
  await fireEvent(screen.getByTestId('smart-record-holding'), 'pressOut');
  await act(() => speechMock.emitEnd());
  expect(
    await screen.findByDisplayValue('Bánh gạo', {}, { timeout: 3500 }),
  ).toBeOnTheScreen();
});
