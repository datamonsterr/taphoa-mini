import { onlineManager } from '@tanstack/react-query';
import { act, fireEvent, screen, waitFor } from '@testing-library/react-native';
import {
  getRecordingPermissionsAsync,
  requestRecordingPermissionsAsync,
} from 'expo-audio';
import { createElement as mockCreateElement } from 'react';

import { setApiTransport } from '@/lib/api';
import * as downsize from '@/lib/api/downsize';
import * as multipart from '@/lib/api/multipart';
import { audioMock } from '@/test/audio';
import { createMockFetch, resetMockDb } from '@/test/mock';
import { useSettingsStore } from '@/stores/settings';
import { createTestQueryClient, renderWithProviders } from '@/test/render';

import * as voiceApi from '../voice/api';
import { CameraScreen } from './CameraScreen';
import * as capture from './capture';
import { OneTripVoice } from './OneTripVoice';
import { initialQuickEnroll, useQuickEnrollStore } from './quickEnroll';
import { uploadClipsAsBlobs } from '../voice/testing';
import { uploadPartsAsBlobs } from './testing';
import {
  VIDEO_SEARCH_LIMIT_MS,
  type CameraVideoFrame,
} from './videoEnroll/useVideoKeyframes';

jest.mock('./oneTrip', () => ({
  ...jest.requireActual('./oneTrip'),
  ONE_TRIP_GAP_MS: 0,
}));

let mockParams: Record<string, string> = {};
jest.mock('expo-router', () => ({
  useRouter: () => ({ push: jest.fn() }),
  useLocalSearchParams: () => mockParams,
  useIsFocused: () => true,
}));

let mockNative = false;
let mockDetector = false;
let mockOnVideoFrame: ((frame: CameraVideoFrame) => void) | undefined;
jest.mock('./LivePreview', () => {
  const actual =
    jest.requireActual<typeof import('./LivePreview')>('./LivePreview');
  return {
    ...actual,
    useNativeCameraEnabled: () => mockNative,
    isNativeObjectDetectorAvailable: () => mockDetector,
    LivePreview: (props: React.ComponentProps<typeof actual.LivePreview>) => {
      mockOnVideoFrame = props.onVideoFrame;
      return mockCreateElement(actual.LivePreview, props);
    },
  };
});

type Call = { method: string; path: string; body?: unknown };
let calls: Call[] = [];

beforeEach(() => {
  audioMock.reset();
  resetMockDb();
  calls = [];
  const mockFetch = createMockFetch();
  setApiTransport(async (input, init) => {
    const request = input instanceof Request ? input : new Request(input, init);
    const path = new URL(request.url).pathname;
    const json =
      request.method === 'POST' &&
      (path === '/v1/products' || path === '/v1/segment/points');
    calls.push({
      method: request.method,
      path,
      body: json ? await request.clone().json() : undefined,
    });
    return mockFetch(request);
  });
  useQuickEnrollStore.setState(initialQuickEnroll);
  uploadPartsAsBlobs();
  uploadClipsAsBlobs();
  mockParams = { one_trip: '1', fixture: 'product-name-price.m4a' };
  mockNative = false;
  mockDetector = false;
  mockOnVideoFrame = undefined;
});
const originalFlags = {
  EXPO_PUBLIC_NATIVE_CAMERA: process.env.EXPO_PUBLIC_NATIVE_CAMERA,
  EXPO_PUBLIC_ONE_TRIP_ENROLL: process.env.EXPO_PUBLIC_ONE_TRIP_ENROLL,
  EXPO_PUBLIC_VIDEO_ENROLL: process.env.EXPO_PUBLIC_VIDEO_ENROLL,
};
afterEach(() => {
  jest.restoreAllMocks();
  for (const [flag, original] of Object.entries(originalFlags)) {
    if (original === undefined) delete process.env[flag];
    else process.env[flag] = original;
  }
});

const posts = (path: string) =>
  calls.filter((c) => c.method === 'POST' && c.path === path);

async function startOneTrip(queryClient = createTestQueryClient()) {
  const camera = await renderWithProviders(<CameraScreen />, queryClient);
  await fireEvent.press(screen.getByLabelText('Thêm vào kho với giá'));
  await fireEvent.press(screen.getByRole('button', { name: 'Chụp' }));
  return camera;
}

it('one shutter press takes three angles, segments each at the centre and opens the sheet', async () => {
  await startOneTrip();
  await screen.findByTestId('quick-enroll-sheet');
  await waitFor(() =>
    expect(
      screen.getByRole('header', { name: 'Thêm hàng nhanh · 3/3' }),
    ).toBeOnTheScreen(),
  );
  expect(posts('/v1/images')).toHaveLength(3);
  const segments = posts('/v1/segment/points');
  expect(segments).toHaveLength(3);
  for (const { body } of segments) {
    const { points } = body as {
      points: { x: number; y: number; label: number }[];
    };
    expect(points).toHaveLength(1);
    expect(points[0]!.label).toBe(1);
  }
  // No point prompt: the seller never taps the photo.
  expect(screen.queryByTestId('point-overlay-canvas')).toBeNull();
});

it('voice fills name and price; save sends three references and logs the enrollment time', async () => {
  const info = jest.spyOn(console, 'info').mockImplementation(() => {});
  await startOneTrip();
  await screen.findByRole('header', { name: 'Thêm hàng nhanh · 3/3' });
  await fireEvent.press(screen.getByRole('button', { name: 'Nói tên và giá' }));
  await waitFor(() =>
    expect(screen.getByLabelText('Tên (không bắt buộc)')).toHaveDisplayValue(
      'Mì hảo hảo',
    ),
  );
  expect(screen.getByLabelText('Giá bán')).toHaveTextContent('5.000đ');
  await fireEvent.press(screen.getByLabelText('Lưu sản phẩm'));
  await screen.findByText('Đã thêm Mì hảo hảo');
  const [created] = posts('/v1/products');
  expect(created!.body).toMatchObject({
    name: 'Mì hảo hảo',
    price: 5000,
    references: expect.any(Array),
  });
  expect((created!.body as { references: unknown[] }).references).toHaveLength(
    3,
  );
  expect(info).toHaveBeenCalledWith(
    'enroll.one_trip_completed',
    expect.objectContaining({
      duration_ms: expect.any(Number),
      shot_count: 3,
      voice_used: true,
    }),
  );
});

it('typing still works without voice', async () => {
  const info = jest.spyOn(console, 'info').mockImplementation(() => {});
  await startOneTrip();
  await screen.findByRole('header', { name: 'Thêm hàng nhanh · 3/3' });
  await fireEvent.changeText(
    screen.getByLabelText('Tên (không bắt buộc)'),
    'Kẹo',
  );
  await fireEvent.press(screen.getByRole('button', { name: '2' }));
  await fireEvent.press(screen.getByRole('button', { name: '000' }));
  await fireEvent.press(screen.getByLabelText('Lưu sản phẩm'));
  await screen.findByText('Đã thêm Kẹo');
  expect(info).toHaveBeenCalledWith(
    'enroll.one_trip_completed',
    expect.objectContaining({ shot_count: 3, voice_used: false }),
  );
});

it('without the flag the shutter keeps the point-prompt flow', async () => {
  mockParams = {};
  await startOneTrip();
  await screen.findByTestId('point-overlay-canvas');
  expect(posts('/v1/images')).toHaveLength(1);
  expect(screen.queryByTestId('quick-enroll-sheet')).toBeNull();
});

it('a clip with no speech keeps the form empty and says to type', async () => {
  mockParams = { one_trip: '1', fixture: 'no-speech.m4a' };
  await startOneTrip();
  await screen.findByRole('header', { name: 'Thêm hàng nhanh · 3/3' });
  await fireEvent.press(screen.getByRole('button', { name: 'Nói tên và giá' }));
  expect(
    await screen.findByText('Chưa nghe rõ. Nói lại hoặc gõ tay.'),
  ).toBeOnTheScreen();
  expect(screen.getByLabelText('Tên (không bắt buộc)')).toHaveDisplayValue('');
});

it('the one-trip sheet starts recording when microphone permission was granted', async () => {
  mockParams = { one_trip: '1' };
  audioMock.setPermission('granted');
  audioMock.setNextUri('file:///cache/product-name-price.m4a');
  const now = jest.spyOn(Date, 'now').mockReturnValue(1000);
  await startOneTrip();
  expect(await screen.findByRole('button', { name: 'Xong' })).toBeOnTheScreen();
  expect(audioMock.recorder.record).toHaveBeenCalledTimes(1);
  expect(requestRecordingPermissionsAsync).not.toHaveBeenCalled();

  await act(async () => audioMock.setMetering(-15));
  now.mockReturnValue(2300);
  await waitFor(() =>
    expect(screen.getByLabelText('Giá bán')).toHaveTextContent('5.000đ'),
  );
  expect(
    screen.getByRole('button', { name: 'Nói tên và giá' }),
  ).toBeOnTheScreen();
  expect(audioMock.recorder.record).toHaveBeenCalledTimes(1);
  await screen.findByRole('header', { name: 'Thêm hàng nhanh · 3/3' });
  await fireEvent.press(screen.getByLabelText('Lưu sản phẩm'));
  await screen.findByText('Đã thêm Mì hảo hảo');
});

function deferTranscript() {
  const reply =
    deferred<Awaited<ReturnType<typeof voiceApi.uploadUtterance>>>();
  const upload = jest
    .spyOn(voiceApi, 'uploadUtterance')
    .mockReturnValueOnce(reply.promise);
  return {
    upload,
    respond: (transcript: string) =>
      act(async () =>
        reply.resolve({
          id: 'test-utterance',
          mode: 'transcribe',
          transcript,
          language: 'vi',
          intent: 'none',
          model: 'mock/voice',
          latency_ms: 800,
          created_at: '2026-12-03T00:00:00.000Z',
        }),
      ),
  };
}

it.each([
  { typedName: '', transcript: 'mì hảo hảo năm nghìn', name: 'Mì hảo hảo' },
  { typedName: 'Tên đã gõ', transcript: 'mì hảo hảo', name: 'Tên đã gõ' },
])(
  'preserves the open draft while applying a late transcript ($typedName)',
  async ({ typedName, transcript, name }) => {
    mockParams = { one_trip: '1' };
    audioMock.setPermission('granted');
    const now = jest.spyOn(Date, 'now').mockReturnValue(1000);
    const voice = deferTranscript();
    await startOneTrip();
    const stop = await screen.findByRole('button', { name: 'Xong' });
    now.mockReturnValue(2300);
    await fireEvent.press(stop);
    await waitFor(() => expect(voice.upload).toHaveBeenCalledTimes(1));

    if (typedName)
      await fireEvent.changeText(
        screen.getByLabelText('Tên (không bắt buộc)'),
        typedName,
      );
    await fireEvent.press(screen.getByRole('button', { name: '3' }));
    await fireEvent.press(screen.getByRole('button', { name: '000' }));
    const barcode = screen.getByLabelText('Mã vạch (không bắt buộc)');
    await fireEvent(barcode, 'focus');
    await fireEvent.changeText(barcode, '8934567890123');
    await voice.respond(transcript);

    expect(screen.getByLabelText('Tên (không bắt buộc)')).toHaveDisplayValue(
      name,
    );
    expect(screen.getByLabelText('Giá bán')).toHaveTextContent('3.000đ');
    expect(screen.getByLabelText('Mã vạch (không bắt buộc)')).toBe(barcode);
    expect(barcode).toHaveDisplayValue('8934567890123');
    await screen.findByRole('header', { name: 'Thêm hàng nhanh · 3/3' });
    await fireEvent.press(screen.getByLabelText('Lưu sản phẩm'));
    await screen.findByText(`Đã thêm ${name}`);
    expect(posts('/v1/products')[0]!.body).toMatchObject({
      name,
      price: 3000,
      barcode: '8934567890123',
    });
  },
);

it('keeps the existing spoken price when the next transcript has no price', async () => {
  await startOneTrip();
  await screen.findByRole('header', { name: 'Thêm hàng nhanh · 3/3' });
  const first = deferTranscript();
  await fireEvent.press(screen.getByRole('button', { name: 'Nói tên và giá' }));
  await first.respond('mì hảo hảo năm nghìn');
  expect(screen.getByLabelText('Giá bán')).toHaveTextContent('5.000đ');
  const second = deferTranscript();
  await fireEvent.press(screen.getByRole('button', { name: 'Nói tên và giá' }));
  await second.respond('kẹo gừng');
  expect(screen.getByLabelText('Tên (không bắt buộc)')).toHaveDisplayValue(
    'Kẹo gừng',
  );
  expect(screen.getByLabelText('Giá bán')).toHaveTextContent('5.000đ');
});

it.each(['recording', 'transcribing'] as const)(
  'drops a voice attempt that was %s when adding another angle',
  async (phase) => {
    mockParams = { one_trip: '1' };
    audioMock.setPermission('granted');
    const now = jest.spyOn(Date, 'now').mockReturnValue(1000);
    const voice = deferTranscript();
    await startOneTrip();
    const stop = await screen.findByRole('button', { name: 'Xong' });
    await screen.findByRole('header', { name: 'Thêm hàng nhanh · 3/3' });
    now.mockReturnValue(2300);
    if (phase === 'transcribing') {
      await fireEvent.press(stop);
      await waitFor(() => expect(voice.upload).toHaveBeenCalledTimes(1));
    }
    await fireEvent.press(screen.getByLabelText('Thêm ảnh góc khác'));
    expect(screen.queryByTestId('quick-enroll-sheet')).toBeNull();
    expect(audioMock.recorder.stop).toHaveBeenCalledTimes(1);
    await voice.respond('mì hảo hảo năm nghìn');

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
    await screen.findByRole('header', { name: 'Thêm hàng nhanh · 4/3' });
    expect(screen.getByLabelText('Tên (không bắt buộc)')).toHaveDisplayValue(
      '',
    );
    expect(screen.getByLabelText('Giá bán')).toHaveTextContent('0đ');
    expect(voice.upload).toHaveBeenCalledTimes(phase === 'recording' ? 0 : 1);
  },
);

it('ignores a transcript that arrives after the voice prompt unmounts', async () => {
  const pending = deferTranscript();
  const onResult = jest.fn();
  const voice = await renderWithProviders(
    <OneTripVoice fixture="product-name-price.m4a" onResult={onResult} />,
  );
  await fireEvent.press(screen.getByRole('button', { name: 'Nói tên và giá' }));
  await waitFor(() => expect(pending.upload).toHaveBeenCalledTimes(1));
  await voice.unmount();
  await pending.respond('mì hảo hảo năm nghìn');
  expect(onResult).not.toHaveBeenCalled();
});

it('the one-trip sheet waits for a tap before requesting microphone permission', async () => {
  mockParams = { one_trip: '1' };
  await startOneTrip();
  await waitFor(() =>
    expect(getRecordingPermissionsAsync).toHaveBeenCalledTimes(1),
  );
  expect(requestRecordingPermissionsAsync).not.toHaveBeenCalled();
  expect(audioMock.recorder.record).not.toHaveBeenCalled();

  await fireEvent.press(screen.getByRole('button', { name: 'Nói tên và giá' }));
  expect(await screen.findByRole('button', { name: 'Xong' })).toBeOnTheScreen();
  expect(requestRecordingPermissionsAsync).toHaveBeenCalledTimes(1);
});

it('keeps fixture recordings manual even with auto-start and granted permission', async () => {
  audioMock.setPermission('granted');
  await renderWithProviders(
    <OneTripVoice
      autoStart
      fixture="product-name-price.m4a"
      onResult={jest.fn()}
    />,
  );
  expect(getRecordingPermissionsAsync).not.toHaveBeenCalled();
  expect(audioMock.recorder.record).not.toHaveBeenCalled();
  expect(
    screen.getByRole('button', { name: 'Nói tên và giá' }),
  ).toBeOnTheScreen();
});

it('ignores granted permission that arrives after the voice prompt unmounts', async () => {
  const check =
    deferred<Awaited<ReturnType<typeof getRecordingPermissionsAsync>>>();
  audioMock.setPermission('granted');
  const granted = await getRecordingPermissionsAsync();
  jest.mocked(getRecordingPermissionsAsync).mockClear();
  jest.mocked(getRecordingPermissionsAsync).mockReturnValueOnce(check.promise);
  const voice = await renderWithProviders(
    <OneTripVoice autoStart onResult={jest.fn()} />,
  );
  expect(getRecordingPermissionsAsync).toHaveBeenCalledTimes(1);
  await voice.unmount();
  await act(async () => check.resolve(granted));
  expect(audioMock.recorder.record).not.toHaveBeenCalled();
  expect(requestRecordingPermissionsAsync).not.toHaveBeenCalled();
});

it('the voice button is 80 dp tall in elder mode', async () => {
  useSettingsStore.setState({ elderMode: true });
  try {
    await startOneTrip();
    const button = await screen.findByRole('button', {
      name: 'Nói tên và giá',
    });
    expect(button).toHaveStyle({ minHeight: 80 });
  } finally {
    useSettingsStore.setState({ elderMode: false });
  }
});

it('cut-outs take turns for the single inference slot and retry when it is busy', async () => {
  const mockFetch = createMockFetch();
  let inFlight = 0;
  let maxInFlight = 0;
  let busyOnce = true;
  setApiTransport(async (input, init) => {
    const request = input instanceof Request ? input : new Request(input, init);
    const path = new URL(request.url).pathname;
    calls.push({ method: request.method, path });
    if (path !== '/v1/segment/points') return mockFetch(request);
    if (busyOnce) {
      busyOnce = false;
      return new Response(
        JSON.stringify({ error: { code: 'busy', message: 'segmenter busy' } }),
        { status: 503, headers: { 'content-type': 'application/json' } },
      );
    }
    inFlight++;
    maxInFlight = Math.max(maxInFlight, inFlight);
    await new Promise((resolve) => setTimeout(resolve, 20));
    try {
      return await mockFetch(request);
    } finally {
      inFlight--;
    }
  });
  await startOneTrip();
  await screen.findByRole('header', { name: 'Thêm hàng nhanh · 3/3' });
  expect(maxInFlight).toBe(1);
  expect(posts('/v1/segment/points')).toHaveLength(4);
});

function enableVideo(native: boolean, detector: boolean) {
  mockNative = native;
  mockDetector = detector;
  process.env.EXPO_PUBLIC_NATIVE_CAMERA = '1';
  process.env.EXPO_PUBLIC_ONE_TRIP_ENROLL = '1';
  process.env.EXPO_PUBLIC_VIDEO_ENROLL = '1';
}

it.each([
  [false, false],
  [true, false],
])(
  'starts the R4 burst immediately when native=%s detector=%s',
  async (native, detector) => {
    enableVideo(native, detector);
    await startOneTrip();
    expect(screen.queryByTestId('video-enroll-overlay')).toBeNull();
    await screen.findByRole('header', { name: 'Thêm hàng nhanh · 3/3' });
    expect(posts('/v1/segment/points')).toHaveLength(3);
  },
);

it('falls back to the R4 burst after a bounded search without a lock', async () => {
  enableVideo(true, true);
  const now = jest.spyOn(performance, 'now').mockReturnValue(0);
  await startOneTrip();
  expect(screen.getByTestId('video-enroll-overlay')).toBeOnTheScreen();
  expect(posts('/v1/images')).toHaveLength(0);
  now.mockReturnValue(VIDEO_SEARCH_LIMIT_MS);
  await screen.findByRole('header', { name: 'Thêm hàng nhanh · 3/3' });
  expect(screen.queryByTestId('video-enroll-overlay')).toBeNull();
  expect(posts('/v1/segment/points')).toHaveLength(3);
});

function deferred<T = void>() {
  let resolve!: (value: T) => void;
  const promise = new Promise<T>((done) => {
    resolve = done;
  });
  return { promise, resolve };
}

it.each(['before uploads', 'after an upload starts'])(
  'discards fallback files and leaves no queued POST when cancelled offline %s',
  async (offlineWhen) => {
    const queryClient = createTestQueryClient();
    const camera = await renderWithProviders(<CameraScreen />, queryClient);
    const discard = jest.spyOn(capture, 'discardProbePhoto');
    const takePhoto = jest.spyOn(capture, 'takePhoto');
    const originals = [0, 1, 2].map((i) => `file:///fallback-${i}.jpg`);
    const previews = originals.map((uri) => uri.replace('fallback', 'preview'));
    for (const uri of originals)
      takePhoto.mockResolvedValueOnce({ uri, width: 1080, height: 1440 });
    const resize = jest
      .spyOn(downsize, 'downsizeForUpload')
      .mockImplementation(async (uri) => ({
        uri: previews[originals.indexOf(uri)]!,
        width: 768,
        height: 1024,
      }));
    const requests: Request[] = [];
    const uploads = originals.map(() => deferred());
    let completedUploads = 0;
    const mockFetch = createMockFetch();
    setApiTransport(async (input, init) => {
      const request =
        input instanceof Request ? input : new Request(input, init);
      const path = new URL(request.url).pathname;
      calls.push({ method: request.method, path });
      if (path === '/v1/images') {
        const index = requests.push(request) - 1;
        await uploads[index]!.promise;
        const response = await mockFetch(request);
        completedUploads++;
        return response;
      }
      return mockFetch(request);
    });
    try {
      if (offlineWhen === 'before uploads')
        await act(() => onlineManager.setOnline(false));
      await fireEvent.press(screen.getByLabelText('Thêm vào kho với giá'));
      await fireEvent.press(screen.getByRole('button', { name: 'Chụp' }));
      await screen.findByTestId('quick-enroll-sheet');
      await waitFor(() => expect(resize).toHaveBeenCalledTimes(3));
      if (offlineWhen === 'after an upload starts') {
        await waitFor(() => expect(requests).toHaveLength(3));
        await act(async () => {
          onlineManager.setOnline(false);
          uploads[0]!.resolve();
        });
        await waitFor(() => expect(completedUploads).toBe(1));
        expect(posts('/v1/segment/points')).toHaveLength(0);
      }
      await camera.unmount();
      const discarded = discard.mock.calls.map(([uri]) => uri);
      const aborted = requests.slice(1).every(({ signal }) => signal.aborted);
      await act(async () => {
        uploads.forEach(({ resolve }) => resolve());
        onlineManager.setOnline(true);
        await queryClient.resumePausedMutations();
      });
      expect(discarded.sort()).toEqual([...originals, ...previews].sort());
      expect(aborted).toBe(true);
      expect(posts('/v1/images')).toHaveLength(
        offlineWhen === 'before uploads' ? 0 : 3,
      );
      expect(posts('/v1/segment/points')).toHaveLength(0);
      expect(useQuickEnrollStore.getState().shots).toEqual([]);
    } finally {
      uploads.forEach(({ resolve }) => resolve());
      onlineManager.setOnline(true);
    }
  },
);

it('discards late native files and keeps the accepted fallback preview on cancellation', async () => {
  const discard = jest.spyOn(capture, 'discardProbePhoto');
  const latePhoto = deferred<Awaited<ReturnType<typeof capture.takePhoto>>>();
  const lateResize =
    deferred<Awaited<ReturnType<typeof downsize.downsizeForUpload>>>();
  const photo = { width: 1080, height: 1440 };
  const preview = { width: 768, height: 1024 };
  jest
    .spyOn(capture, 'takePhoto')
    .mockResolvedValueOnce({ ...photo, uri: 'file:///shot-1.jpg' })
    .mockResolvedValueOnce({ ...photo, uri: 'file:///shot-2.jpg' })
    .mockReturnValueOnce(latePhoto.promise);
  jest
    .spyOn(downsize, 'downsizeForUpload')
    .mockResolvedValueOnce({ ...preview, uri: 'file:///preview-1.jpg' })
    .mockReturnValueOnce(lateResize.promise);
  const camera = await startOneTrip();
  await waitFor(() =>
    expect(useQuickEnrollStore.getState().shots).toHaveLength(1),
  );
  await waitFor(() => expect(capture.takePhoto).toHaveBeenCalledTimes(3));
  await camera.unmount();
  expect(discard.mock.calls).toEqual([
    ['file:///shot-1.jpg'],
    ['file:///shot-2.jpg'],
  ]);
  await act(async () => {
    latePhoto.resolve({ ...photo, uri: 'file:///late-shot.jpg' });
    lateResize.resolve({ ...preview, uri: 'file:///late-preview.jpg' });
  });
  expect(
    discard.mock.calls
      .slice(2)
      .map(([uri]) => uri)
      .sort(),
  ).toEqual(['file:///late-preview.jpg', 'file:///late-shot.jpg']);
  expect(posts('/v1/segment/points')).toHaveLength(1);
  expect(useQuickEnrollStore.getState().shots.map(({ uri }) => uri)).toEqual([
    'file:///preview-1.jpg',
  ]);
});

it('aborts stale segmentation and keeps its slot until the request settles', async () => {
  const cutout = deferred();
  const segments: Request[] = [];
  const mockFetch = createMockFetch();
  setApiTransport(async (input, init) => {
    const request = input instanceof Request ? input : new Request(input, init);
    const path = new URL(request.url).pathname;
    calls.push({ method: request.method, path });
    if (path === '/v1/segment/points' && segments.push(request) === 1)
      await cutout.promise;
    return mockFetch(request);
  });
  await startOneTrip();
  await screen.findByTestId('quick-enroll-sheet');
  await waitFor(() => expect(posts('/v1/images')).toHaveLength(3));
  await waitFor(() => expect(segments).toHaveLength(1));
  await fireEvent.press(screen.getByLabelText('Thêm vào kho với giá'));
  await fireEvent.press(screen.getByLabelText('Thêm vào kho với giá'));
  await fireEvent.press(screen.getByRole('button', { name: 'Chụp' }));
  await waitFor(() => expect(posts('/v1/images')).toHaveLength(6));
  const aborted = segments[0]!.signal.aborted;
  const pendingSegments = segments.length;
  const pendingShots = useQuickEnrollStore.getState().shots;
  await act(async () => cutout.resolve());
  expect(aborted).toBe(true);
  expect(pendingSegments).toBe(1);
  expect(pendingShots).toEqual([]);
  await screen.findByRole('header', { name: 'Thêm hàng nhanh · 3/3' });
  expect(segments).toHaveLength(4);
});

it('keeps the resize limit across cancellation and a second shutter press', async () => {
  const previousResizes = deferred();
  const takePhoto = jest.spyOn(capture, 'takePhoto');
  for (let index = 0; index < 6; index++)
    takePhoto.mockResolvedValueOnce({
      uri: `file:///shot-${index}.jpg`,
      width: 1080,
      height: 1440,
    });
  const resize = jest
    .spyOn(downsize, 'downsizeForUpload')
    .mockImplementation(async (uri) => {
      if (
        [
          'file:///shot-0.jpg',
          'file:///shot-1.jpg',
          'file:///shot-2.jpg',
        ].includes(uri)
      )
        await previousResizes.promise;
      return { uri, width: 768, height: 1024 };
    });
  await startOneTrip();
  await screen.findByTestId('quick-enroll-sheet');
  await fireEvent.press(screen.getByLabelText('Thêm vào kho với giá'));
  await fireEvent.press(screen.getByLabelText('Thêm vào kho với giá'));
  await fireEvent.press(screen.getByRole('button', { name: 'Chụp' }));
  await waitFor(() => expect(takePhoto).toHaveBeenCalledTimes(6));
  const blocked = resize.mock.calls.map(([uri]) => uri);
  await act(async () => previousResizes.resolve());
  await screen.findByRole('header', { name: 'Thêm hàng nhanh · 3/3' });
  expect(blocked).toEqual(['file:///shot-0.jpg', 'file:///shot-1.jpg']);
  expect(resize.mock.calls.slice(2).map(([uri]) => uri)).toEqual([
    'file:///shot-3.jpg',
    'file:///shot-4.jpg',
    'file:///shot-5.jpg',
  ]);
  expect(posts('/v1/images')).toHaveLength(3);
});

it('bounds video resize, overlaps uploads and saves each keyframe in selection order', async () => {
  enableVideo(true, true);
  const now = jest.spyOn(performance, 'now').mockReturnValue(0);
  const info = jest.spyOn(console, 'info').mockImplementation(() => {});
  const captures = Array.from(
    { length: 6 },
    (_, i) => `file:///capture-${i}.jpg`,
  );
  const payloads = captures.map((_, i) => `file:///resized-${i}.jpg`);
  const resized = captures.map(() => deferred());
  const order = [0, 3, 5, 1, 2, 4];
  const takePhoto = jest.spyOn(capture, 'takePhoto');
  for (const uri of captures)
    takePhoto.mockResolvedValueOnce({ uri, width: 1080, height: 1440 });

  let activeResizes = 0;
  let maxResizes = 0;
  const resize = jest
    .spyOn(downsize, 'downsizeForUpload')
    .mockImplementation(async (uri) => {
      const index = captures.indexOf(uri);
      activeResizes++;
      maxResizes = Math.max(maxResizes, activeResizes);
      await resized[index]!.promise;
      activeResizes--;
      return { uri: payloads[index]!, width: 768, height: 1024 };
    });
  jest.mocked(multipart.appendFile).mockRestore();
  jest.spyOn(multipart, 'resolveUpload').mockImplementation(async (file) => {
    if (file instanceof Blob) return file;
    return new Blob([file.uri], { type: file.type });
  });
  const uploads = captures.map(() => deferred());
  const cutouts = captures.map(() => deferred());
  const imageIds = new Map<string, string>();
  const references: {
    image_id: string;
    cutout_image_id: string;
    bbox: number[];
  }[] = [];
  const mockFetch = createMockFetch();
  setApiTransport(async (input, init) => {
    const request = input instanceof Request ? input : new Request(input, init);
    const path = new URL(request.url).pathname;
    const method = request.method;
    if (method !== 'POST') return mockFetch(request);
    if (path === '/v1/images') {
      const form = (await request.clone().formData()) as unknown as {
        get: (field: string) => Blob;
      };
      const payload = await form.get('image').text();
      calls.push({ method, path, body: payload });
      await uploads[payloads.indexOf(payload)]!.promise;
      const response = await mockFetch(request);
      imageIds.set(payload, (await response.clone().json()).id);
      return response;
    }
    const body =
      path === '/v1/products' || path === '/v1/segment/points'
        ? await request.clone().json()
        : undefined;
    const index = posts(path).length;
    calls.push({ method, path, body });
    if (path === '/v1/segment/points') {
      await cutouts[index]!.promise;
      const response = await mockFetch(request);
      const { cutout_image_id, bbox } = await response.clone().json();
      references.push({ image_id: body.image_id, cutout_image_id, bbox });
      return response;
    }
    return mockFetch(request);
  });
  await startOneTrip();

  const frame = async (time: number, angle: number) => {
    now.mockReturnValue(time);
    await act(async () =>
      mockOnVideoFrame!({
        size: { width: 720, height: 1280 },
        detections: [
          {
            trackingId: 1,
            box: { x: 0.42 - angle * 0.025, y: 0.25, width: 0.36, height: 0.4 },
            luma: Array.from(
              { length: 256 },
              (_, i) => 10 + angle * 42 + ((i + Math.floor(i / 16)) % 2) * 20,
            ),
          },
        ],
      }),
    );
  };
  await frame(10, 0);
  await frame(510, 0);
  expect(screen.getByTestId('video-enroll-locked')).toBeOnTheScreen();
  expect(screen.getByRole('progressbar')).toBeOnTheScreen();
  for (let angle = 1; angle < 6; angle++) await frame(510 + angle * 300, angle);
  await screen.findByTestId('quick-enroll-sheet');

  await waitFor(() => expect(resize).toHaveBeenCalledTimes(2));
  expect(resize.mock.calls.map(([uri]) => uri)).toEqual(
    order.slice(0, 2).map((i) => captures[i]),
  );
  // Keep the frontal resize pending as the other slot starts subsequent photos.
  for (const [index, captureIndex] of order.slice(1).entries()) {
    await waitFor(() => expect(resize).toHaveBeenCalledTimes(index + 2));
    await act(async () => resized[captureIndex]!.resolve());
    await waitFor(() => expect(posts('/v1/images')).toHaveLength(index + 1));
  }
  expect(maxResizes).toBe(2);
  await act(async () => resized[0]!.resolve());
  await waitFor(() => expect(posts('/v1/images')).toHaveLength(6));
  expect(posts('/v1/images').map(({ body }) => body)).toEqual([
    ...order.slice(1).map((i) => payloads[i]),
    payloads[0],
  ]);
  expect(imageIds.size).toBe(0);

  // All five later uploads settle while the frontal upload is still pending.
  await act(async () => order.slice(1).forEach((i) => uploads[i]!.resolve()));
  await waitFor(() => expect(imageIds.size).toBe(5));
  expect(posts('/v1/segment/points')).toHaveLength(0);
  await act(async () => uploads[0]!.resolve());
  await waitFor(() => expect(posts('/v1/segment/points')).toHaveLength(1));

  await fireEvent.changeText(
    screen.getByLabelText('Tên (không bắt buộc)'),
    'Kẹo gừng',
  );
  await fireEvent.press(screen.getByRole('button', { name: '5' }));
  await fireEvent.press(screen.getByRole('button', { name: '000' }));
  await fireEvent.changeText(
    screen.getByLabelText('Mã vạch (không bắt buộc)'),
    '8934567890123',
  );
  expect(screen.getByLabelText('Thêm ảnh góc khác')).toBeDisabled();
  for (const [index, cutout] of cutouts.entries()) {
    await waitFor(() =>
      expect(posts('/v1/segment/points')).toHaveLength(index + 1),
    );
    expect(useQuickEnrollStore.getState().shots.map(({ uri }) => uri)).toEqual(
      order.slice(0, index).map((i) => payloads[i]),
    );
    if (index === 3) {
      await screen.findByRole('header', { name: 'Thêm hàng nhanh · 3/3' });
      expect(screen.getByLabelText('Lưu sản phẩm')).toBeDisabled();
      await fireEvent.press(screen.getByLabelText('Lưu sản phẩm'));
      expect(posts('/v1/products')).toHaveLength(0);
    }
    await act(async () => cutout.resolve());
  }
  await screen.findByRole('header', { name: 'Thêm hàng nhanh · 6/3' });
  const segments = posts('/v1/segment/points').map(
    ({ body }) =>
      body as {
        image_id: string;
        points: { x: number; y: number; label: number }[];
      },
  );
  expect(segments).toEqual(
    [442, 398, 370, 427, 413, 384].map((x, index) => ({
      image_id: imageIds.get(payloads[order[index]!]!),
      points: [{ x, y: 461, label: 1 }],
    })),
  );

  expect(screen.getByLabelText('Tên (không bắt buộc)')).toHaveDisplayValue(
    'Kẹo gừng',
  );
  expect(screen.getByLabelText('Mã vạch (không bắt buộc)')).toHaveDisplayValue(
    '8934567890123',
  );
  now.mockReturnValue(6_300);
  await fireEvent.press(screen.getByLabelText('Lưu sản phẩm'));
  await screen.findByText('Đã thêm Kẹo gừng');
  expect(posts('/v1/products')[0]!.body).toMatchObject({
    name: 'Kẹo gừng',
    price: 5000,
    barcode: '8934567890123',
    references,
  });
  expect(info).toHaveBeenCalledWith('enroll.video_completed', {
    duration_ms: 6300,
    keyframe_count: 6,
    capture_ms: 2010,
    voice_used: false,
  });
});
