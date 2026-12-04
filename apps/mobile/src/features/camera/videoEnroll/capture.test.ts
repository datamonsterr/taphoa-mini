import {
  createVideoEnrollState,
  getVideoEnrollPrompt,
  reduceVideoEnroll,
  type VideoEnrollAction,
  type VideoEnrollFrame,
} from './capture';
import { COVERAGE_TARGET } from './enrollment';
import type { DetectedObject } from './geometry';

const product: DetectedObject = {
  trackingId: 1,
  box: { x: 0.3, y: 0.3, width: 0.4, height: 0.4 },
};
const luma = (base = 30, amplitude = 20) =>
  Array.from(
    { length: 256 },
    (_, i) => base + ((i + Math.floor(i / 16)) % 2) * amplitude,
  );

function session(k?: number) {
  let state = createVideoEnrollState(k);
  const dispatch = (action: VideoEnrollAction) => {
    const transition = reduceVideoEnroll(state, action);
    state = transition.state;
    return transition.takeKeyframe;
  };
  const frame = (
    timestampMs: number,
    detections: VideoEnrollFrame['detections'] = [product],
  ) => dispatch({ type: 'frame', timestampMs, detections });
  const sample = (timestampMs: number, thumbnail = luma()) =>
    frame(timestampMs, [{ ...product, luma: thumbnail }]);
  const result = (requestId: number, captured = true) =>
    dispatch({ type: 'captureResult', requestId, captured });
  const capture = (timestampMs: number, thumbnail = luma()) => {
    const request = sample(timestampMs, thumbnail);
    if (!request) throw new Error('missing capture decision');
    result(request.requestId);
    return request;
  };
  const tap = (timestampMs = 0, point = { x: 0.5, y: 0.5 }) =>
    dispatch({ type: 'tap', point, timestampMs });
  const start = () => dispatch({ type: 'start' });
  const lock = () => {
    start();
    frame(0);
    tap();
  };

  return {
    state: () => state,
    start,
    lock,
    frame,
    sample,
    result,
    capture,
    tap,
    dispatch,
  };
}

it('starts idle, then waits for the same best central view to stay steady for 350 ms', () => {
  const run = session();
  expect(run.state()).toMatchObject({
    phase: 'idle',
    targetCount: 15,
    coverage: 0,
  });
  expect(run.frame(0)).toBeNull();
  run.start();
  expect(getVideoEnrollPrompt(run.state())).toBe('videoEnrollCenter');
  run.frame(10);
  expect(getVideoEnrollPrompt(run.state())).toBe('videoEnrollHold');
  run.frame(359);
  expect(run.state().phase).toBe('searching');
  const moved = { ...product, box: { ...product.box, x: 0.44 } };
  run.frame(360, [moved]);
  run.frame(709, [moved]);
  expect(run.state().phase).toBe('searching');
  run.frame(710, [moved, { ...product, box: { ...product.box, width: 0.2 } }]);
  expect(run.state()).toMatchObject({ phase: 'locked', lockedObject: moved });
});

it('can auto-lock and request a sharp frame at the same timestamp', () => {
  const run = session();
  run.start();
  run.frame(0);
  expect(run.sample(350)).toMatchObject({ timestampMs: 350, box: product.box });
  expect(run.state().phase).toBe('locked');
});

it('hit-tests a tap, allows an off-center lock and ignores stale detections and timestamps', () => {
  const run = session();
  const edge = { ...product, box: { ...product.box, x: 0, width: 0.2 } };
  run.start();
  run.frame(0, [edge]);
  run.tap(1500, { x: 0.1, y: 0.5 });
  expect(run.state()).toMatchObject({ phase: 'searching', detections: [] });
  run.frame(1499, [edge]);
  expect(run.state().detections).toHaveLength(0);
  run.frame(1501, [edge]);
  run.tap(1501);
  expect(run.state().phase).toBe('searching');
  expect(run.tap(1502, { x: 0.1, y: 0.5 })).toBeNull();
  expect(run.state()).toMatchObject({ phase: 'locked', lockedObject: edge });
});

it('pauses on missing detections and requires the known id after 1.5 seconds', () => {
  const run = session();
  run.lock();
  run.frame(500, []);
  expect(run.state().lockedObject).toEqual(product);
  expect(getVideoEnrollPrompt(run.state())).toBe('videoEnrollHold');
  const newId = { ...product, trackingId: 2 };
  run.frame(1499, [newId]);
  expect(run.state().lockedObject).toEqual(newId);
  run.dispatch({ type: 'tick', timestampMs: 2998 });
  expect(run.state().lockedObject).toEqual(newId);
  run.dispatch({ type: 'tick', timestampMs: 2999 });
  expect(run.state().lockedObject).toBeNull();
  expect(getVideoEnrollPrompt(run.state())).toBe('videoEnrollCenter');
  expect(run.sample(3000)).toBeNull();
  run.frame(3001, [newId]);
  expect(run.state().lockedObject).toEqual(newId);
  run.dispatch({ type: 'tick', timestampMs: 15000 });
  expect(run.state().phase).toBe('failed');
});

it('gates blurry and repeated views and counts only a confirmed photo for each request', () => {
  const run = session();
  run.lock();
  expect(run.sample(0, luma(30, 2))).toBeNull();
  expect(run.sample(199)).toBeNull();
  const first = run.sample(200, luma(30, 2.25))!;
  expect(first).toEqual({
    requestId: 1,
    timestampMs: 200,
    box: product.box,
    sharpness: 81,
  });
  expect(run.state()).toMatchObject({
    phase: 'locked',
    keyframes: [],
    coverage: 0,
  });
  expect(run.sample(600, luma(80))).toBeNull();
  run.result(first.requestId + 10);
  expect(run.state().keyframes).toHaveLength(0);
  run.result(first.requestId, false);
  const confirmed = run.capture(601);
  run.result(confirmed.requestId);
  expect(run.state().keyframes).toEqual([confirmed]);
  expect(getVideoEnrollPrompt(run.state())).toBe('videoEnrollRotate');
  expect(run.sample(901)).toBeNull();
  run.capture(1201, luma(80));
  expect(run.sample(1501)).toBeNull();
});

it('keeps the sharpest first-view photo first even when another angle is sharper', () => {
  const run = session(3);
  run.lock();
  const front = run.capture(0, luma(30, 20));
  const sharperFront = run.capture(300, luma(30, 36));
  expect(run.state().keyframes).toEqual([sharperFront]);
  expect(sharperFront.sharpness).toBeGreaterThan(front.sharpness);
  const side = run.capture(600, luma(100, 45));
  const back = run.capture(900, luma(170, 50));
  expect(run.state()).toMatchObject({ phase: 'done', coverage: 1 });
  expect(run.state().keyframes).toEqual([sharperFront, back, side]);
  expect(getVideoEnrollPrompt(run.state())).toBe('videoEnrollDone');
});

it('keeps a pool when K frames lack coverage and selects a better subset on the next angle', () => {
  const run = session(3);
  run.lock();
  const front = run.capture(0, luma(30));
  const narrow = run.capture(300, luma(42));
  const middle = run.capture(600, luma(54));
  expect(run.state()).toMatchObject({
    phase: 'capturing',
    keyframes: [front, middle, narrow],
  });
  expect(run.state().coverage).toBeLessThan(COVERAGE_TARGET);
  const wide = run.capture(900, luma(140));
  expect(run.state()).toMatchObject({
    phase: 'done',
    keyframes: [front, wide, middle],
  });
});

it.each([2, 3])(
  'times out after fifteen seconds with %i confirmed photos and ignores the late pending result',
  (count) => {
    const run = session();
    run.lock();
    for (let i = 0; i < count; i++) run.capture(i * 300, luma(30 + i * 50));
    const pending = run.sample(count * 300, luma(220))!;
    expect(pending).not.toBeNull();
    run.dispatch({ type: 'tick', timestampMs: 14999 });
    expect(run.state().phase).toBe('capturing');
    run.dispatch({ type: 'tick', timestampMs: 15000 });
    expect(run.state().phase).toBe(count === 3 ? 'done' : 'failed');
    run.result(pending.requestId);
    expect(run.state().keyframes).toHaveLength(count);
  },
);

it('does not let a response from a reset session complete the next session', () => {
  const run = session();
  run.lock();
  const previous = run.sample(0)!;
  run.dispatch({ type: 'reset' });
  expect(run.state().phase).toBe('idle');
  run.lock();
  const current = run.sample(0)!;
  expect(current.requestId).toBeGreaterThan(previous.requestId);
  run.result(previous.requestId);
  expect(run.state().keyframes).toHaveLength(0);
  run.result(current.requestId);
  expect(run.state().keyframes).toEqual([current]);
});
