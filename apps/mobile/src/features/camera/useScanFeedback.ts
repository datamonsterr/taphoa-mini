import { onlineManager } from '@tanstack/react-query';
import { useCallback } from 'react';

import { currentStoreId } from '@/lib/api/clerkBridge';
import { apiFetch } from '@/lib/api/client';
import { newUuid } from '@/lib/uuid';

import type { ClientFeedbackEvent } from './liveMode';

let revision = 0;

function operation({
  type,
  originalProductId,
  selectedProductId,
}: ClientFeedbackEvent) {
  switch (type) {
    case 'swap':
      return 'swap_sku';
    case 'remove_fp':
    case 'add_missed':
      return type;
    case 'tap_add':
      if (!originalProductId) return 'add_missed';
      return originalProductId === selectedProductId ? 'undo' : 'swap_sku';
    default:
      return 'undo';
  }
}

async function postFeedback(
  event: ClientFeedbackEvent,
): Promise<string | undefined> {
  const { scanId, type, source, detectionId, quantity, targetEventId } = event;
  const storeId = currentStoreId();
  if (!scanId || !storeId || !onlineManager.isOnline()) return;
  const op = operation(event);
  const eventId = newUuid();
  await apiFetch(
    `/v1/recognition/scans/${encodeURIComponent(scanId)}/feedback`,
    {
      method: 'POST',
      headers: { 'Content-Type': 'application/json', 'X-Store-Id': storeId },
      body: JSON.stringify({
        event_id: eventId,
        cart_revision: ++revision,
        op,
        // The server has no quantity, count, or acceptance op. A targetless undo
        // records these as zero-weight metadata without changing any training label.
        ...(op === 'undo' &&
          targetEventId && { target_event_id: targetEventId }),
        ...(op !== 'undo' && {
          proposal_id: event.proposalId,
          bbox: event.bbox,
          from_product_id: event.originalProductId,
          to_product_id: event.selectedProductId,
        }),
        reason: JSON.stringify({
          type,
          source,
          detection_id: detectionId,
          quantity,
        }),
      }),
    },
  );
  return eventId;
}

export function useScanFeedback(
  observe?: (event: ClientFeedbackEvent) => void,
) {
  return useCallback(
    (event: ClientFeedbackEvent) => {
      const posted = postFeedback(event).catch(() => undefined);
      observe?.(event);
      return posted;
    },
    [observe],
  );
}
