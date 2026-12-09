import { create } from 'zustand';

import { analyticsClient } from '@/lib/analyticsBridge';
import type { PaymentMethod } from '@/lib/api/types';

export type InteractionKind =
  | 'capture'
  | 'segment_tap'
  | 'row_tap'
  | 'chip_replace'
  | 'undo'
  | 'add_missed'
  | 'remove'
  | 'qty_change'
  | 'pay'
  | 'method_change'
  | 'other';

type InteractionCounts = Partial<Record<InteractionKind, number>>;

export function summarizeInteractions(counts: InteractionCounts) {
  const perKind = {
    captures: counts.capture ?? 0,
    segment_taps: counts.segment_tap ?? 0,
    row_taps: counts.row_tap ?? 0,
    chip_replaces: counts.chip_replace ?? 0,
    undos: counts.undo ?? 0,
    add_missed: counts.add_missed ?? 0,
    removes: counts.remove ?? 0,
    qty_changes: counts.qty_change ?? 0,
    pays: counts.pay ?? 0,
    method_changes: counts.method_change ?? 0,
    other: counts.other ?? 0,
  };
  return {
    interactions: Object.values(perKind).reduce(
      (total, count) => total + count,
      0,
    ),
    ...perKind,
  };
}

type Basket = { items: number; uncertain: number };
type InteractionState = Basket & {
  startedAt: number | null;
  counts: InteractionCounts;
  hadContents: boolean;
  start: (now: number) => void;
  record: (kind: InteractionKind) => void;
  setBasket: (basket: Basket) => void;
  finish: (payment: { method: PaymentMethod; now: number }) => void;
  cancel: () => void;
  reset: () => void;
};

const emptyBasket = {
  startedAt: null,
  counts: {},
  items: 0,
  uncertain: 0,
  hadContents: false,
};

/**
 * Start the basket on first capture, then record that capture. Finish when payment is
 * confirmed. The confirm-received tap itself is excluded, so the happy path is two
 * interactions: capture + pay. Cancel or reset discards the basket without emitting.
 */
export const useCheckoutInteractions = create<InteractionState>((set, get) => {
  const reset = () => set(emptyBasket);
  return {
    ...emptyBasket,
    start: (now) => {
      if (get().startedAt === null) set({ startedAt: now });
    },
    record: (kind) => {
      const { startedAt, counts } = get();
      if (startedAt === null) return;
      set({ counts: { ...counts, [kind]: (counts[kind] ?? 0) + 1 } });
    },
    setBasket: ({ items, uncertain }) => {
      if (get().startedAt !== null) {
        set({
          items,
          uncertain,
          hadContents: get().hadContents || items > 0 || uncertain > 0,
        });
      }
    },
    finish: ({ method, now }) => {
      const { startedAt, counts, items, uncertain } = get();
      if (startedAt === null) return;
      reset();
      analyticsClient()?.capture('checkout.interactions', {
        ...summarizeInteractions(counts),
        items,
        uncertain_items: uncertain,
        pay_method: method,
        duration_ms: Math.max(0, now - startedAt),
      });
    },
    cancel: reset,
    reset,
  };
});
