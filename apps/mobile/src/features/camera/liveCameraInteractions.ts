import { useCallback, useEffect, useRef } from 'react';

import { useCheckoutInteractions } from '@/features/checkout/interactions';
import { selectCount, useCartStore } from '@/stores/cart';

export const { record: recordInteraction } = useCheckoutInteractions.getState();

export function recordCapture() {
  useCheckoutInteractions.getState().start(Date.now());
  recordInteraction('capture');
}

/**
 * Checkout-interaction bookkeeping for the live camera: a video sweep that
 * never reaches the cart is dropped, and the review count survives the scene
 * being discarded while navigating to /pay.
 */
export function useLiveCameraInteractions() {
  const preserveReviewOnPayRef = useRef(false);
  const standaloneSweep = useRef<number | null>(null);
  const onVideoStart = useCallback(() => {
    const { startedAt } = useCheckoutInteractions.getState();
    recordCapture();
    if (startedAt === null && !selectCount(useCartStore.getState())) {
      standaloneSweep.current = useCheckoutInteractions.getState().startedAt;
    }
  }, []);
  const cancelStandaloneSweep = useCallback(() => {
    const startedAt = standaloneSweep.current;
    standaloneSweep.current = null;
    const checkout = useCheckoutInteractions.getState();
    if (
      startedAt !== null &&
      checkout.startedAt === startedAt &&
      !selectCount(useCartStore.getState())
    ) {
      checkout.cancel();
    }
  }, []);
  useEffect(() => cancelStandaloneSweep, [cancelStandaloneSweep]);
  return { preserveReviewOnPayRef, onVideoStart, cancelStandaloneSweep };
}

/** Mirrors the cart and review counts into the checkout basket. */
export function useCheckoutBasketSync({
  count,
  uncertain,
  hasScene,
  preserveReviewOnPayRef,
  settled,
}: {
  count: number;
  uncertain: number;
  hasScene: boolean;
  preserveReviewOnPayRef: { current: boolean };
  /** No pending undo and no scan in flight. */
  settled: boolean;
}) {
  useEffect(() => {
    const checkout = useCheckoutInteractions.getState();
    const reviewCount =
      !hasScene && preserveReviewOnPayRef.current
        ? checkout.uncertain
        : uncertain;
    checkout.setBasket({ items: count, uncertain: reviewCount });
    if (
      hasScene &&
      checkout.hadContents &&
      count === 0 &&
      reviewCount === 0 &&
      settled
    ) {
      checkout.cancel();
    }
  }, [count, uncertain, hasScene, settled, preserveReviewOnPayRef]);
}
