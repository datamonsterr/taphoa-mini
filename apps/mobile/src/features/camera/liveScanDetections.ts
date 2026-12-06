import type { Detection, Scan } from '@/lib/api/types';
import type { BBox, Size } from '@/lib/bbox';
import type { NewCartLine } from '@/stores/cart';

import { toCartLines } from './detections';
import type { PendingCartDetection } from './SegmentedCartList';

export type LiveScan = {
  scan: Scan;
  imageSize: Size;
  previewMirrored?: boolean;
  visible: Detection[];
  previous: ReadonlyMap<string, number>;
  added: ReadonlyMap<string, string>;
  products: ReadonlyMap<string, string>;
};

export function detectionBbox(
  box: readonly number[] | undefined,
): [...BBox] | undefined {
  if (box?.length === 4 && box.every(Number.isFinite)) {
    return [box[0]!, box[1]!, box[2]!, box[3]!];
  }
}

export function pendingDetection(
  scanId: string,
  detection: Detection,
  unnamed: string,
): PendingCartDetection {
  return {
    id: detection.id,
    scanId,
    cropUri: detection.crop_url ?? undefined,
    alternatives: detection.candidates.map((candidate) => ({
      id: candidate.product_id,
      name: candidate.name ?? unnamed,
      price: candidate.price,
      imageUrl: candidate.thumbnail_url,
    })),
  };
}

export function resolveLiveDetections(
  scene: LiveScan,
  visible: Detection[],
  acceptMatches: boolean,
  unnamed: string,
) {
  const counts = new Map<string, number>();
  const previous = new Map(scene.previous);
  const added = new Map(scene.added);
  const products = new Map(
    [...added].map(([id, productId]) => [
      id,
      scene.products.get(id) ?? productId,
    ]),
  );
  const pending: PendingCartDetection[] = [];
  const cart: NewCartLine[] = [];
  const visibleIds = new Set(visible.map(({ id }) => id));
  const matched = Object.fromEntries(
    scene.scan.detections.map(({ id, match }) => [id, match === 'matched']),
  );
  const linesByDetection = new Map(
    toCartLines(scene.scan, matched, {}, unnamed).map((line) => [
      line.detectionId!,
      line,
    ]),
  );

  for (const product of added.values())
    counts.set(product, (counts.get(product) ?? 0) + 1);
  for (const detection of visible) {
    if (added.has(detection.id)) continue;
    const line = linesByDetection.get(detection.id);
    const row = pendingDetection(scene.scan.id, detection, unnamed);
    if (!line) {
      pending.push(row);
      continue;
    }
    const priorQty = previous.get(line.productId) ?? 0;
    if (!priorQty && !acceptMatches) {
      pending.push(row);
      continue;
    }
    if (priorQty) previous.set(line.productId, priorQty - 1);
    else {
      cart.push({
        ...line,
        proposalId: detection.proposal_id ?? undefined,
        detectionBbox: detectionBbox(detection.bbox),
        cropUri: row.cropUri,
        alternatives: row.alternatives,
      });
      added.set(detection.id, line.productId);
    }
    products.set(
      detection.id,
      scene.products.get(detection.id) ?? line.productId,
    );
    counts.set(line.productId, (counts.get(line.productId) ?? 0) + 1);
  }
  // Hiding a box with the count picker leaves any previously billed unit in the cart.
  for (const [id, { productId }] of linesByDetection) {
    const priorQty = previous.get(productId) ?? 0;
    if (visibleIds.has(id) || added.has(id) || !priorQty) continue;
    previous.set(productId, priorQty - 1);
    counts.set(productId, (counts.get(productId) ?? 0) + 1);
  }
  return {
    scene: { ...scene, visible, added, products },
    pending,
    cart,
    counts,
  };
}
