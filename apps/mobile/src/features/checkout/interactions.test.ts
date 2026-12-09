import { setAnalyticsClient } from '@/lib/analyticsBridge';
import { posthog, resetPostHog } from '@/test/posthog';

import { summarizeInteractions, useCheckoutInteractions } from './interactions';

const state = useCheckoutInteractions.getState;
const analytics = { ...posthog, getSessionId: () => 'test-session' };

beforeEach(() => {
  resetPostHog();
  setAnalyticsClient(analytics);
  state().reset();
});

afterEach(() => setAnalyticsClient(null));

it('counts capture and pay on the happy path and emits exactly once at confirmation', () => {
  const { start, record, setBasket, finish } = state();
  start(0);
  record('capture');
  start(100);
  setBasket({ items: 1, uncertain: 0 });
  record('pay');
  expect(posthog.capture).not.toHaveBeenCalled();

  finish({ method: 'transfer', now: 1_200 });
  finish({ method: 'transfer', now: 1_250 });

  expect(posthog.capture.mock.calls).toEqual([
    [
      'checkout.interactions',
      {
        interactions: 2,
        captures: 1,
        segment_taps: 0,
        row_taps: 0,
        chip_replaces: 0,
        undos: 0,
        add_missed: 0,
        removes: 0,
        qty_changes: 0,
        pays: 1,
        method_changes: 0,
        other: 0,
        items: 1,
        uncertain_items: 0,
        pay_method: 'transfer',
        duration_ms: 1_200,
      },
    ],
  ]);
});

it('maps every interaction kind and sums the counts for the simulator', () => {
  expect(summarizeInteractions({ capture: 1 })).toMatchObject({
    captures: 1,
    pays: 0,
    interactions: 1,
  });
  expect(
    summarizeInteractions({
      capture: 2,
      segment_tap: 3,
      row_tap: 4,
      chip_replace: 5,
      undo: 6,
      add_missed: 7,
      remove: 8,
      qty_change: 9,
      pay: 10,
      method_change: 11,
      other: 12,
    }),
  ).toEqual({
    interactions: 77,
    captures: 2,
    segment_taps: 3,
    row_taps: 4,
    chip_replaces: 5,
    undos: 6,
    add_missed: 7,
    removes: 8,
    qty_changes: 9,
    pays: 10,
    method_changes: 11,
    other: 12,
  });
});

it.each(['cancel', 'reset'] as const)(
  '%s discards the basket and its counts without emitting',
  (discard) => {
    const basket = state();
    basket.start(1);
    basket.record('capture');
    basket.record('remove');
    basket.setBasket({ items: 3, uncertain: 2 });
    basket[discard]();
    basket.finish({ method: 'cash', now: 2 });
    basket.record('other');
    basket.setBasket({ items: 9, uncertain: 9 });
    expect(posthog.capture).not.toHaveBeenCalled();

    basket.start(3);
    basket.record('capture');
    basket.setBasket({ items: 2, uncertain: 1 });
    basket.finish({ method: 'cash', now: 8 });
    expect(posthog.capture).toHaveBeenCalledWith(
      'checkout.interactions',
      expect.objectContaining({
        interactions: 1,
        removes: 0,
        other: 0,
        items: 2,
        uncertain_items: 1,
        pay_method: 'cash',
        duration_ms: 5,
      }),
    );
  },
);

it('clears the basket when analytics is disabled', () => {
  const { start, record, finish } = state();
  setAnalyticsClient(null);
  start(100);
  record('capture');
  finish({ method: 'credit', now: 200 });
  setAnalyticsClient(analytics);
  finish({ method: 'credit', now: 300 });
  expect(posthog.capture).not.toHaveBeenCalled();
});
