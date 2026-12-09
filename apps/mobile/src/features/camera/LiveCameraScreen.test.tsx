import {
  act,
  fireEvent,
  screen,
  waitFor,
  within,
} from '@testing-library/react-native';
import { State } from 'react-native-gesture-handler';
import {
  fireGestureHandler,
  getByGestureTestId,
} from 'react-native-gesture-handler/jest-utils';

import * as images from '@/lib/api/images';
import * as api from '@/lib/api/products';
import { setApiTransport } from '@/lib/api/client';
import type { Scan } from '@/lib/api/types';
import * as speech from '@/lib/speech';
import { useCartStore } from '@/stores/cart';
import { createMockFetch, PRODUCT_IDS, resetMockDb } from '@/test/mock';
import { createTestQueryClient, renderWithProviders } from '@/test/render';
import { speechMock } from '@/test/speech';
import { PayScreen } from '@/features/pay/PayScreen';
import { buildVietQr } from '@/features/pay/vietqr';

import { CameraScreen } from './CameraScreen';
import * as liveScanDetections from './liveScanDetections';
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
let mockCanDetect: boolean;
let mockFocused: boolean;
const mockFocusListeners = new Set<() => void>();
const mockSubscribeFocus = (listener: () => void) => {
  mockFocusListeners.add(listener);
  return () => mockFocusListeners.delete(listener);
};

jest.mock('expo-router', () => {
  const { useSyncExternalStore } =
    jest.requireActual<typeof import('react')>('react');
  const router = { push: (...args: unknown[]) => mockPush(...args) };
  return {
    useRouter: () => router,
    useLocalSearchParams: () => mockParams,
    useIsFocused: () =>
      useSyncExternalStore(mockSubscribeFocus, () => mockFocused),
  };
});

jest.mock('./useScanFeedback', () => {
  const actual =
    jest.requireActual<typeof import('./useScanFeedback')>('./useScanFeedback');
  return {
    useScanFeedback: (
      observe?: Parameters<typeof actual.useScanFeedback>[0],
    ) => {
      const send = actual.useScanFeedback(observe);
      return (event: Parameters<typeof send>[0]) => {
        const posted = send(event);
        return event.type === 'remove_fp'
          ? posted.then(() => 'evt-remove')
          : posted;
      };
    },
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
    isNativeObjectDetectorAvailable: () => mockCanDetect,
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

beforeEach(() => {
  jest.clearAllMocks();
  mockParams = {};
  mockCanDetect = true;
  mockFocused = true;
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
  const rendered = await renderWithProviders(
    <CameraScreen {...props} />,
    queryClient,
  );
  await waitFor(() => expect(queryClient.isFetching()).toBe(0));
  await act(async () => {
    await new Promise((resolve) => setTimeout(resolve, 0));
  });
  return rendered;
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

const shoot = () =>
  fireEvent.press(screen.getByRole('button', { name: 'Chụp để quét' }));
const retake = () =>
  fireEvent.press(screen.getByRole('button', { name: 'Chụp lại' }));

test('captures and freezes one still, opens the cart, and pays directly', async () => {
  let finish!: (scan: Scan) => void;
  const scan = jest.spyOn(images, 'createScan').mockImplementation(
    () =>
      new Promise((resolve) => {
        finish = resolve;
      }),
  );
  const onFeedbackEdit = jest.fn();
  const camera = await renderCamera({ onFeedbackEdit });

  expect(screen.getByTestId('live-camera-preview')).toBeOnTheScreen();
  expect(mockPreview).toHaveBeenLastCalledWith(
    expect.objectContaining({ objectDetection: false }),
  );
  await shoot();
  expect(screen.getByTestId('live-camera-photo')).toBeOnTheScreen();
  expect(screen.queryByTestId('live-camera-preview')).toBeNull();
  expect(screen.queryByTestId('live-camera-cart')).toBeNull();
  expect(mockTakePicture).toHaveBeenCalledTimes(1);
  await waitFor(() => expect(scan).toHaveBeenCalledTimes(1));
  expect(scan).toHaveBeenCalledWith({
    image: { uri: 'file:///live.jpg', name: 'scan.jpg', type: 'image/jpeg' },
    mode: 'multi',
  });
  await act(() => finish(scanResult));
  expect(await screen.findByText('Coca bàn')).toBeOnTheScreen();
  expect(screen.getByTestId('live-camera-cart')).toBeOnTheScreen();
  expect(speechMock.module.start).not.toHaveBeenCalled();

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
  await fireEvent.press(
    screen.getByRole('button', { name: 'Đổi sang Trà bàn, 15.000đ' }),
  );
  expect(screen.getByText('Trà bàn')).toBeOnTheScreen();
  expect(onFeedbackEdit).toHaveBeenLastCalledWith(
    expect.objectContaining({
      type: 'swap',
      scanId: 'scan-live',
      detectionId: 'detection-live',
      originalProductId: 'cola',
      selectedProductId: 'tea',
      source: 'ui_list',
    }),
  );
  expect(useCartStore.getState().lines[0]).toMatchObject({
    productId: 'tea',
    suggestedProductId: 'cola',
    qty: 2,
    price: 15000,
  });

  const pay = screen.getByRole('button', {
    name: 'Thanh toán, 2 món, 30.000đ',
  });
  expect(within(pay).getByText('Thanh toán · 30.000đ')).toBeVisible();
  await fireEvent.press(pay);
  expect(mockPush.mock.calls).toEqual([['/pay']]);

  await camera.unmount();
  await renderWithProviders(<PayScreen />);
  expect(
    screen.getByRole('radio', { name: 'Chuyển khoản', checked: true }),
  ).toBeVisible();
  const qr = await screen.findByRole('image', { name: 'Mã VietQR 30.000đ' });
  const payload: string =
    within(qr).getByTestId('qr-code').props.accessibilityLabel;
  expect(payload).toContain('540530000');
  expect(payload).toBe(
    buildVietQr({
      bankBin: '970436',
      accountNumber: '0123456789',
      amount: 30000,
      memo: payload.match(/0809(TH [0-9A-Z]{6})/)?.[1],
    }),
  );
});

test('pressing a segment opens its five swap choices and undo restores the original item', async () => {
  const detection = scanResult.detections[0]!;
  const choices = Array.from({ length: 6 }, (_, index) => ({
    product_id: `alternative-${index}`,
    name: `Trà ${index + 1}`,
    price: 15000 + index * 1000,
    similarity: 0.8,
    thumbnail_url: `https://example.test/tea-${index}.jpg`,
  }));
  jest.spyOn(images, 'createScan').mockResolvedValue({
    ...scanResult,
    detections: [
      { ...detection, candidates: [detection.candidates[0]!, ...choices] },
      {
        ...detection,
        id: 'another-item',
        bbox: [500, 110, 250, 300],
        candidates: [choices[0]!],
      },
    ],
  });
  await renderCamera();
  await fireEvent(screen.getByTestId('live-camera-finder'), 'layout', {
    nativeEvent: { layout: { width: 360, height: 480 } },
  });
  await shoot();
  const segment = await screen.findByRole('button', {
    name: '1 · Coca bàn · 12.000đ',
  });
  expect(screen.queryByRole('button', { name: /^Đổi sang Trà/ })).toBeNull();

  await fireEvent.press(segment);
  expect(
    screen.getByRole('button', { name: 'Chọn Coca bàn', selected: true }),
  ).toBeVisible();
  expect(screen.getAllByRole('button', { name: /^Đổi sang Trà/ })).toHaveLength(
    5,
  );
  const chip = screen.getByRole('button', { name: 'Đổi sang Trà 1, 15.000đ' });
  expect(within(chip).getByText('Trà 1')).toBeVisible();
  expect(within(chip).getByText('15.000đ')).toBeVisible();
  expect(within(chip).getByTestId('line-photo').props.source).toEqual([
    expect.objectContaining({ uri: choices[0]!.thumbnail_url }),
  ]);

  await fireEvent.press(chip);
  expect(
    screen.getByRole('button', { name: '1 · Trà 1 · 15.000đ' }),
  ).toBeVisible();
  const mergedRow = screen.getByRole('button', {
    name: 'Chọn Trà 1',
    selected: true,
  });
  expect(mergedRow).toHaveProp('accessibilityHint', 'Vùng ảnh số 1, 2');
  expect(useCartStore.getState().lines[0]).toMatchObject({
    productId: choices[0]!.product_id,
    qty: 2,
  });
  await fireEvent.press(screen.getByRole('button', { name: 'Hoàn tác' }));
  expect(
    screen.getByRole('button', { name: '1 · Coca bàn · 12.000đ' }),
  ).toBeVisible();
  expect(useCartStore.getState().lines).toEqual([
    expect.objectContaining({
      productId: 'cola',
      name: 'Coca bàn',
      qty: 1,
      price: 12000,
    }),
    expect.objectContaining({
      productId: choices[0]!.product_id,
      detectionId: 'another-item',
      qty: 1,
    }),
  ]);
});

test('Retake returns to preview and ignores an in-flight scan', async () => {
  let finish!: (scan: Scan) => void;
  const scan = jest.spyOn(images, 'createScan').mockImplementation(
    () =>
      new Promise((resolve) => {
        finish = resolve;
      }),
  );
  await renderCamera();
  await shoot();
  await waitFor(() => expect(scan).toHaveBeenCalledTimes(1));
  await retake();
  expect(screen.getByTestId('live-camera-preview')).toBeOnTheScreen();
  expect(screen.queryByTestId('live-camera-photo')).toBeNull();
  await act(() => finish(scanResult));
  expect(useCartStore.getState().lines).toEqual([]);
  expect(screen.queryByTestId('live-camera-cart')).toBeNull();
});

test.each(['tap', 'swipe'])(
  'collapses the cart with a %s and reopens it from the count bubble',
  async (gesture) => {
    jest.spyOn(images, 'createScan').mockResolvedValue(scanResult);
    await renderCamera();
    await shoot();
    await screen.findByText('Coca bàn');

    await act(() => {
      if (gesture === 'tap') {
        fireGestureHandler(getByGestureTestId('sheet-tap'), [{}]);
      } else {
        fireGestureHandler(getByGestureTestId('sheet-pan'), [
          { translationY: 20 },
          { translationY: 150 },
        ]);
      }
    });

    expect(screen.queryByTestId('segmented-cart-list')).toBeNull();
    const bubble = screen.getByRole('button', { name: 'Mở giỏ hàng, 1 món' });
    expect(bubble).toHaveStyle({
      position: 'absolute',
      right: expect.any(Number),
    });
    expect(screen.getByTestId('live-cart-count')).toHaveTextContent('1');
    await fireEvent.press(bubble);
    expect(screen.getByTestId('segmented-cart-list')).toBeOnTheScreen();
    expect(screen.queryByTestId('live-cart-bubble')).toBeNull();
  },
);

test('confirming a pending suggestion clears review and keeps the row in place', async () => {
  const cola = { ...scanResult.detections[0]!, match: 'ambiguous' as const };
  const water = {
    ...cola,
    id: 'detection-water',
    bbox: [500, 110, 250, 300],
    candidates: [
      { ...cola.candidates[0]!, product_id: 'water', name: 'Nước bàn' },
    ],
  };
  jest
    .spyOn(images, 'createScan')
    .mockResolvedValueOnce({ ...scanResult, detections: [cola, water] })
    .mockResolvedValueOnce({
      ...scanResult,
      id: 'next-scan',
      detections: [{ ...water, id: 'next-water' }],
    });
  const onFeedbackEdit = jest.fn();
  await renderCamera({ onFeedbackEdit });
  await fireEvent(screen.getByTestId('live-camera-finder'), 'layout', {
    nativeEvent: { layout: { width: 360, height: 480 } },
  });
  await shoot();

  expect(
    await screen.findByRole('button', { name: '? 1 · Coca bàn · 12.000đ' }),
  ).toBeVisible();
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
  const resolvedSegment = screen.getByRole('button', {
    name: '1 · Trà bàn · 15.000đ',
  });
  expect(
    within(resolvedSegment).getByTestId('camera-segmentation-highlight'),
  ).toHaveStyle({
    borderStyle: 'solid',
  });
  const settledRow = screen.getByRole('button', { name: 'Chọn Trà bàn' });
  expect(within(settledRow).queryByText('Kiểm tra')).toBeNull();
  expect(
    screen.getAllByRole('button', { name: /^Chọn (Trà bàn|ảnh Nước bàn)/ }),
  ).toEqual([
    settledRow,
    screen.getByRole('button', { name: 'Chọn ảnh Nước bàn, cần kiểm tra' }),
  ]);
  expect(onFeedbackEdit).toHaveBeenCalledWith(
    expect.objectContaining({
      type: 'tap_add',
      scanId: 'scan-live',
      detectionId: 'detection-live',
      selectedProductId: 'tea',
    }),
  );

  await fireEvent.press(screen.getByRole('button', { name: 'Đổi Trà bàn' }));
  await fireEvent.press(
    screen.getByRole('button', { name: 'Đổi sang Coca bàn, 12.000đ' }),
  );
  await fireEvent.press(screen.getByRole('button', { name: 'Hoàn tác' }));
  const restoredSegment = screen.getByRole('button', {
    name: '1 · Trà bàn · 15.000đ',
  });
  expect(
    within(restoredSegment).getByTestId('camera-segmentation-highlight'),
  ).toHaveStyle({
    borderStyle: 'solid',
  });

  await retake();
  await shoot();
  const nextPending = await screen.findByRole('button', {
    name: 'Chọn ảnh Nước bàn, cần kiểm tra',
  });
  expect(
    screen.getAllByRole('button', { name: /^Chọn (Trà bàn|ảnh Nước bàn)/ }),
  ).toEqual([
    nextPending,
    screen.getByRole('button', { name: 'Chọn Trà bàn' }),
  ]);
});

test('swapping a billed ambiguous detection clears review until undo restores it, without reordering rows', async () => {
  const cola = { ...scanResult.detections[0]!, match: 'ambiguous' as const };
  const water = {
    ...cola,
    id: 'detection-water',
    bbox: [500, 110, 250, 300],
    candidates: [
      { ...cola.candidates[0]!, product_id: 'water', name: 'Nước bàn' },
    ],
  };
  jest
    .spyOn(images, 'createScan')
    .mockResolvedValue({ ...scanResult, detections: [cola, water] });
  const resolve = liveScanDetections.resolveLiveDetections;
  // Exercise already-billed ambiguous lines while preserving the original match status in the UI.
  jest
    .spyOn(liveScanDetections, 'resolveLiveDetections')
    .mockImplementationOnce((scene, visible, acceptMatches, unnamed) => {
      const billable = {
        ...scene.scan,
        detections: scene.scan.detections.map((detection) => ({
          ...detection,
          match: 'matched' as const,
        })),
      };
      const result = resolve(
        { ...scene, scan: billable },
        visible,
        acceptMatches,
        unnamed,
      );
      return { ...result, scene: { ...result.scene, scan: scene.scan } };
    });
  await renderCamera();
  await fireEvent(screen.getByTestId('live-camera-finder'), 'layout', {
    nativeEvent: { layout: { width: 360, height: 480 } },
  });
  await shoot();

  const outline = (name: string) =>
    within(screen.getByRole('button', { name })).getByTestId(
      'camera-segmentation-outline-detection-live',
    );
  const reviewSegment = '? 1 · Coca bàn · 12.000đ';
  await screen.findByRole('button', { name: reviewSegment });
  expect(outline(reviewSegment)).toHaveStyle({ borderStyle: 'dashed' });
  const reviewRow = 'Chọn Coca bàn, cần kiểm tra';
  expect(
    within(screen.getByRole('button', { name: reviewRow })).getByText(
      'Kiểm tra',
    ),
  ).toBeVisible();

  await fireEvent.press(
    screen.getByRole('button', { name: 'Đổi sang Trà bàn, 15.000đ' }),
  );
  expect(outline('1 · Trà bàn · 15.000đ')).toHaveStyle({
    borderStyle: 'solid',
  });
  const settledRow = screen.getByRole('button', { name: 'Chọn Trà bàn' });
  expect(within(settledRow).queryByText('Kiểm tra')).toBeNull();
  expect(
    screen.getAllByRole('button', { name: /^Chọn (Trà bàn|Nước bàn)/ }),
  ).toEqual([
    settledRow,
    screen.getByRole('button', { name: 'Chọn Nước bàn, cần kiểm tra' }),
  ]);

  await fireEvent.press(screen.getByRole('button', { name: 'Hoàn tác' }));
  expect(outline(reviewSegment)).toHaveStyle({ borderStyle: 'dashed' });
  expect(
    within(screen.getByRole('button', { name: reviewRow })).getByText(
      'Kiểm tra',
    ),
  ).toBeVisible();
});

test('shows multiple identified items without asking for a count or speaking', async () => {
  const cola = scanResult.detections[0]!;
  const tea = {
    ...cola,
    id: 'detection-tea',
    candidates: [cola.candidates[1]!],
  };
  jest.spyOn(images, 'createScan').mockResolvedValue({
    ...scanResult,
    detections: [cola, tea],
  });
  const speak = jest.spyOn(speech, 'speakVietnamese');
  await renderCamera();
  await shoot();

  expect(await screen.findByText('Trà bàn')).toBeOnTheScreen();
  expect(screen.getByText('Coca bàn')).toBeOnTheScreen();
  expect(screen.queryByText('Có bao nhiêu sản phẩm trên bàn?')).toBeNull();
  expect(speak).not.toHaveBeenCalled();
  expect(speechMock.module.start).not.toHaveBeenCalled();
});

test('applies a spoken count correction to the captured cart', async () => {
  const cola = scanResult.detections[0]!;
  const tea = {
    ...cola,
    id: 'detection-tea',
    candidates: [cola.candidates[1]!],
  };
  jest.spyOn(images, 'createScan').mockResolvedValue({
    ...scanResult,
    detections: [cola, tea],
  });
  const mockFetch = createMockFetch();
  setApiTransport(async (input, init) => {
    const request = new Request(input, init);
    if (new URL(request.url).pathname === '/v1/assistant/chat') {
      return Response.json({
        live_card: { kind: 'ask_count', prompt: 'Bạn muốn giữ bao nhiêu món?' },
      });
    }
    return mockFetch(request);
  });
  const speak = jest
    .spyOn(speech, 'speakVietnamese')
    .mockImplementation(() => {});
  const onFeedbackEdit = jest.fn();
  await renderCamera({ onFeedbackEdit });
  await shoot();
  await screen.findByText('Trà bàn');

  const enableMic = () =>
    fireEvent.press(screen.getByRole('button', { name: 'Bật mic' }));
  await enableMic();
  await act(() => speechMock.emitResult('Có một món nhận nhầm', true));
  await screen.findByText('Bạn muốn giữ bao nhiêu món?');
  await act(() => {
    speechMock.emitEnd();
    speak.mock.calls[0]?.[1]?.();
  });
  await enableMic();
  await act(() => speechMock.emitResult('một món', true));

  expect(screen.queryByText('Trà bàn')).toBeNull();
  expect(
    useCartStore.getState().lines.map(({ productId }) => productId),
  ).toEqual(['cola']);
  expect(onFeedbackEdit).toHaveBeenCalledWith(
    expect.objectContaining({
      type: 'remove_fp',
      detectionId: 'detection-tea',
      source: 'voice_glm',
    }),
  );
});

test('highlights the list from the camera and the camera from the list, then adds a SAM miss with feedback', async () => {
  mockCanDetect = false;
  jest.spyOn(console, 'info').mockImplementation(() => {});
  const cola = scanResult.detections[0]!;
  const tea = {
    ...cola,
    id: 'detection-tea',
    bbox: [500, 110, 250, 300],
    candidates: [cola.candidates[1]!],
  };
  jest
    .spyOn(images, 'createScan')
    .mockResolvedValue({ ...scanResult, detections: [cola, tea] });
  const segment = jest.fn();
  const feedback = jest.fn();
  const mockFetch = createMockFetch();
  setApiTransport(async (input, init) => {
    const request = new Request(input, init);
    const { pathname } = new URL(request.url);
    if (pathname === '/v1/segment/points' && request.method === 'POST') {
      segment(await request.json());
      return Response.json({
        bbox: [820, 700, 180, 200],
        score: 0.91,
        area: 1000,
        mask: { width: 1080, height: 1440, png_base64: 'AA==' },
        cutout_image_id: 'cutout',
        timings: { encode: 1, decode: 1, total: 2 },
      });
    }
    if (pathname === '/v1/recognition/scans/scan-live/feedback') {
      feedback(await request.json());
      return Response.json({}, { status: 201 });
    }
    return mockFetch(request);
  });

  await renderCamera();
  await fireEvent(screen.getByTestId('live-camera-finder'), 'layout', {
    nativeEvent: { layout: { width: 360, height: 480 } },
  });
  await fireEvent.press(screen.getByRole('button', { name: 'Chụp để quét' }));
  await screen.findByText('Trà bàn');
  await fireEvent.press(screen.getByRole('button', { name: 'Chọn Coca bàn' }));
  expect(screen.getByTestId('camera-segmentation-detection-live')).toHaveProp(
    'accessibilityState',
    expect.objectContaining({ selected: true }),
  );

  await fireEvent.press(
    screen.getByTestId('camera-segmentation-detection-tea'),
  );
  expect(
    screen.getByRole('button', { name: 'Chọn Trà bàn', selected: true }),
  ).toBeOnTheScreen();
  expect(
    screen.getByRole('button', { name: 'Chọn Coca bàn', selected: false }),
  ).toBeOnTheScreen();

  await fireEvent.press(screen.getByTestId('camera-segmentation-overlay'), {
    nativeEvent: { locationX: 300, locationY: 250 },
  });
  expect(
    await screen.findByTestId('camera-segmentation-sam-mask'),
  ).toBeOnTheScreen();
  expect(segment).toHaveBeenCalledWith({
    image_id: 'image-live',
    points: [{ x: 900, y: 750, label: 1 }],
  });
  const pendingRow = screen.getByRole('button', {
    name: 'Chọn ảnh Sản phẩm, cần kiểm tra',
    selected: true,
  });
  expect(within(pendingRow).getByText('3')).toBeVisible();
  expect(within(pendingRow).getByText('Kiểm tra')).toBeVisible();
  expect(
    screen.getByRole('button', { name: '? 3 · Sản phẩm · Chưa có giá' }),
  ).toBeVisible();
  await fireEvent.press(screen.getByRole('button', { name: 'Chọn sản phẩm' }));
  await fireEvent.press(
    await screen.findByTestId(`voice-search-${PRODUCT_IDS.pepsi}`),
  );
  expect(useCartStore.getState().lines).toContainEqual(
    expect.objectContaining({ productId: PRODUCT_IDS.pepsi, qty: 1 }),
  );
  await waitFor(() =>
    expect(feedback).toHaveBeenCalledWith(
      expect.objectContaining({
        op: 'add_missed',
        bbox: [820, 700, 180, 200],
        to_product_id: PRODUCT_IDS.pepsi,
      }),
    ),
  );
});

test('double tapping an identified mask removes its cart item and emits remove_fp', async () => {
  mockCanDetect = false;
  const detection = scanResult.detections[0]!;
  const withMask = {
    ...detection,
    mask: { width: 1080, height: 1440, png_base64: 'AA==' },
  };
  jest
    .spyOn(images, 'createScan')
    .mockResolvedValue({ ...scanResult, detections: [withMask] });
  const onFeedbackEdit = jest.fn();
  await renderCamera({ onFeedbackEdit });
  await fireEvent(screen.getByTestId('live-camera-finder'), 'layout', {
    nativeEvent: { layout: { width: 360, height: 480 } },
  });
  await fireEvent.press(screen.getByRole('button', { name: 'Chụp để quét' }));
  await waitFor(() => expect(useCartStore.getState().lines).toHaveLength(1));
  const mask = screen.getByTestId(`camera-segmentation-${detection.id}`);
  await fireEvent.press(mask, {
    nativeEvent: { locationX: 10, locationY: 10 },
  });
  await fireEvent.press(mask, {
    nativeEvent: { locationX: 10, locationY: 10 },
  });
  await waitFor(() => expect(useCartStore.getState().lines).toHaveLength(0));
  expect(
    screen.queryByTestId(`camera-segmentation-${detection.id}`),
  ).toBeNull();
  expect(onFeedbackEdit).toHaveBeenCalledWith(
    expect.objectContaining({
      type: 'remove_fp',
      detectionId: detection.id,
      source: 'camera_tap',
    }),
  );
});

test('removing a cart row shows an undo toast; undo restores it and sends undo feedback', async () => {
  mockCanDetect = false;
  jest.spyOn(images, 'createScan').mockResolvedValue(scanResult);
  const onFeedbackEdit = jest.fn();
  await renderCamera({ onFeedbackEdit });
  await fireEvent(screen.getByTestId('live-camera-finder'), 'layout', {
    nativeEvent: { layout: { width: 360, height: 480 } },
  });
  await fireEvent.press(screen.getByRole('button', { name: 'Chụp để quét' }));
  await waitFor(() => expect(useCartStore.getState().lines).toHaveLength(1));
  const name = useCartStore.getState().lines[0]!.name;
  await fireEvent.press(screen.getByRole('button', { name: `Xóa ${name}` }));
  expect(useCartStore.getState().lines).toHaveLength(0);
  await fireEvent.press(screen.getByRole('button', { name: 'Hoàn tác' }));
  expect(useCartStore.getState().lines).toHaveLength(1);
  expect(onFeedbackEdit).toHaveBeenCalledWith(
    expect.objectContaining({ type: 'remove_fp' }),
  );
  expect(onFeedbackEdit).toHaveBeenCalledWith(
    expect.objectContaining({ type: 'undo' }),
  );
});

async function openSwapSearch() {
  mockCanDetect = false;
  jest.spyOn(images, 'createScan').mockResolvedValue(scanResult);
  const onFeedbackEdit = jest.fn();
  await renderCamera({ onFeedbackEdit });
  await fireEvent(screen.getByTestId('live-camera-finder'), 'layout', {
    nativeEvent: { layout: { width: 360, height: 480 } },
  });
  await fireEvent.press(screen.getByRole('button', { name: 'Chụp để quét' }));
  await waitFor(() => expect(useCartStore.getState().lines).toHaveLength(1));
  const name = useCartStore.getState().lines[0]!.name;
  await fireEvent.press(screen.getByRole('button', { name: `Đổi ${name}` }));
  await fireEvent.press(
    screen.getByRole('button', { name: 'Tìm sản phẩm khác' }),
  );
  return onFeedbackEdit;
}

test('swap search has a barcode fallback that swaps in the scanned product', async () => {
  await api.patchProduct(PRODUCT_IDS.pepsi, { barcode: '4006381333931' });
  const onFeedbackEdit = await openSwapSearch();
  await fireEvent.press(screen.getByRole('button', { name: 'Quét mã vạch' }));
  const { onBarcodeScanned } = mockPreview.mock.lastCall![0];
  await act(async () => {
    await onBarcodeScanned({ data: '4006381333931', type: 'ean13' });
  });
  await waitFor(() =>
    expect(useCartStore.getState().lines).toContainEqual(
      expect.objectContaining({ productId: PRODUCT_IDS.pepsi }),
    ),
  );
  expect(onFeedbackEdit).toHaveBeenCalledWith(
    expect.objectContaining({
      type: 'swap',
      selectedProductId: PRODUCT_IDS.pepsi,
    }),
  );
});

test('swap search offers a voice fallback button when voice is available', async () => {
  await openSwapSearch();
  expect(screen.getByTestId('swap-barcode')).toBeOnTheScreen();
  expect(screen.getByTestId('swap-voice')).toBeOnTheScreen();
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

test('the bottom-left mic only sends intentional speech with the still and current cart', async () => {
  uploadPartsAsBlobs();
  jest.spyOn(images, 'createScan').mockResolvedValue(scanResult);
  const messages = jest.fn();
  const mockFetch = createMockFetch();
  const speak = jest.spyOn(speech, 'speakVietnamese');
  setApiTransport(async (input, init) => {
    const request = new Request(input, init);
    if (new URL(request.url).pathname === '/v1/assistant/chat') {
      messages(await request.json());
      return Response.json({ reply: 'Có Coca.' });
    }
    return mockFetch(request);
  });
  await renderCamera();
  await shoot();
  await screen.findByText('Coca bàn');
  await fireEvent.press(
    screen.getByRole('button', { name: /tăng.*Coca bàn/i }),
  );
  const mic = () => screen.getByTestId('live-camera-mic');
  expect(mic()).toHaveStyle({ position: 'absolute', left: expect.any(Number) });
  expect(mic()).toHaveProp(
    'accessibilityState',
    expect.objectContaining({ selected: false }),
  );
  expect(speechMock.module.start).not.toHaveBeenCalled();
  await act(() => speechMock.emitResult('lời nói ngoài phiên', true));
  expect(messages).not.toHaveBeenCalled();

  await fireEvent.press(mic());
  await act(() => speechMock.emitStart());
  expect(mic()).toHaveProp(
    'accessibilityState',
    expect.objectContaining({ selected: true }),
  );
  await fireEvent.press(mic());
  expect(mic()).toHaveProp(
    'accessibilityState',
    expect.objectContaining({ selected: false }),
  );
  expect(speechMock.module.abort).toHaveBeenCalledTimes(1);
  await act(() => speechMock.emitEnd());

  await fireEvent.press(mic());
  await act(() => speechMock.emitStart());
  await act(() => speechMock.emitResult('Đổi số lượng Coca', true));
  await waitFor(() =>
    expect(messages).toHaveBeenCalledWith(
      expect.objectContaining({
        content: expect.stringContaining('Đổi số lượng Coca'),
        scan_id: 'scan-live',
        detection_count: 1,
      }),
    ),
  );
  expect(messages.mock.calls[0]![0].content).toContain('"Coca bàn","qty":2');
  expect(await screen.findByText('Có Coca.')).toBeOnTheScreen();
  expect(mic()).toHaveProp(
    'accessibilityState',
    expect.objectContaining({ selected: false }),
  );
  await act(() => {
    speechMock.emitEnd();
    speak.mock.calls.at(-1)?.[1]?.();
  });
  expect(speechMock.module.start).toHaveBeenCalledTimes(2);
});

test('shows an idle edge-to-edge camera without a cart dock or live boxes', async () => {
  mockParams = { live: '0' };
  const scan = jest.spyOn(images, 'createScan');
  await renderCamera();
  expect(screen.getByTestId('live-camera-finder')).toHaveStyle({
    position: 'absolute',
    top: 0,
    bottom: 0,
  });
  expect(screen.getByText('Sẵn sàng quét')).toBeOnTheScreen();
  expect(screen.queryByTestId('live-camera-cart')).toBeNull();
  expect(screen.queryByTestId('live-object-box')).toBeNull();
  expect(
    screen.getByRole('button', { name: 'Bật mic', selected: false }),
  ).toBeDisabled();
  expect(mockPreview).toHaveBeenLastCalledWith(
    expect.objectContaining({ objectDetection: false }),
  );
  expect(mockTakePicture).not.toHaveBeenCalled();
  expect(scan).not.toHaveBeenCalled();
  expect(screen.getByRole('button', { name: 'Chụp để quét' })).toBeEnabled();
});

test('uses the preview swipe to open inventory without a visible shortcut', async () => {
  await renderCamera();
  const previewPan = getByGestureTestId('live-camera-inventory-pan');
  fireGestureHandler(previewPan, [
    { translationY: -10 },
    { translationY: -20, velocityY: -50 },
  ]);
  fireGestureHandler(previewPan, [
    { state: State.BEGAN },
    { state: State.ACTIVE, translationY: -90, velocityY: -100 },
    { state: State.CANCELLED, translationY: -90, velocityY: -100 },
  ]);
  expect(mockPush).not.toHaveBeenCalled();
  fireGestureHandler(previewPan, [
    { translationY: -20 },
    { translationY: -90, velocityY: -100 },
  ]);
  expect(mockPush).toHaveBeenCalledWith('/inventory');
});

test('Retake clears completed scan overlays and enables another still without native detection', async () => {
  mockCanDetect = false;
  const scan = jest.spyOn(images, 'createScan').mockResolvedValue(scanResult);
  const info = jest.spyOn(console, 'info').mockImplementation(() => {});
  await renderCamera();
  await fireEvent(screen.getByTestId('live-camera-finder'), 'layout', {
    nativeEvent: { layout: { width: 360, height: 480 } },
  });
  await shoot();
  await screen.findByText('Coca bàn');
  expect(
    screen.getByTestId('camera-segmentation-detection-live'),
  ).toBeOnTheScreen();
  await retake();
  expect(screen.queryByTestId('live-camera-photo')).toBeNull();
  expect(screen.queryByTestId('camera-segmentation-detection-live')).toBeNull();
  expect(screen.queryByTestId('live-camera-cart')).toBeNull();
  expect(screen.getByTestId('live-camera-preview')).toBeOnTheScreen();
  await shoot();
  await screen.findByText('Coca bàn');
  expect(mockTakePicture).toHaveBeenCalledTimes(2);
  expect(scan).toHaveBeenCalledTimes(2);
  expect(info).toHaveBeenCalledWith(
    'scan.tap_to_result',
    expect.objectContaining({ ok: true }),
  );
});

test('a still scan cannot update the cart after the camera blurs', async () => {
  mockCanDetect = false;
  let finish!: (scan: Scan) => void;
  const scan = jest.spyOn(images, 'createScan').mockImplementation(
    () =>
      new Promise((resolve) => {
        finish = resolve;
      }),
  );
  await renderCamera();
  await fireEvent.press(screen.getByRole('button', { name: 'Chụp để quét' }));
  await waitFor(() => expect(scan).toHaveBeenCalledTimes(1));
  await act(() => {
    mockFocused = false;
    mockFocusListeners.forEach((listener) => listener());
  });
  await act(() => finish(scanResult));
  expect(useCartStore.getState().lines).toEqual([]);
});

test('a swapped cart line stays linked to detections from a later scan', async () => {
  mockCanDetect = false;
  jest.spyOn(console, 'info').mockImplementation(() => {});
  jest
    .spyOn(images, 'createScan')
    .mockResolvedValueOnce(scanResult)
    .mockResolvedValueOnce({
      ...scanResult,
      id: 'second-scan',
      detections: [{ ...scanResult.detections[0]!, id: 'new-detection' }],
    });
  await renderCamera();
  await fireEvent(screen.getByTestId('live-camera-finder'), 'layout', {
    nativeEvent: { layout: { width: 360, height: 480 } },
  });
  await shoot();
  await waitFor(() => expect(useCartStore.getState().lines[0]?.qty).toBe(1));
  await retake();
  await shoot();
  await waitFor(() => expect(useCartStore.getState().lines[0]?.qty).toBe(2));

  await fireEvent.press(screen.getByRole('button', { name: 'Đổi Coca bàn' }));
  await fireEvent.press(
    screen.getByRole('button', { name: 'Đổi sang Trà bàn, 15.000đ' }),
  );
  await fireEvent.press(
    screen.getByTestId('camera-segmentation-new-detection'),
  );
  expect(
    screen.getByRole('button', { name: 'Chọn Trà bàn', selected: true }),
  ).toBeOnTheScreen();
});

async function scanTwiceRemovingFirst() {
  mockCanDetect = false;
  jest.spyOn(console, 'info').mockImplementation(() => {});
  const second = scanResult.detections[0]!;
  jest
    .spyOn(images, 'createScan')
    .mockResolvedValueOnce(scanResult)
    .mockResolvedValueOnce({
      ...scanResult,
      id: 'second-scan',
      detections: [
        {
          ...second,
          id: 'det-b',
          candidates: [{ ...second.candidates[1]!, similarity: 0.95 }],
        },
      ],
    });
  const onFeedbackEdit = jest.fn();
  await renderCamera({ onFeedbackEdit });
  await fireEvent(screen.getByTestId('live-camera-finder'), 'layout', {
    nativeEvent: { layout: { width: 360, height: 480 } },
  });
  await shoot();
  await waitFor(() => expect(useCartStore.getState().lines).toHaveLength(1));
  await fireEvent.press(screen.getByRole('button', { name: 'Xóa Coca bàn' }));
  return onFeedbackEdit;
}

test('undo targets the server event id of the specific remove_fp', async () => {
  const onFeedbackEdit = await scanTwiceRemovingFirst();
  await fireEvent.press(screen.getByRole('button', { name: 'Hoàn tác' }));
  await waitFor(() =>
    expect(onFeedbackEdit).toHaveBeenCalledWith(
      expect.objectContaining({ type: 'undo', targetEventId: 'evt-remove' }),
    ),
  );
});

test('undo re-inserts only the removed line and keeps lines added since', async () => {
  await scanTwiceRemovingFirst();
  await retake();
  await shoot();
  await waitFor(() =>
    expect(useCartStore.getState().lines.map((l) => l.name)).toEqual([
      'Trà bàn',
    ]),
  );
  await fireEvent.press(screen.getByRole('button', { name: 'Hoàn tác' }));
  const names = useCartStore.getState().lines.map((l) => l.name);
  expect(names).toEqual(expect.arrayContaining(['Coca bàn', 'Trà bàn']));
  expect(names).toHaveLength(2);
});

test('closing the swap search resets barcode swap mode', async () => {
  await openSwapSearch();
  await fireEvent.press(screen.getByRole('button', { name: 'Quét mã vạch' }));
  expect(
    screen.getByRole('button', { name: 'Quét mã vạch', selected: true }),
  ).toBeOnTheScreen();
  await fireEvent.press(screen.getByRole('button', { name: 'Hủy' }));
  await fireEvent.press(screen.getByRole('button', { name: 'Đổi Coca bàn' }));
  await fireEvent.press(
    screen.getByRole('button', { name: 'Tìm sản phẩm khác' }),
  );
  expect(
    screen.getByRole('button', { name: 'Quét mã vạch' }),
  ).toBeOnTheScreen();
});
