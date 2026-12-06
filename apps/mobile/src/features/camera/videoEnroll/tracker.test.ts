import {
  intersectionOverUnion,
  selectBoxAtPoint,
  type DetectedObject,
} from './geometry';
import {
  isSteadyTarget,
  selectAutoLockTarget,
  STEADY_IOU,
  STEADY_MS,
  TRACK_LOST_MS,
  trackLockedObject,
} from './tracker';

const object = (trackingId: number | null, x = 0.3): DetectedObject => ({
  trackingId,
  box: { x, y: 0.3, width: 0.4, height: 0.4 },
});

it('locks sooner and accepts a steady box with a little more movement', () => {
  expect(STEADY_MS).toBe(350);
  expect(STEADY_IOU).toBe(0.7);
  const first = object(1);
  const nearby = object(1, 0.37);
  const moved = object(1, 0.372);
  expect(isSteadyTarget(first, nearby)).toBe(true);
  expect(isSteadyTarget(first, moved)).toBe(false);
});

it('calculates IoU for matching, partial, disjoint and empty boxes', () => {
  const first = object(1).box;
  expect(intersectionOverUnion(first, first)).toBeCloseTo(1);
  expect(intersectionOverUnion(first, { ...first, x: 0.5 })).toBeCloseTo(1 / 3);
  expect(intersectionOverUnion(first, { ...first, x: 0.7 })).toBe(0);
  const empty = { ...first, width: 0 };
  expect(intersectionOverUnion(empty, empty)).toBe(0);
});

it('follows the tracking id ahead of a better box overlap', () => {
  const last = { object: object(1), seenAtMs: 400 };
  const moved = object(1, 0.6);
  expect(trackLockedObject(last, [object(2), moved], 500)).toEqual({
    status: 'visible',
    object: moved,
    track: { object: moved, seenAtMs: 500 },
  });
});

it('falls back to the highest IoU on id changes and uses the new id afterwards', () => {
  const last = { object: object(1), seenAtMs: 400 };
  const matching = object(3, 0.31);
  const match = trackLockedObject(last, [object(2, 0.4), matching], 600);
  expect(match).toMatchObject({ status: 'visible', object: matching });
  if (match.status !== 'visible') throw new Error('missing track');
  expect(
    trackLockedObject(match.track, [object(null), object(3, 0.6)], 800),
  ).toMatchObject({ status: 'visible', object: object(3, 0.6) });
});

it('ignores null ids and tolerates dropped detections for up to 1.5 seconds', () => {
  expect(TRACK_LOST_MS).toBe(1500);
  const last = { object: object(null, 0), seenAtMs: 400 };
  expect(trackLockedObject(last, [object(null, 0.6)], 500)).toEqual({
    status: 'missing',
  });
  expect(trackLockedObject(last, [], 1899)).toEqual({ status: 'missing' });
  expect(trackLockedObject(last, [object(null, 0.01)], 1899)).toMatchObject({
    status: 'visible',
  });
  expect(trackLockedObject(last, [last.object], 1900)).toEqual({
    status: 'lost',
  });
});

it('prefers large central objects and checks overlapping hits by nearest centre', () => {
  const large = object(1);
  const offCenter = {
    trackingId: 2,
    box: { x: 0.24, y: 0.3, width: 0.4, height: 0.4 },
  };
  const small = {
    trackingId: 3,
    box: { x: 0.45, y: 0.35, width: 0.2, height: 0.2 },
  };
  const edge = { trackingId: 4, box: { x: 0, y: 0, width: 0.4, height: 0.4 } };
  expect(selectAutoLockTarget([small, offCenter, edge, large])).toBe(large);
  expect(selectAutoLockTarget([edge])).toBeNull();
  expect(selectBoxAtPoint([large, small], { x: 0.55, y: 0.45 })).toBe(small);
  expect(selectBoxAtPoint([large, small], { x: 0.2, y: 0.2 })).toBeNull();
});
