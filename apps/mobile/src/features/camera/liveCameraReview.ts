import { useMemo } from 'react';

import { cartLineKey, type CartLine } from '@/stores/cart';

import { cameraSegmentPresentation } from './cameraSegmentation';
import type { LiveScan } from './liveScanDetections';
import type { PendingCartDetection } from './SegmentedCartList';

export type CameraScene = LiveScan & {
  resolvedIds?: ReadonlySet<string>;
  reviewOrder?: readonly string[];
};

/** Shared colour, index and uncertainty for every camera segment and cart row. */
export function useCameraReview({
  latest,
  missedId,
  lines,
  pending,
  getDetectionProduct,
}: {
  latest?: CameraScene;
  missedId?: string;
  lines: readonly CartLine[];
  pending: readonly PendingCartDetection[];
  getDetectionProduct: (id: string) => CartLine | undefined;
}) {
  const scan = latest?.scan;
  const resolvedIds = latest?.resolvedIds;
  const presentation = useMemo(
    () =>
      cameraSegmentPresentation(
        scan,
        missedId ? [...lines, { detectionId: missedId }] : lines,
        pending,
        resolvedIds,
      ),
    [lines, missedId, pending, resolvedIds, scan],
  );
  const reviewOrder = latest?.reviewOrder;
  const reviewRanks = useMemo(
    () =>
      new Map(
        [...(reviewOrder ?? []), ...(missedId ? [missedId] : [])].map(
          (id, index) => [id, index],
        ),
      ),
    [missedId, reviewOrder],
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
  const reviewIds = new Set([
    ...pending.map(({ id }) => id),
    ...[...detectionIdsByRow.values()].flat(),
  ]);
  const uncertain = [...reviewIds].filter(
    (id) => presentation.get(id)?.uncertain,
  ).length;
  return { presentation, detectionIdsByRow, reviewRanks, uncertain };
}
