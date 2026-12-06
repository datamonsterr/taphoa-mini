import {
  boxCenter,
  intersectionOverUnion,
  type DetectedObject,
} from './geometry';

export const STEADY_MS = 350;
export const TRACK_LOST_MS = 1500;
export const STEADY_IOU = 0.7;
const REACQUIRE_IOU = 0.3;

export type ObjectTrack = {
  object: DetectedObject;
  seenAtMs: number;
};

export type LockedMatch<T extends DetectedObject> =
  | { status: 'visible'; object: T; track: ObjectTrack }
  | { status: 'missing' | 'lost' };

export function trackLockedObject<T extends DetectedObject>(
  track: ObjectTrack,
  objects: readonly T[],
  timestampMs: number,
): LockedMatch<T> {
  const id = track.object.trackingId;
  let match =
    id === null
      ? undefined
      : objects.find((object) => object.trackingId === id);
  if (!match) {
    // A stale box cannot identify the product by overlap alone.
    if (timestampMs - track.seenAtMs >= TRACK_LOST_MS)
      return { status: 'lost' };
    let bestIou = 0;
    for (const object of objects) {
      const iou = intersectionOverUnion(object.box, track.object.box);
      if (iou >= REACQUIRE_IOU && iou > bestIou) {
        match = object;
        bestIou = iou;
      }
    }
  }
  if (!match) return { status: 'missing' };
  return {
    status: 'visible',
    object: match,
    track: {
      object: { trackingId: match.trackingId, box: match.box },
      seenAtMs: timestampMs,
    },
  };
}

export function selectAutoLockTarget<T extends DetectedObject>(
  objects: readonly T[],
): T | null {
  let best: T | null = null;
  let bestScore = 0;
  for (const object of objects) {
    const { box } = object;
    const center = boxCenter(box);
    const dx = Math.abs(center.x - 0.5);
    const dy = Math.abs(center.y - 0.5);
    if (dx > 0.25 || dy > 0.25) continue;
    const score = box.width * box.height * (1 - 4 * (dx ** 2 + dy ** 2));
    if (score > bestScore) {
      best = object;
      bestScore = score;
    }
  }
  return best;
}

export function isSteadyTarget(
  first: DetectedObject,
  current: DetectedObject,
): boolean {
  return intersectionOverUnion(first.box, current.box) >= STEADY_IOU;
}
