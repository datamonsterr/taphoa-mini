import { act, renderHook } from '@testing-library/react-native';

import {
  parseSearchLimit,
  useVideoKeyframes,
  VIDEO_SEARCH_LIMIT_MS,
} from './useVideoKeyframes';

describe('parseSearchLimit', () => {
  it('defaults to 4000 ms when the variable is unset', () => {
    expect(parseSearchLimit(undefined)).toBe(4000);
    expect(VIDEO_SEARCH_LIMIT_MS).toBe(4000);
  });

  it.each(['', '  ', 'abc', 'NaN', '0', '-5', '1.5', 'Infinity'])(
    'falls back to 4000 ms for %j',
    (raw) => {
      expect(parseSearchLimit(raw)).toBe(4000);
    },
  );

  it('accepts a positive integer override', () => {
    expect(parseSearchLimit('12000')).toBe(12000);
  });
});

it('ends a locked capture after fifteen seconds even when camera frames stop', async () => {
  jest.useFakeTimers();
  const info = jest.spyOn(console, 'info').mockImplementation(() => {});
  const hook = await renderHook(() => useVideoKeyframes({ current: null }));
  try {
    let completion!: Promise<unknown>;
    const frame = {
      detections: [
        { trackingId: 1, box: { x: 0.3, y: 0.3, width: 0.4, height: 0.4 } },
      ],
      size: { width: 720, height: 1280 },
    };
    await act(async () => {
      completion = hook.result.current.start();
      hook.result.current.onFrame(frame);
      await jest.advanceTimersByTimeAsync(400);
      hook.result.current.onFrame(frame);
    });
    expect(hook.result.current.video?.state.phase).toBe('locked');
    await act(() => jest.advanceTimersByTimeAsync(14999));
    expect(hook.result.current.video?.state.phase).toBe('locked');
    await act(() => jest.advanceTimersByTimeAsync(1));
    expect(hook.result.current.video).toBeNull();
    await expect(completion).resolves.toBeNull();
  } finally {
    await hook.unmount();
    jest.useRealTimers();
    info.mockRestore();
  }
});
