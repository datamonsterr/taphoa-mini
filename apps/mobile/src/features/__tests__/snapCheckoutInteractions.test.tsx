import { act, fireEvent, screen, waitFor } from '@testing-library/react-native';

import { setAnalyticsClient } from '@/lib/analyticsBridge';
import { setApiTransport } from '@/lib/api/client';
import { useCartStore } from '@/stores/cart';
import {
  createMockFetch,
  getMockDb,
  PRODUCT_IDS,
  setMockScenario,
  type MockScenario,
} from '@/test/mock';
import { posthog, resetPostHog } from '@/test/posthog';
import { createTestQueryClient, renderWithProviders } from '@/test/render';

import { CameraScreen } from '../camera/CameraScreen';
import type { ObjectDetectionProps } from '../camera/NativeLivePreview';
import { uploadPartsAsBlobs } from '../camera/testing';
import * as videoFlags from '../camera/videoEnroll/flags';
import { useCheckoutInteractions } from '../checkout/interactions';
import { PayScreen } from '../pay/PayScreen';

const mockPush = jest.fn();
const mockTakePicture = jest
  .fn()
  .mockResolvedValue({ uri: 'file:///live.jpg', width: 1080, height: 1440 });
const mockGranted = { granted: true, canAskAgain: true };

jest.mock('expo-router', () => {
  const router = {
    push: (...args: unknown[]) => mockPush(...args),
    canDismiss: () => false,
    replace: jest.fn(),
  };
  return {
    useRouter: () => router,
    useIsFocused: () => true,
    useLocalSearchParams: () => ({}),
  };
});

jest.mock('expo-camera', () => ({
  useCameraPermissions: () => [mockGranted, jest.fn()],
}));

/* eslint-disable @typescript-eslint/no-require-imports -- Jest factories load React lazily. */
jest.mock('../camera/LivePreview', () => {
  const { useEffect, useImperativeHandle } = require('react');
  return {
    useNativeCameraEnabled: () => true,
    isNativeObjectDetectorAvailable: () => true,
    LivePreview: ({
      cameraRef,
      onReadyChange,
    }: {
      cameraRef: React.Ref<unknown>;
      onReadyChange: (ready: boolean) => void;
    } & ObjectDetectionProps) => {
      useImperativeHandle(cameraRef, () => ({
        takePictureAsync: mockTakePicture,
      }));
      useEffect(() => onReadyChange(true), [onReadyChange]);
      return null;
    },
  };
});
/* eslint-enable @typescript-eslint/no-require-imports */

async function renderCamera() {
  const queryClient = createTestQueryClient();
  const rendered = await renderWithProviders(<CameraScreen />, queryClient);
  await waitFor(() => expect(queryClient.isFetching()).toBe(0));
  return rendered;
}

const shoot = () =>
  fireEvent.press(screen.getByRole('button', { name: 'Chụp để quét' }));
const retake = () =>
  fireEvent.press(screen.getByRole('button', { name: 'Chụp lại' }));

describe('checkout interaction counts', () => {
  const events = () =>
    posthog.capture.mock.calls.filter(
      ([name]) => name === 'checkout.interactions',
    );
  const press = (name: string | RegExp) =>
    fireEvent.press(screen.getByRole('button', { name }));
  const cola = 'Coca-Cola lon 330ml';
  const pepsi = 'Pepsi lon 330ml';

  beforeEach(() => {
    jest.clearAllMocks();
    resetPostHog();
    setAnalyticsClient({
      ...posthog,
      getSessionId: () => 'checkout-test-session',
    });
    useCheckoutInteractions.getState().reset();
    uploadPartsAsBlobs();
  });

  afterEach(() => {
    setAnalyticsClient(null);
    useCheckoutInteractions.getState().reset();
    jest.restoreAllMocks();
  });

  async function captureBasket(scenario: MockScenario, ready: RegExp | string) {
    setMockScenario(scenario);
    const camera = await renderCamera();
    await fireEvent(screen.getByTestId('live-camera-finder'), 'layout', {
      nativeEvent: { layout: { width: 360, height: 480 } },
    });
    await shoot();
    await screen.findByRole('button', { name: ready });
    return camera;
  }

  async function payAndConfirm(
    camera: Awaited<ReturnType<typeof renderCamera>>,
    expected: Record<string, number>,
    method: 'transfer' | 'cash' = 'transfer',
  ) {
    await press(/^Thanh toán,/);
    expect(mockPush.mock.calls).toEqual([['/pay']]);
    await camera.unmount();
    const payScreen = await renderWithProviders(<PayScreen />);
    if (method === 'cash') {
      const cash = screen.getByRole('radio', { name: 'Tiền mặt' });
      await fireEvent.press(cash);
      await fireEvent.press(cash);
    }
    const existingSales = getMockDb().sales.length;
    expect(events()).toEqual([]);
    await press('Đã nhận tiền');
    expect(await screen.findByLabelText('Đã nhận tiền xong')).toBeOnTheScreen();
    await waitFor(() => {
      expect(getMockDb().sales).toHaveLength(existingSales + 1);
    });
    expect(useCartStore.getState().lines).toEqual([]);
    expect(events()).toEqual([
      [
        'checkout.interactions',
        expect.objectContaining({
          captures: 1,
          pays: 1,
          uncertain_items: 0,
          pay_method: method,
          ...expected,
        }),
      ],
    ]);
    await payScreen.unmount();
  }

  test('capture, pay, and confirm emit exactly two interactions', async () => {
    const camera = await captureBasket('match', `Chọn ${cola}`);
    await payAndConfirm(camera, { interactions: 2, items: 1 });
  });

  test('choosing an already-open uncertain chip emits three interactions', async () => {
    const camera = await captureBasket('ambiguous', /^Thêm Pepsi lon 330ml,/);
    await press(/^Thêm Pepsi lon 330ml,/);
    await payAndConfirm(camera, {
      interactions: 3,
      items: 1,
      chip_replaces: 1,
    });
  });

  test('tapping a confident segment and choosing its chip emits four interactions', async () => {
    const camera = await captureBasket('match', /^1 · Coca-Cola lon 330ml ·/);
    await press(/^1 · Coca-Cola lon 330ml ·/);
    await press(/^Đổi sang Pepsi lon 330ml,/);
    expect(useCartStore.getState().lines[0]?.name).toBe(pepsi);
    await payAndConfirm(camera, {
      interactions: 4,
      items: 1,
      segment_taps: 1,
      chip_replaces: 1,
    });
  });

  test('an empty tap posts a point prompt and choosing the missed product emits four interactions', async () => {
    const segment = jest.fn();
    const mockFetch = createMockFetch();
    setApiTransport(async (input, init) => {
      const request = new Request(input, init);
      if (
        request.method === 'POST' &&
        new URL(request.url).pathname === '/v1/segment/points'
      ) {
        segment(await request.clone().json());
      }
      return mockFetch(request);
    });
    const camera = await captureBasket('match', `Chọn ${cola}`);
    await fireEvent.press(screen.getByTestId('camera-segmentation-overlay'), {
      nativeEvent: { locationX: 300, locationY: 430 },
    });
    const choose = await screen.findByRole('button', { name: 'Chọn sản phẩm' });
    const [scan] = [...getMockDb().scans.values()];
    expect(segment).toHaveBeenCalledTimes(1);
    expect(segment).toHaveBeenCalledWith({
      image_id: scan?.image.id,
      points: [{ x: 900, y: 1290, label: 1 }],
    });
    await fireEvent.press(choose);
    await fireEvent.press(
      await screen.findByTestId(`voice-search-${PRODUCT_IDS.pepsi}`),
    );
    expect(useCartStore.getState().lines).toHaveLength(2);
    await payAndConfirm(camera, {
      interactions: 4,
      items: 2,
      add_missed: 1,
      chip_replaces: 1,
    });
  });

  test('dismissing a false positive with × emits three interactions', async () => {
    const camera = await captureBasket('mixed', `Bỏ qua ${cola}`);
    await press(`Bỏ qua ${cola}`);
    expect(screen.queryByRole('button', { name: `Bỏ qua ${cola}` })).toBeNull();
    await payAndConfirm(camera, { interactions: 3, items: 1, removes: 1 });
  });

  test('removing the last cart row and undoing it preserves the four-interaction basket', async () => {
    const camera = await captureBasket('match', `Chọn ${cola}`);
    await press(`Xóa ${cola}`);
    expect(useCartStore.getState().lines).toEqual([]);
    await press('Hoàn tác');
    expect(useCartStore.getState().lines).toHaveLength(1);
    await payAndConfirm(camera, {
      interactions: 4,
      items: 1,
      removes: 1,
      undos: 1,
    });
  });

  test('one quantity change emits three interactions', async () => {
    const camera = await captureBasket('match', `Chọn ${cola}`);
    await press(/tăng.*Coca-Cola/i);
    await payAndConfirm(camera, { interactions: 3, items: 2, qty_changes: 1 });
  });

  test('changing payment method emits three interactions', async () => {
    const camera = await captureBasket('match', `Chọn ${cola}`);
    await payAndConfirm(
      camera,
      { interactions: 3, items: 1, method_changes: 1 },
      'cash',
    );
  });

  test.each([
    ['row', `Chọn ${cola}`, 'row_taps'],
    ['segment', /^1 · Coca-Cola lon 330ml ·/, 'segment_taps'],
  ] as const)(
    'a %s tap reveals the segment ×, and Undo restores the segment and item',
    async (_target, label, interaction) => {
      const camera = await captureBasket('match', label);
      await press(label);
      await press(`Bỏ ${cola}`);
      expect(useCartStore.getState().lines).toEqual([]);
      await press('Hoàn tác');
      expect(
        screen.getByRole('button', { name: /^1 · Coca-Cola lon 330ml ·/ }),
      ).toBeVisible();
      await payAndConfirm(camera, {
        interactions: 5,
        items: 1,
        [interaction]: 1,
        removes: 1,
        undos: 1,
      });
    },
  );

  test('payment preserves the number of open review items when it clears the scene', async () => {
    const camera = await captureBasket('mixed', `Bỏ qua ${cola}`);
    await payAndConfirm(camera, {
      interactions: 2,
      items: 1,
      uncertain_items: 1,
    });
  });

  test('clearing an unpaid cart discards its count and starts a new basket', async () => {
    const camera = await captureBasket('match', `Chọn ${cola}`);
    await press(`Chọn ${cola}`);
    await act(() => useCartStore.getState().clear());
    expect(events()).toEqual([]);
    await retake();
    await shoot();
    await screen.findByRole('button', { name: /^Thanh toán,/ });
    await payAndConfirm(camera, { interactions: 2, items: 1, row_taps: 0 });
  });

  test('retaking an uncertain-only result keeps the first capture in the basket', async () => {
    const camera = await captureBasket('ambiguous', /^Thêm Pepsi lon 330ml,/);
    expect(useCartStore.getState().lines).toEqual([]);
    await retake();
    setMockScenario('match');
    await shoot();
    await screen.findByRole('button', { name: /^Thanh toán,/ });
    await payAndConfirm(camera, { interactions: 3, captures: 2, items: 1 });
  });

  test('removing the last item cancels only after the Undo window expires', async () => {
    const camera = await captureBasket('match', `Chọn ${cola}`);
    await press(`Xóa ${cola}`);
    expect(useCheckoutInteractions.getState().counts).toEqual({
      capture: 1,
      remove: 1,
    });
    // Real timers on purpose: jest.useFakeTimers() leaks into later tests and hangs the file.
    await waitFor(
      () => expect(useCheckoutInteractions.getState().startedAt).toBeNull(),
      { timeout: 7000 },
    );
    expect(events()).toEqual([]);
    await camera.unmount();
  }, 20000);

  test('leaving the camera with an empty basket discards its remaining Undo', async () => {
    const camera = await captureBasket('match', `Chọn ${cola}`);
    await press(`Xóa ${cola}`);
    expect(screen.getByRole('button', { name: 'Hoàn tác' })).toBeVisible();
    await camera.unmount();
    expect(useCheckoutInteractions.getState().startedAt).toBeNull();
    expect(events()).toEqual([]);
  });

  test('a standalone video sweep counts once and is canceled when the camera exits', async () => {
    jest.spyOn(videoFlags, 'isVideoEnrollEnabled').mockReturnValue(true);
    const camera = await renderCamera();
    const shutter = screen.getByRole('button', { name: 'Chụp để quét' });
    await fireEvent(shutter, 'longPress');
    await fireEvent(shutter, 'pressOut');
    expect(useCheckoutInteractions.getState().counts).toEqual({ capture: 1 });
    await camera.unmount();
    expect(useCheckoutInteractions.getState().startedAt).toBeNull();
    expect(events()).toEqual([]);
  });
});
