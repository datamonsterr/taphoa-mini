import {
  CAPTURE_LIMIT_MS,
  COVERAGE_TARGET,
  DEFAULT_KEYFRAMES,
  EVALUATE_MS,
  MIN_KEYFRAMES,
  clampKeyframeCount,
  keyframeCoverage,
  laplacianVariance,
  passesSharpnessFloor,
  selectKeyframes,
  viewChanged,
  type KeyframeCandidate,
  type KeyframeRequest,
  type KeyframeSample,
} from './enrollment';
import {
  isScreenBox,
  selectBoxAtPoint,
  type DetectedObject,
  type Point,
} from './geometry';
import {
  STEADY_MS,
  TRACK_LOST_MS,
  isSteadyTarget,
  selectAutoLockTarget,
  trackLockedObject,
  type ObjectTrack,
} from './tracker';

type FrameDetection = DetectedObject & { luma?: readonly number[] };

/** Luma, when supplied, belongs to this detection's box in this frame. */
export type VideoEnrollFrame = {
  timestampMs: number;
  detections: readonly FrameDetection[];
};

export type VideoEnrollPhase =
  'idle' | 'searching' | 'locked' | 'capturing' | 'done' | 'failed';

export type VideoEnrollState = {
  phase: VideoEnrollPhase;
  targetCount: number;
  detections: readonly DetectedObject[];
  lockedObject: DetectedObject | null;
  /** When done, return these confirmed shots in this order to the references pipeline. */
  keyframes: readonly KeyframeRequest[];
  coverage: number;
  lastTimestampMs: number;
  lastFrameMs: number;
  steady: { first: DetectedObject; sinceMs: number } | null;
  track: ObjectTrack | null;
  lockedAtMs: number;
  lastEvaluationMs: number;
  nextRequestId: number;
  pending: KeyframeCandidate | null;
  frontView: KeyframeSample | null;
  candidates: readonly KeyframeCandidate[];
};

export type VideoEnrollAction =
  | { type: 'start' }
  | { type: 'reset' }
  | ({ type: 'frame' } & VideoEnrollFrame)
  | { type: 'tap'; point: Point; timestampMs: number }
  | { type: 'tick'; timestampMs: number }
  | { type: 'captureResult'; requestId: number; captured: boolean };

export type VideoEnrollTransition = {
  state: VideoEnrollState;
  /** One-shot decision. Take the photo now and acknowledge it with a captureResult action. */
  takeKeyframe: KeyframeRequest | null;
};

export function createVideoEnrollState(
  targetCount = DEFAULT_KEYFRAMES,
): VideoEnrollState {
  return {
    phase: 'idle',
    targetCount: clampKeyframeCount(targetCount),
    detections: [],
    lockedObject: null,
    keyframes: [],
    coverage: 0,
    lastTimestampMs: -Infinity,
    lastFrameMs: -Infinity,
    steady: null,
    track: null,
    lockedAtMs: 0,
    lastEvaluationMs: -Infinity,
    nextRequestId: 1,
    pending: null,
    frontView: null,
    candidates: [],
  };
}

function toRequest({
  requestId,
  timestampMs,
  box,
  sharpness,
}: KeyframeCandidate): KeyframeRequest {
  return { requestId, timestampMs, box, sharpness };
}

function lock(
  state: VideoEnrollState,
  { trackingId, box }: DetectedObject,
  timestampMs: number,
): VideoEnrollState {
  const object = { trackingId, box };
  return {
    ...state,
    phase: 'locked',
    detections: [],
    steady: null,
    lockedObject: object,
    track: { object, seenAtMs: state.lastFrameMs },
    lockedAtMs: timestampMs,
  };
}

function finish(state: VideoEnrollState): VideoEnrollState {
  return {
    ...state,
    phase: state.keyframes.length >= MIN_KEYFRAMES ? 'done' : 'failed',
    pending: null,
    lockedObject: null,
    track: null,
  };
}

function recordCapture(
  state: VideoEnrollState,
  action: Extract<VideoEnrollAction, { type: 'captureResult' }>,
): VideoEnrollState {
  const { pending, frontView } = state;
  if (!pending || pending.requestId !== action.requestId) return state;
  if (!action.captured) return { ...state, pending: null };

  const candidates =
    frontView && !viewChanged(pending, frontView)
      ? [pending, ...state.candidates.slice(1)]
      : [...state.candidates, pending];
  const kept = selectKeyframes(candidates, state.targetCount);
  const coverage = keyframeCoverage(kept, state.targetCount);
  const captured: VideoEnrollState = {
    ...state,
    phase: 'capturing',
    pending: null,
    frontView: frontView ?? pending,
    candidates,
    keyframes: kept.map(toRequest),
    coverage,
  };
  return kept.length === state.targetCount && coverage >= COVERAGE_TARGET
    ? finish(captured)
    : captured;
}

function evaluateFrame(
  state: VideoEnrollState,
  object: FrameDetection | null,
  timestampMs: number,
): VideoEnrollTransition {
  if (
    !object?.luma ||
    state.pending ||
    timestampMs - state.lastEvaluationMs < EVALUATE_MS
  ) {
    return { state, takeKeyframe: null };
  }

  const evaluated = { ...state, lastEvaluationMs: timestampMs };
  const sharpness = laplacianVariance(object.luma);
  if (!passesSharpnessFloor(sharpness))
    return { state: evaluated, takeKeyframe: null };

  const sample = { box: object.box, luma: object.luma };
  const { frontView, candidates } = state;
  const isFrontView = frontView && !viewChanged(sample, frontView);
  // A sharper version of the locked view replaces its photo in place.
  const accept = isFrontView
    ? sharpness > candidates[0]!.sharpness
    : candidates.every((candidate) => viewChanged(sample, candidate));
  if (!accept) return { state: evaluated, takeKeyframe: null };

  const pending = {
    ...sample,
    luma: [...sample.luma],
    sharpness,
    timestampMs,
    requestId: state.nextRequestId,
  };
  return {
    state: { ...evaluated, pending, nextRequestId: state.nextRequestId + 1 },
    takeKeyframe: toRequest(pending),
  };
}

function observeFrame(
  state: VideoEnrollState,
  { timestampMs, detections }: VideoEnrollFrame,
): VideoEnrollTransition {
  const objects = detections.filter((object) => isScreenBox(object.box));
  const observed = { ...state, lastFrameMs: timestampMs };
  if (state.phase === 'searching') {
    const target = selectAutoLockTarget(objects);
    const searching = { ...observed, detections: objects };
    if (!target)
      return { state: { ...searching, steady: null }, takeKeyframe: null };
    const steady =
      state.steady &&
      timestampMs - state.lastFrameMs < TRACK_LOST_MS &&
      isSteadyTarget(state.steady.first, target)
        ? state.steady
        : { first: target, sinceMs: timestampMs };
    if (timestampMs - steady.sinceMs < STEADY_MS) {
      return { state: { ...searching, steady }, takeKeyframe: null };
    }
    return evaluateFrame(
      lock(searching, target, timestampMs),
      target,
      timestampMs,
    );
  }

  if (!state.track) return { state: observed, takeKeyframe: null };
  const match = trackLockedObject(state.track, objects, timestampMs);
  if (match.status !== 'visible') {
    return {
      state: {
        ...observed,
        lockedObject: match.status === 'lost' ? null : state.lockedObject,
      },
      takeKeyframe: null,
    };
  }
  return evaluateFrame(
    { ...observed, track: match.track, lockedObject: match.track.object },
    match.object,
    timestampMs,
  );
}

/** Frame, tick and tap timestamps must use the same millisecond clock. */
export function reduceVideoEnroll(
  state: VideoEnrollState,
  action: VideoEnrollAction,
): VideoEnrollTransition {
  if (action.type === 'start' || action.type === 'reset') {
    return {
      state: {
        ...createVideoEnrollState(state.targetCount),
        phase: action.type === 'start' ? 'searching' : 'idle',
        nextRequestId: state.nextRequestId,
      },
      takeKeyframe: null,
    };
  }
  if (action.type === 'captureResult') {
    return { state: recordCapture(state, action), takeKeyframe: null };
  }
  if (
    state.phase === 'idle' ||
    state.phase === 'done' ||
    state.phase === 'failed' ||
    !Number.isFinite(action.timestampMs) ||
    action.timestampMs < state.lastTimestampMs
  ) {
    return { state, takeKeyframe: null };
  }

  const { timestampMs } = action;
  const current = { ...state, lastTimestampMs: timestampMs };
  const searching = state.phase === 'searching';
  if (!searching && timestampMs - state.lockedAtMs >= CAPTURE_LIMIT_MS) {
    return { state: finish(current), takeKeyframe: null };
  }
  if (action.type === 'frame') return observeFrame(current, action);

  if (searching && timestampMs - state.lastFrameMs >= TRACK_LOST_MS) {
    return {
      state: { ...current, detections: [], steady: null },
      takeKeyframe: null,
    };
  }
  if (action.type === 'tap' && searching) {
    const target = selectBoxAtPoint(state.detections, action.point);
    return {
      state: target ? lock(current, target, timestampMs) : current,
      takeKeyframe: null,
    };
  }
  if (state.track && timestampMs - state.track.seenAtMs >= TRACK_LOST_MS) {
    return {
      state: { ...current, lockedObject: null },
      takeKeyframe: null,
    };
  }
  return { state: current, takeKeyframe: null };
}

export function getVideoEnrollPrompt(state: VideoEnrollState) {
  if (state.phase === 'idle') return null;
  if (state.phase === 'done') return 'videoEnrollDone';
  if (state.phase === 'failed') return 'videoEnrollFailed';
  if (state.phase === 'searching' && state.steady) return 'videoEnrollHold';
  if (!state.lockedObject) return 'videoEnrollCenter';
  return state.phase === 'locked' ? 'videoEnrollHold' : 'videoEnrollRotate';
}
