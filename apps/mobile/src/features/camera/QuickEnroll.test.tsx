import { act, fireEvent, screen, waitFor } from '@testing-library/react-native';

import { useRef, useState } from 'react';
import { Alert, Button, Text } from 'react-native';

import { setApiTransport, useUploadImage } from '@/lib/api';
import { createMockFetch, resetMockDb } from '@/test/mock';
import { renderWithProviders } from '@/test/render';

import type { PictureTaker } from './capture';
import { QuickEnrollLayer } from './QuickEnrollLayer';
import {
  initialQuickEnroll,
  selectCanAdd,
  selectCanCapture,
  selectCurrent,
  selectReferences,
  useQuickEnrollStore,
} from './quickEnroll';
import { uploadPartsAsBlobs } from './testing';
import { useQuickCapture } from './useQuickCapture';

jest.mock('expo-router', () => ({
  useRouter: () => ({ push: jest.fn() }),
  useLocalSearchParams: () => ({}),
  useIsFocused: () => true,
}));

beforeEach(() => {
  resetMockDb();
  setApiTransport(createMockFetch());
  useQuickEnrollStore.setState(initialQuickEnroll);
  uploadPartsAsBlobs();
});
afterEach(() => jest.restoreAllMocks());

function Enrollment() {
  const store = useQuickEnrollStore();
  const current = selectCurrent(store);
  const [sheetOpen, setSheetOpen] = useState(false);
  const [addingAngle, setAddingAngle] = useState(false);
  const [notice, setNotice] = useState('');
  const cameraRef = useRef<PictureTaker>({
    takePictureAsync: async () => ({
      uri: 'file:///shot.jpg',
      width: 1080,
      height: 1440,
    }),
  });
  const { mutateAsync: uploadImage } = useUploadImage();
  const { captureQuickPhoto, cancelCapture, segmentCurrent } = useQuickCapture({
    cameraRef,
    canEnroll: true,
    cameraReady: true,
    focused: true,
    reset: () => {},
    uploadImage,
  });
  return (
    <>
      <Button
        title="Chụp"
        disabled={!selectCanCapture(store)}
        onPress={() => void captureQuickPhoto()}
      />
      {selectCanAdd(store) && !sheetOpen ? (
        <Button title="Thêm sản phẩm" onPress={() => setSheetOpen(true)} />
      ) : null}
      <Text>{notice}</Text>
      <QuickEnrollLayer
        currentShot={current}
        acceptedCount={
          store.shots.filter((shot) => shot.status === 'accepted').length
        }
        sheetOpen={sheetOpen}
        addingAngle={addingAngle}
        onTap={(point) => {
          store.dispatch({ type: 'addPoint', point });
          void segmentCurrent();
        }}
        onUndo={() => {
          store.dispatch({ type: 'undoPoint' });
          void segmentCurrent();
        }}
        onRetake={() => {
          cancelCapture();
          store.dispatch({ type: 'retake' });
          void captureQuickPhoto();
        }}
        onNext={() => {
          store.dispatch({ type: 'accept' });
          setAddingAngle(false);
        }}
        onCloseSheet={() => setSheetOpen(false)}
        onAddPhoto={() => {
          setAddingAngle(true);
          void captureQuickPhoto();
        }}
        onCreated={(product) => {
          setNotice(`Đã thêm ${product.name}`);
          setSheetOpen(false);
        }}
      />
    </>
  );
}

async function start() {
  useQuickEnrollStore.getState().dispatch({ type: 'toggle' });
  await renderWithProviders(<Enrollment />);
}
async function takeAngle(capturePhoto = true) {
  if (capturePhoto)
    await fireEvent.press(screen.getByRole('button', { name: 'Chụp' }));
  const canvas = await screen.findByTestId('point-overlay-canvas');
  await waitFor(() => expect(canvas).toBeEnabled());
  await fireEvent(canvas, 'layout', {
    nativeEvent: { layout: { width: 400, height: 800 } },
  });
  await fireEvent.press(canvas, {
    nativeEvent: { locationX: 200, locationY: 400 },
  });
  await screen.findByTestId('point-overlay-mask');
  await fireEvent.press(screen.getByLabelText('Tiếp'));
}

it('unlocks Add at three accepted angles and saves their references', async () => {
  const requests: { body: unknown; status: string | undefined }[] = [];
  const mockFetch = createMockFetch();
  setApiTransport(async (input, init) => {
    const request = input instanceof Request ? input : new Request(input, init);
    const body =
      request.method === 'POST' &&
      new URL(request.url).pathname === '/v1/products'
        ? await request.clone().json()
        : undefined;
    const response = await mockFetch(request);
    if (body)
      requests.push({
        body,
        status: (await response.clone().json()).index_status,
      });
    return response;
  });
  await start();
  await takeAngle();
  await takeAngle();
  expect(screen.queryByTestId('quick-enroll-add')).toBeNull();
  await takeAngle();
  const references = selectReferences(useQuickEnrollStore.getState());
  await fireEvent.press(screen.getByRole('button', { name: 'Thêm sản phẩm' }));
  expect(screen.getByTestId('quick-enroll-sheet')).toBeOnTheScreen();
  expect(
    screen.getByRole('header', { name: 'Thêm hàng nhanh' }),
  ).toBeOnTheScreen();
  await fireEvent.changeText(
    screen.getByLabelText('Tên (không bắt buộc)'),
    'Sữa mới',
  );
  await fireEvent.press(screen.getByRole('button', { name: '2' }));
  await fireEvent.press(screen.getByRole('button', { name: '000' }));
  await fireEvent.press(screen.getByLabelText('Lưu sản phẩm'));
  await screen.findByText('Đã thêm Sữa mới');
  expect(requests).toEqual([
    {
      body: expect.objectContaining({
        name: 'Sữa mới',
        price: 2000,
        references,
      }),
      status: 'pending',
    },
  ]);
  expect(references).toHaveLength(3);
  expect(useQuickEnrollStore.getState().active).toBe(false);
});

it('keeps metadata while adding a fourth angle and allows removal down to a disabled save', async () => {
  await start();
  for (let i = 0; i < 3; i++) await takeAngle();
  await fireEvent.press(screen.getByRole('button', { name: 'Thêm sản phẩm' }));
  await fireEvent.changeText(
    screen.getByLabelText('Tên (không bắt buộc)'),
    'Bánh',
  );
  await fireEvent.press(screen.getByRole('button', { name: '5' }));
  await fireEvent.press(screen.getByLabelText('Thêm ảnh góc khác'));
  expect(screen.queryByTestId('quick-enroll-sheet')).toBeNull();
  await takeAngle(false);
  expect(screen.getByTestId('quick-enroll-sheet')).toBeOnTheScreen();
  expect(screen.getByLabelText('4 trên 15 ảnh')).toHaveTextContent('4/15');
  expect(screen.getByLabelText('Tên (không bắt buộc)')).toHaveDisplayValue(
    'Bánh',
  );
  expect(screen.getByLabelText('Giá bán')).toHaveTextContent('5đ');
  await fireEvent.press(screen.getByLabelText('Xóa ảnh 4'));
  expect(screen.getByLabelText('Lưu sản phẩm')).toBeEnabled();
  await fireEvent.press(screen.getByLabelText('Xóa ảnh 3'));
  expect(screen.getByLabelText('Lưu sản phẩm')).toBeDisabled();
});

it('retakes a shot and ignores its unfinished segment response', async () => {
  const mockFetch = createMockFetch();
  let release!: () => void;
  const responseGate = new Promise<void>((resolve) => {
    release = resolve;
  });
  setApiTransport(async (input, init) => {
    const request = input instanceof Request ? input : new Request(input, init);
    const response = await mockFetch(request);
    if (new URL(request.url).pathname === '/v1/segment/points')
      await responseGate;
    return response;
  });
  await start();
  await fireEvent.press(screen.getByRole('button', { name: 'Chụp' }));
  const canvas = await screen.findByTestId('point-overlay-canvas');
  await waitFor(() => expect(canvas).toBeEnabled());
  await fireEvent(canvas, 'layout', {
    nativeEvent: { layout: { width: 400, height: 800 } },
  });
  await fireEvent.press(canvas, {
    nativeEvent: { locationX: 200, locationY: 400 },
  });
  await screen.findByText('Đang tách...');
  const previous = useQuickEnrollStore.getState().currentId;
  await fireEvent.press(screen.getByLabelText('Chụp lại'));
  await waitFor(() =>
    expect(useQuickEnrollStore.getState().currentId).toBeDefined(),
  );
  expect(useQuickEnrollStore.getState().currentId).not.toBe(previous);
  await act(() => release());
  expect(screen.queryByTestId('point-overlay-mask')).toBeNull();
});

it('shows a loading overlay and disables taps until the upload has an image id', async () => {
  const mockFetch = createMockFetch();
  let release!: () => void;
  const uploadGate = new Promise<void>((resolve) => {
    release = resolve;
  });
  setApiTransport(async (input, init) => {
    const request = input instanceof Request ? input : new Request(input, init);
    if (
      request.method === 'POST' &&
      new URL(request.url).pathname === '/v1/images'
    )
      await uploadGate;
    return mockFetch(request);
  });
  await start();
  await fireEvent.press(screen.getByRole('button', { name: 'Chụp' }));
  const canvas = await screen.findByTestId('point-overlay-canvas');
  expect(canvas).toBeDisabled();
  expect(screen.getByText('Đang tải ảnh...')).toBeOnTheScreen();
  await fireEvent.press(canvas, {
    nativeEvent: { locationX: 200, locationY: 400 },
  });
  expect(useQuickEnrollStore.getState().shots[0]?.points).toEqual([]);
  release();
  await waitFor(() => expect(canvas).toBeEnabled());
});

it('resegments after undo and ignores stale point responses and failures', async () => {
  const mockFetch = createMockFetch();
  const prompts: {
    points: unknown[];
    resolve: () => void;
    reject: () => void;
  }[] = [];
  setApiTransport(async (input, init) => {
    const request = input instanceof Request ? input : new Request(input, init);
    if (new URL(request.url).pathname !== '/v1/segment/points')
      return mockFetch(request);
    const body = await request.clone().json();
    const response = await mockFetch(request);
    await new Promise<void>((resolve, reject) =>
      prompts.push({
        points: body.points,
        resolve,
        reject: () => reject(new Error('old request failed')),
      }),
    );
    return response;
  });
  await start();
  await fireEvent.press(screen.getByRole('button', { name: 'Chụp' }));
  const canvas = await screen.findByTestId('point-overlay-canvas');
  await waitFor(() => expect(canvas).toBeEnabled());
  await fireEvent(canvas, 'layout', {
    nativeEvent: { layout: { width: 400, height: 800 } },
  });
  const tap = (x: number) =>
    fireEvent.press(canvas, { nativeEvent: { locationX: x, locationY: 400 } });
  await tap(200);
  await waitFor(() => expect(prompts).toHaveLength(1));
  await tap(220);
  await waitFor(() => expect(prompts).toHaveLength(2));
  prompts[0]!.resolve();
  expect(screen.queryByTestId('point-overlay-mask')).toBeNull();
  await fireEvent.press(screen.getByLabelText('Hoàn tác điểm'));
  await waitFor(() => expect(prompts).toHaveLength(3));
  expect(prompts.map((p) => p.points.length)).toEqual([1, 2, 1]);
  prompts[1]!.reject();
  prompts[2]!.resolve();
  await screen.findByTestId('point-overlay-mask');
  expect(screen.queryByText('old request failed')).toBeNull();
  await fireEvent.press(screen.getByLabelText('Hoàn tác điểm'));
  expect(screen.queryByTestId('point-overlay-mask')).toBeNull();
  expect(screen.getByLabelText('Tiếp')).toBeDisabled();
  expect(prompts).toHaveLength(3);
});

it('allows retrying segmentation after a failure', async () => {
  const mockFetch = createMockFetch();
  let fail = true;
  setApiTransport(async (input, init) => {
    const request = input instanceof Request ? input : new Request(input, init);
    if (new URL(request.url).pathname === '/v1/segment/points' && fail) {
      fail = false;
      throw new Error('Chưa tách được ảnh');
    }
    return mockFetch(request);
  });
  await start();
  await fireEvent.press(screen.getByRole('button', { name: 'Chụp' }));
  const canvas = await screen.findByTestId('point-overlay-canvas');
  await waitFor(() => expect(canvas).toBeEnabled());
  await fireEvent(canvas, 'layout', {
    nativeEvent: { layout: { width: 400, height: 800 } },
  });
  await fireEvent.press(canvas, {
    nativeEvent: { locationX: 200, locationY: 400 },
  });
  await screen.findByText('Chưa tách được ảnh');
  expect(screen.getByLabelText('Tiếp')).toBeDisabled();
  await fireEvent.press(canvas, {
    nativeEvent: { locationX: 210, locationY: 400 },
  });
  await screen.findByTestId('point-overlay-mask');
  expect(screen.getByLabelText('Tiếp')).toBeEnabled();
});

it('hides the camera tile at fifteen accepted angles', async () => {
  await start();
  for (let i = 0; i < 3; i++) await takeAngle();
  await fireEvent.press(screen.getByRole('button', { name: 'Thêm sản phẩm' }));
  for (let i = 3; i < 15; i++) {
    await fireEvent.press(screen.getByLabelText('Thêm ảnh góc khác'));
    await takeAngle(false);
  }
  expect(screen.getByLabelText('15 trên 15 ảnh')).toHaveTextContent('15/15');
  expect(screen.queryByLabelText('Thêm ảnh góc khác')).toBeNull();
});

it('retries a suspected duplicate with force_new and the same references and id', async () => {
  const alert = jest.spyOn(Alert, 'alert');
  const mockFetch = createMockFetch();
  const bodies: Record<string, unknown>[] = [];
  setApiTransport(async (input, init) => {
    const request = input instanceof Request ? input : new Request(input, init);
    if (
      request.method === 'POST' &&
      new URL(request.url).pathname === '/v1/products'
    ) {
      bodies.push(await request.clone().json());
      if (bodies.length === 1)
        return new Response(
          JSON.stringify({
            error: 'Duplicate suspected',
            code: 'duplicate_suspected',
            details: {
              candidates: [
                {
                  product_id: 'existing',
                  name: 'Sữa',
                  price: 2000,
                  similarity: 0.99,
                },
              ],
            },
          }),
          { status: 409, headers: { 'content-type': 'application/json' } },
        );
    }
    return mockFetch(request);
  });
  await start();
  for (let i = 0; i < 3; i++) await takeAngle();
  await fireEvent.press(screen.getByRole('button', { name: 'Thêm sản phẩm' }));
  await fireEvent.changeText(
    screen.getByLabelText('Tên (không bắt buộc)'),
    'Sữa khác',
  );
  await fireEvent.press(screen.getByRole('button', { name: '2' }));
  await fireEvent.press(screen.getByLabelText('Lưu sản phẩm'));
  await waitFor(() =>
    expect(alert).toHaveBeenCalledWith(
      'Giống "Sữa"?',
      expect.any(String),
      expect.any(Array),
    ),
  );
  const retry = alert.mock.calls[0]![2]!.find(
    (button) => button.text === 'Vẫn tạo món mới',
  );
  await act(async () => {
    retry!.onPress!();
  });
  await screen.findByText('Đã thêm Sữa khác');
  expect(bodies).toHaveLength(2);
  expect(bodies[0]).toMatchObject({ force_new: false });
  expect(bodies[1]).toEqual({ ...bodies[0], force_new: true });
});

it('updates the gallery count when removing an angle', async () => {
  await start();
  await takeAngle();
  await takeAngle();
  await takeAngle();
  await fireEvent.press(screen.getByRole('button', { name: 'Thêm sản phẩm' }));
  expect(screen.getByTestId('quick-enroll-sheet')).toBeOnTheScreen();
  expect(
    screen.getByRole('header', { name: 'Thêm hàng nhanh' }),
  ).toBeOnTheScreen();
  await fireEvent.press(screen.getByLabelText('Xóa ảnh 3'));
  expect(screen.getByLabelText('2 trên 15 ảnh')).toHaveTextContent('2/15');
});
