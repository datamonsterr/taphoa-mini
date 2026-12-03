import { useCallback, useEffect, useRef, useState } from 'react';

import type {
  DetectedObject,
  ObjectBox,
} from './vision/objectDetectionGeometry';

export type AutoCaptureFrame = {
  objects: DetectedObject[];
  timestampMs: number;
  sharpness?: number;
};

type Options = {
  enabled: boolean;
  onCapture: () => void | false | Promise<void | false>;
  onSceneCleared?: () => void;
  stabilityMs?: number;
  minStableFrames?: number;
  minAbsentFrames?: number;
  cooldownMs?: number;
  sharpnessFloor?: number;
  motionThreshold?: number;
  sceneChangeThreshold?: number;
};

type Status = 'idle' | 'stabilizing' | 'capturing' | 'cooldown';
type Progress = { status: Status; stableProgress: number };

export const AUTO_CAPTURE_DEFAULTS = {
  stabilityMs: 650,
  minStableFrames: 3,
  minAbsentFrames: 3,
  cooldownMs: 2500,
  sharpnessFloor: 0.15,
  motionThreshold: 0.045,
  sceneChangeThreshold: 0.12,
};

type StableWindow = {
  anchor: AutoCaptureFrame;
  previous: AutoCaptureFrame;
  count: number;
};

const idle: Progress = { status: 'idle', stableProgress: 0 };

const comparePositions = (a: DetectedObject, b: DetectedObject) =>
  a.box.x - b.box.x || a.box.y - b.box.y;

function sorted(objects: readonly DetectedObject[]) {
  return [...objects].sort((a, b) => {
    if (a.trackingId != null || b.trackingId != null) {
      if (a.trackingId == null) return 1;
      if (b.trackingId == null) return -1;
      if (a.trackingId !== b.trackingId) return a.trackingId - b.trackingId;
    }
    return comparePositions(a, b);
  });
}

function boxDelta(a: ObjectBox, b: ObjectBox) {
  const x = a.x + a.width / 2 - (b.x + b.width / 2);
  const y = a.y + a.height / 2 - (b.y + b.height / 2);
  return Math.max(
    Math.abs(x) + Math.abs(y),
    Math.abs(a.width - b.width) + Math.abs(a.height - b.height),
  );
}

/** Maximum normalized displacement across corresponding object centers and dimensions. */
export function motionDelta(
  a: readonly DetectedObject[],
  b: readonly DetectedObject[],
) {
  if (a.length !== b.length) return Infinity;
  const left: DetectedObject[] = [];
  const right = [...b];
  let trackedDelta = 0;
  for (const object of a) {
    const track = object.trackingId;
    const index =
      track == null
        ? -1
        : right.findIndex((other) => other.trackingId === track);
    if (index < 0) {
      left.push(object);
      continue;
    }
    const [other] = right.splice(index, 1);
    trackedDelta = Math.max(trackedDelta, boxDelta(object.box, other!.box));
  }
  right.sort(comparePositions);
  return left.sort(comparePositions).reduce((delta, object, index) => {
    const other = right[index]!;
    if (
      object.trackingId != null &&
      other.trackingId != null &&
      object.trackingId !== other.trackingId
    ) {
      return Infinity;
    }
    return Math.max(delta, boxDelta(object.box, other.box));
  }, trackedDelta);
}

export function sceneSignature(
  objects: readonly DetectedObject[],
  step = 0.01,
) {
  const boxes = sorted(objects).map(
    ({ trackingId, box: { x, y, width, height } }) => [
      trackingId,
      ...[x, y, width, height].map((value) => Math.round(value / step)),
    ],
  );
  return JSON.stringify([objects.length, boxes]);
}

export function sceneChanged(
  previous: readonly DetectedObject[],
  current: readonly DetectedObject[],
  threshold: number,
) {
  if (threshold > 0) {
    const step = Math.min(0.01, threshold / 4);
    if (sceneSignature(previous, step) === sceneSignature(current, step))
      return false;
  }
  return motionDelta(previous, current) > threshold;
}

const reliable = (frame: AutoCaptureFrame, sharpnessFloor: number) =>
  Number.isFinite(frame.timestampMs) &&
  (frame.sharpness === undefined || frame.sharpness >= sharpnessFloor);

export function advanceStability(
  previous: StableWindow | null,
  frame: AutoCaptureFrame,
  motionThreshold: number,
  sharpnessFloor: number,
): StableWindow | null {
  if (!frame.objects.length || !reliable(frame, sharpnessFloor)) {
    return null;
  }
  if (
    !previous ||
    frame.timestampMs < previous.previous.timestampMs ||
    motionDelta(previous.previous.objects, frame.objects) > motionThreshold ||
    motionDelta(previous.anchor.objects, frame.objects) > motionThreshold
  )
    return { anchor: frame, previous: frame, count: 1 };
  if (frame.timestampMs === previous.previous.timestampMs) return previous;
  return { ...previous, previous: frame, count: previous.count + 1 };
}

export function useAutoCapture(options: Options) {
  const config = useRef(options);
  const [progress, setProgress] = useState<Progress>(idle);
  const mounted = useRef(true);
  const window = useRef<StableWindow | null>(null);
  const captured = useRef<DetectedObject[] | null>(null);
  const absentFrames = useRef(0);
  const pending = useRef(false);
  const sceneGeneration = useRef(0);
  const cooldownUntil = useRef(0);
  const timer = useRef<ReturnType<typeof setTimeout> | undefined>(undefined);

  const publish = useCallback((status: Status, stableProgress: number) => {
    if (mounted.current) {
      setProgress((previous) =>
        previous.status === status && previous.stableProgress === stableProgress
          ? previous
          : { status, stableProgress },
      );
    }
  }, []);

  useEffect(() => {
    config.current = options;
    if (!options.enabled) {
      window.current = null;
      absentFrames.current = 0;
      if (!pending.current && Date.now() >= cooldownUntil.current)
        publish('idle', 0);
    }
  }, [options, publish]);
  useEffect(() => {
    mounted.current = true;
    return () => {
      mounted.current = false;
      clearTimeout(timer.current);
    };
  }, []);

  const resetScene = useCallback(() => {
    sceneGeneration.current += 1;
    captured.current = null;
    window.current = null;
    absentFrames.current = 0;
    if (!pending.current && Date.now() >= cooldownUntil.current)
      publish('idle', 0);
  }, [publish]);

  const onFrame = useCallback(
    (frame: AutoCaptureFrame) => {
      const active = config.current;
      if (!active.enabled) return;
      const {
        stabilityMs = AUTO_CAPTURE_DEFAULTS.stabilityMs,
        minStableFrames = AUTO_CAPTURE_DEFAULTS.minStableFrames,
        minAbsentFrames = AUTO_CAPTURE_DEFAULTS.minAbsentFrames,
        cooldownMs = AUTO_CAPTURE_DEFAULTS.cooldownMs,
        sharpnessFloor = AUTO_CAPTURE_DEFAULTS.sharpnessFloor,
        motionThreshold = AUTO_CAPTURE_DEFAULTS.motionThreshold,
        sceneChangeThreshold = AUTO_CAPTURE_DEFAULTS.sceneChangeThreshold,
      } = active;
      const cooling = Date.now() < cooldownUntil.current;
      if (!frame.objects.length && Number.isFinite(frame.timestampMs)) {
        window.current = null;
        absentFrames.current += 1;
        if (absentFrames.current === minAbsentFrames) {
          sceneGeneration.current += 1;
          captured.current = null;
          active.onSceneCleared?.();
        }
        if (!pending.current) publish(cooling ? 'cooldown' : 'idle', 0);
        return;
      }
      absentFrames.current = 0;
      if (pending.current) return;
      if (!reliable(frame, sharpnessFloor)) {
        window.current = null;
        publish(cooling ? 'cooldown' : 'idle', 0);
        return;
      }
      if (
        captured.current &&
        !sceneChanged(captured.current, frame.objects, sceneChangeThreshold)
      ) {
        window.current = null;
        publish(cooling ? 'cooldown' : 'idle', 0);
        return;
      }

      const stable = advanceStability(
        window.current,
        frame,
        motionThreshold,
        sharpnessFloor,
      );
      window.current = stable;
      if (cooling || !stable) {
        publish(cooling ? 'cooldown' : 'idle', 0);
        return;
      }
      const elapsed = frame.timestampMs - stable.anchor.timestampMs;
      const fraction = Math.min(
        1,
        stabilityMs > 0 ? elapsed / stabilityMs : 1,
        stable.count / Math.max(1, minStableFrames),
      );
      if (fraction < 1) {
        publish('stabilizing', fraction);
        return;
      }

      pending.current = true;
      window.current = null;
      const scene = sceneGeneration.current;
      clearTimeout(timer.current);
      publish('capturing', 1);
      void (async () => {
        try {
          const result = await active.onCapture();
          if (result !== false && sceneGeneration.current === scene)
            captured.current = frame.objects;
        } catch {
          // Retry a failed capture whenever the cooldown and stability gates next pass.
        } finally {
          pending.current = false;
          cooldownUntil.current = Date.now() + cooldownMs;
          if (mounted.current) {
            publish(cooldownMs > 0 ? 'cooldown' : 'idle', 0);
            if (cooldownMs > 0)
              timer.current = setTimeout(() => publish('idle', 0), cooldownMs);
          }
        }
      })();
    },
    [publish],
  );

  return { ...(options.enabled ? progress : idle), onFrame, resetScene };
}
