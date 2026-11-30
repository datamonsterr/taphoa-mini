import { parseSearchLimit, VIDEO_SEARCH_LIMIT_MS } from './useVideoKeyframes';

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
