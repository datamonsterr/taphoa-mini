import { act, renderHook } from '@testing-library/react-native';

import { speakVietnamese, stopSpeech } from '@/lib/speech';

import { CHANGE_SPEAK_DELAY_MS, useSpokenTotal } from './speak';

jest.mock('@/lib/speech', () => ({
  speakVietnamese: jest.fn(),
  stopSpeech: jest.fn(),
}));

beforeEach(() => {
  jest.clearAllMocks();
  jest.useFakeTimers();
});
afterEach(() => jest.useRealTimers());

test('reads the total, waits for change to settle and stops when unmounted', async () => {
  const { rerender, unmount } = await renderHook(useSpokenTotal, {
    initialProps: { enabled: true, total: 12000, change: 0 },
  });
  expect(speakVietnamese).toHaveBeenCalledWith('Tổng cộng mười hai nghìn đồng');
  await rerender({ enabled: true, total: 12000, change: 1000 });
  await act(async () => jest.advanceTimersByTime(CHANGE_SPEAK_DELAY_MS - 1));
  expect(speakVietnamese).toHaveBeenCalledTimes(1);
  await rerender({ enabled: true, total: 12000, change: 3000 });
  await act(async () => jest.advanceTimersByTime(CHANGE_SPEAK_DELAY_MS));
  expect(speakVietnamese).toHaveBeenLastCalledWith('Tiền thối ba nghìn đồng');
  await unmount();
  expect(stopSpeech).toHaveBeenCalledTimes(1);
});

test('turning speech off cancels queued change and stops the current utterance', async () => {
  const { rerender } = await renderHook(useSpokenTotal, {
    initialProps: { enabled: true, total: 12000, change: 3000 },
  });
  await rerender({ enabled: false, total: 12000, change: 3000 });
  await act(async () => jest.advanceTimersByTime(CHANGE_SPEAK_DELAY_MS));
  expect(speakVietnamese).toHaveBeenCalledTimes(1);
  expect(stopSpeech).toHaveBeenCalledTimes(1);
});
