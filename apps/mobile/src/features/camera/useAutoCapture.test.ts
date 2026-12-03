import { act, renderHook } from '@testing-library/react-native';

import {
  motionDelta,
  useAutoCapture,
  type AutoCaptureFrame,
} from './useAutoCapture';

const objects = (x = 0.2) => [
  { trackingId: 1, box: { x, y: 0.2, width: 0.3, height: 0.4 } },
];

function frame(
  timestampMs: number,
  x = 0.2,
  sharpness?: number,
): AutoCaptureFrame {
  return { objects: objects(x), timestampMs, sharpness };
}

async function setup(onCapture = jest.fn(), enabled = true) {
  const { result, rerender } = await renderHook(
    ({ active }: { active: boolean }) =>
      useAutoCapture({ enabled: active, onCapture }),
    { initialProps: { active: enabled } },
  );
  const send = (...frames: AutoCaptureFrame[]) =>
    act(async () => {
      for (const value of frames) result.current.onFrame(value);
    });
  return { result, send, onCapture, rerender };
}

beforeEach(() => jest.useFakeTimers());
afterEach(() => jest.useRealTimers());

test('motion uses tracked identities regardless of input order and includes changes in box size', () => {
  const first = objects()[0]!;
  const second = { ...objects(0.6)[0]!, trackingId: 2 };
  expect(motionDelta([first, second], [second, first])).toBe(0);
  expect(
    motionDelta([first, second], [second, { ...first, trackingId: null }]),
  ).toBe(0);
  expect(
    motionDelta([first], [{ ...first, box: { ...first.box, width: 0.5 } }]),
  ).toBeGreaterThan(0.1);
});

test('requires three nonempty stable frames spanning 650 ms while enabled', async () => {
  const { result, send, onCapture, rerender } = await setup(jest.fn(), false);
  await send(frame(0), frame(325), frame(650));
  expect(onCapture).not.toHaveBeenCalled();
  await rerender({ active: true });
  await send({ objects: [], timestampMs: 700 }, frame(800), frame(1450));
  expect(onCapture).not.toHaveBeenCalled();
  expect(result.current.status).toBe('stabilizing');
  expect(result.current.stableProgress).toBeGreaterThan(0);
  await send(frame(1500));
  expect(onCapture).toHaveBeenCalledTimes(1);
});

test('movement and low sharpness each restart the stable window', async () => {
  const { send, onCapture } = await setup();
  await send(frame(0, 0.2, 0), frame(325, 0.2, 0.01), frame(650, 0.2, 0.1));
  expect(onCapture).not.toHaveBeenCalled();
  await send(frame(0), frame(350), frame(650, 0.4), frame(800, 0.4, 0.1));
  await send(frame(900, 0.4, 0.15), frame(1200, 0.4, 0.3), frame(1549, 0.4));
  expect(onCapture).not.toHaveBeenCalled();
  await send(frame(1550, 0.4));
  expect(onCapture).toHaveBeenCalledTimes(1);
});

test('deduplicates in-flight frames and starts cooldown once capture settles', async () => {
  let finish!: () => void;
  const onCapture = jest.fn(
    () =>
      new Promise<void>((resolve) => {
        finish = resolve;
      }),
  );
  const { result, send } = await setup(onCapture);
  await send(frame(0), frame(325), frame(650));
  expect(result.current.status).toBe('capturing');
  await act(async () => jest.advanceTimersByTime(3500));
  await send(frame(4000, 0.5), frame(4325, 0.5), frame(4650, 0.5));
  expect(onCapture).toHaveBeenCalledTimes(1);
  await act(async () => finish());
  expect(result.current.status).toBe('cooldown');
  await send(frame(5000, 0.5), frame(5325, 0.5), frame(5650, 0.5));
  expect(onCapture).toHaveBeenCalledTimes(1);
  await act(async () => jest.advanceTimersByTime(2500));
  await send(frame(8000, 0.5), frame(8325, 0.5), frame(8650, 0.5));
  expect(onCapture).toHaveBeenCalledTimes(2);
});

test('same scene and slight drift stay blocked, displacement or reset re-arms capture', async () => {
  const { result, send, onCapture } = await setup();
  await send(frame(0), frame(325), frame(650));
  await act(async () => jest.advanceTimersByTime(2500));
  await send(frame(3150, 0.21), frame(3475, 0.21), frame(3800, 0.21));
  expect(onCapture).toHaveBeenCalledTimes(1);
  await send(frame(4000, 0.5), frame(4325, 0.5), frame(4650, 0.5));
  expect(onCapture).toHaveBeenCalledTimes(2);
  await act(async () => {
    jest.advanceTimersByTime(2500);
    result.current.resetScene();
  });
  await send(frame(7150, 0.5), frame(7475, 0.5), frame(7800, 0.5));
  expect(onCapture).toHaveBeenCalledTimes(3);
});

test('failed captures can be retried', async () => {
  const onCapture = jest.fn().mockRejectedValueOnce(new Error('scan failed'));
  const { send } = await setup(onCapture);
  await send(frame(0), frame(325), frame(650));
  await act(async () => jest.advanceTimersByTime(2500));
  await send(frame(3150), frame(3475), frame(3800));
  expect(onCapture).toHaveBeenCalledTimes(2);
});

test('only sustained absence re-arms the same scene after cooldown', async () => {
  const { send, onCapture } = await setup();
  await send(frame(0), frame(325), frame(650));
  await send({ objects: [], timestampMs: 4000 });
  await act(async () => jest.advanceTimersByTime(2500));
  await send(frame(6300), frame(6625), frame(6950));
  expect(onCapture).toHaveBeenCalledTimes(1);

  await send(
    { objects: [], timestampMs: 7000 },
    { objects: [], timestampMs: 7150 },
    { objects: [], timestampMs: 7300 },
  );
  await send(frame(7500), frame(7825), frame(8150));
  expect(onCapture).toHaveBeenCalledTimes(2);
});

test('a transient different scene leaves the accepted scene blocked', async () => {
  const { send, onCapture } = await setup();
  await send(frame(0), frame(325), frame(650));
  await act(async () => jest.advanceTimersByTime(2500));
  await send(frame(3150, 0.55), frame(3300), frame(3625), frame(3950));
  expect(onCapture).toHaveBeenCalledTimes(1);
});
