import { useMemo } from 'react';

import { cartLineKey, type CartLine } from '@/stores/cart';

import { cameraSegmentPresentation } from './cameraSegmentation';
import type { LiveScan } from './liveScanDetections';
import type { PendingCartDetection } from './SegmentedCartList';

/** Shared colour, index and uncertainty for every camera segment and cart row. */
export function useCameraReview({
  latest,
  missedId,
  lines,
  pending,
  getDetectionProduct,
}: {
  latest?: LiveScan;
  missedId?: string;
  lines: readonly CartLine[];
  pending: readonly PendingCartDetection[];
  getDetectionProduct: (id: string) => CartLine | undefined;
}) {
  const scan = latest?.scan;
  const presentation = useMemo(
    () =>
      cameraSegmentPresentation(
        scan,
        missedId ? [...lines, { detectionId: missedId }] : lines,
        pending,
      ),
    [lines, missedId, pending, scan],
  );
  const detectionIdsByRow = new Map<string, string[]>();
  for (const id of [
    ...(latest?.visible.map(({ id }) => id) ?? []),
    ...(missedId ? [missedId] : []),
  ]) {
    const item = getDetectionProduct(id);
    if (!item) continue;
    const key = cartLineKey(item);
    const ids = detectionIdsByRow.get(key);
    if (ids) ids.push(id);
    else detectionIdsByRow.set(key, [id]);
  }
  return { presentation, detectionIdsByRow };
}
