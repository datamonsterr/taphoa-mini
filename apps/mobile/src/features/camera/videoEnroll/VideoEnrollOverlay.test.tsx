import { fireEvent, render, screen } from '@testing-library/react-native';
import * as Speech from 'expo-speech';

import { useSettingsStore } from '@/stores/settings';
import { colors, size, typography } from '@/theme';

import {
  VideoEnrollOverlay,
  createVideoEnrollState,
  isVideoEnrollEnabled,
  reduceVideoEnroll,
  type VideoEnrollAction,
} from './index';

const native = process.env.EXPO_PUBLIC_NATIVE_CAMERA;
const oneTrip = process.env.EXPO_PUBLIC_ONE_TRIP_ENROLL;
const video = process.env.EXPO_PUBLIC_VIDEO_ENROLL;
const settings = useSettingsStore.getState();
const previewSize = { width: 200, height: 400 };
const product = {
  trackingId: 2,
  box: { x: 0.2, y: 0.3, width: 0.2, height: 0.2 },
};
const thumbnail = Array.from(
  { length: 256 },
  (_, i) => ((i + Math.floor(i / 16)) % 2) * 20,
);

const advance = (actions: VideoEnrollAction[]) =>
  actions.reduce(
    (state, action) => reduceVideoEnroll(state, action).state,
    createVideoEnrollState(),
  );

beforeEach(() => {
  process.env.EXPO_PUBLIC_NATIVE_CAMERA = '1';
  process.env.EXPO_PUBLIC_ONE_TRIP_ENROLL = '1';
  process.env.EXPO_PUBLIC_VIDEO_ENROLL = '1';
  useSettingsStore.setState({ elderMode: false, fontScale: 1, language: 'vi' });
  jest.clearAllMocks();
});

afterEach(() => {
  useSettingsStore.setState(settings);
  if (native === undefined) delete process.env.EXPO_PUBLIC_NATIVE_CAMERA;
  else process.env.EXPO_PUBLIC_NATIVE_CAMERA = native;
  if (oneTrip === undefined) delete process.env.EXPO_PUBLIC_ONE_TRIP_ENROLL;
  else process.env.EXPO_PUBLIC_ONE_TRIP_ENROLL = oneTrip;
  if (video === undefined) delete process.env.EXPO_PUBLIC_VIDEO_ENROLL;
  else process.env.EXPO_PUBLIC_VIDEO_ENROLL = video;
});

it.each(['video', 'native', 'one trip'])(
  'renders nothing and stays silent with the %s flag unset',
  async (flag) => {
    if (flag === 'video') delete process.env.EXPO_PUBLIC_VIDEO_ENROLL;
    if (flag === 'native') delete process.env.EXPO_PUBLIC_NATIVE_CAMERA;
    if (flag === 'one trip') delete process.env.EXPO_PUBLIC_ONE_TRIP_ENROLL;
    expect(isVideoEnrollEnabled()).toBe(false);
    await render(
      <VideoEnrollOverlay
        state={advance([{ type: 'start' }])}
        previewSize={previewSize}
        onTap={jest.fn()}
      />,
    );
    expect(screen.queryByTestId('video-enroll-overlay')).toBeNull();
    expect(Speech.speak).not.toHaveBeenCalled();
    expect(Speech.stop).not.toHaveBeenCalled();
  },
);

it('places live boxes over the preview and reports normalized tap coordinates', async () => {
  expect(isVideoEnrollEnabled()).toBe(true);
  const onTap = jest.fn();
  const state = advance([
    { type: 'start' },
    { type: 'frame', timestampMs: 0, detections: [product] },
  ]);
  const view = await render(
    <VideoEnrollOverlay
      state={state}
      previewSize={previewSize}
      onTap={onTap}
    />,
  );
  const box = screen.getByRole('button', { name: 'Chọn sản phẩm' });
  expect(box).toHaveStyle({ left: 40, top: 120, width: 40, height: 80 });
  await fireEvent.press(box, { nativeEvent: { locationX: 20, locationY: 40 } });
  expect(onTap).toHaveBeenCalledWith({ x: expect.closeTo(0.3), y: 0.4 });
  const locked = reduceVideoEnroll(state, {
    type: 'tap',
    timestampMs: 0,
    point: { x: 0.3, y: 0.4 },
  }).state;
  await view.rerender(
    <VideoEnrollOverlay
      state={locked}
      previewSize={previewSize}
      onTap={onTap}
    />,
  );
  expect(screen.queryByRole('button')).toBeNull();
  expect(screen.getByTestId('video-enroll-locked')).toHaveStyle({
    borderColor: colors.cameraRing,
    borderWidth: 4,
  });
  expect(screen.getByRole('progressbar', { value: { now: 0 } })).toBeVisible();
});

it('announces the four prompts once per change and exposes coverage progress', async () => {
  const state = advance([{ type: 'start' }]);
  const onTap = jest.fn();
  const view = await render(
    <VideoEnrollOverlay
      state={state}
      previewSize={previewSize}
      onTap={onTap}
    />,
  );
  expect(screen.getByText('Đưa sản phẩm vào giữa')).toBeVisible();
  const locked = advance([
    { type: 'start' },
    { type: 'frame', timestampMs: 0, detections: [product] },
    { type: 'tap', timestampMs: 0, point: { x: 0.3, y: 0.4 } },
  ]);
  await view.rerender(
    <VideoEnrollOverlay
      state={locked}
      previewSize={previewSize}
      onTap={onTap}
    />,
  );
  expect(screen.getByText('Giữ yên')).toBeVisible();

  const pending = reduceVideoEnroll(locked, {
    type: 'frame',
    timestampMs: 0,
    detections: [{ ...product, luma: thumbnail }],
  });
  const capturing = reduceVideoEnroll(pending.state, {
    type: 'captureResult',
    requestId: pending.takeKeyframe!.requestId,
    captured: true,
  }).state;
  await view.rerender(
    <VideoEnrollOverlay
      state={capturing}
      previewSize={previewSize}
      onTap={onTap}
    />,
  );
  expect(screen.getByText('Xoay sản phẩm chậm')).toBeVisible();
  expect(
    screen.getByRole('progressbar', {
      name: 'Tiến độ chụp các góc',
      value: { min: 0, max: 100, now: 17 },
    }),
  ).toBeVisible();
  await view.rerender(
    <VideoEnrollOverlay
      state={{ ...capturing, coverage: 0.35 }}
      previewSize={previewSize}
      onTap={onTap}
    />,
  );
  await view.rerender(
    <VideoEnrollOverlay
      state={{ ...capturing, phase: 'done', coverage: 1 }}
      previewSize={previewSize}
      onTap={onTap}
    />,
  );
  expect(screen.getByText('Xong')).toBeVisible();
  expect(jest.mocked(Speech.speak).mock.calls).toEqual(
    ['Đưa sản phẩm vào giữa', 'Giữ yên', 'Xoay sản phẩm chậm', 'Xong'].map(
      (text) => [text, { language: 'vi-VN' }],
    ),
  );
  jest.mocked(Speech.stop).mockClear();
  await view.unmount();
  expect(Speech.stop).toHaveBeenCalledTimes(1);
});

it('grows the prompt, ring and box touch target in elder mode', async () => {
  useSettingsStore.setState({ elderMode: true });
  const state = advance([
    { type: 'start' },
    { type: 'frame', timestampMs: 0, detections: [product] },
  ]);
  const onTap = jest.fn();
  const view = await render(
    <VideoEnrollOverlay
      state={state}
      previewSize={previewSize}
      onTap={onTap}
    />,
  );
  expect(screen.getByText('Giữ yên')).toHaveStyle({
    fontSize: typography.label.fontSize! * 1.25,
  });
  const box = screen.getByRole('button', { name: 'Chọn sản phẩm' });
  expect(box.props.hitSlop).toEqual({ left: 20, right: 20, top: 0, bottom: 0 });
  await fireEvent.press(box, { nativeEvent: { locationX: -5, locationY: 40 } });
  expect(onTap).toHaveBeenCalledWith({ x: expect.closeTo(0.3), y: 0.4 });

  const locked = reduceVideoEnroll(state, {
    type: 'tap',
    timestampMs: 0,
    point: { x: 0.3, y: 0.4 },
  }).state;
  await view.rerender(
    <VideoEnrollOverlay
      state={locked}
      previewSize={previewSize}
      onTap={onTap}
    />,
  );
  expect(screen.getByTestId('video-enroll-ring')).toHaveStyle({
    width: size.tapXl,
    height: size.tapXl,
  });
});
