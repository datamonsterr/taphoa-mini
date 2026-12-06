import {
  useCallback,
  useEffect,
  useRef,
  useState,
  type RefObject,
} from 'react';

import type { Size } from '@/lib/bbox';

import { discardProbePhoto, takePhoto, type PictureTaker } from '../capture';
import type { Photo } from '../scanReducer';
import {
  createVideoEnrollState,
  reduceVideoEnroll,
  type VideoEnrollAction,
  type VideoEnrollFrame,
  type VideoEnrollState,
} from './capture';
import { boxCenter, type Point } from './geometry';

const DEFAULT_VIDEO_SEARCH_LIMIT_MS = 4_000;

/** A positive integer overrides the default; anything else (unset, empty, NaN, <= 0) keeps it. */
export function parseSearchLimit(raw: string | undefined): number {
  const value = Number(raw);
  return raw !== undefined &&
    raw.trim() !== '' &&
    Number.isInteger(value) &&
    value > 0
    ? value
    : DEFAULT_VIDEO_SEARCH_LIMIT_MS;
}

// Expo inlines EXPO_PUBLIC_* only for this static access. Only the Android E2E build sets it.
export const VIDEO_SEARCH_LIMIT_MS = parseSearchLimit(
  process.env.EXPO_PUBLIC_VIDEO_SEARCH_LIMIT_MS,
);
const TICK_MS = 100;

export type CameraVideoFrame = {
  detections: VideoEnrollFrame['detections'];
  size: Size;
};

type Keyframe = { photo: Photo; center: Point; frameSize: Size };
type Session = {
  startedAt: number;
  state: VideoEnrollState;
  frameSize: Size;
  photos: Map<number, Keyframe>;
  timer: ReturnType<typeof setInterval>;
  resolve: (keyframes: Keyframe[] | null) => void;
};

const noFrame = { width: 0, height: 0 };

function finishSession(run: Session, keep: readonly number[] = []) {
  clearInterval(run.timer);
  const selected = keep.flatMap((id) => {
    const keyframe = run.photos.get(id);
    return keyframe ? [keyframe] : [];
  });
  for (const [id, { photo }] of run.photos) {
    if (!keep.includes(id)) discardProbePhoto(photo.uri);
  }
  run.resolve(selected.length ? selected : null);
}

/** Drive T3 from a single RN monotonic clock, including when no camera frames arrive. */
export function useVideoKeyframes(cameraRef: RefObject<PictureTaker | null>) {
  const session = useRef<Session | null>(null);
  const [video, setVideo] = useState<{
    state: VideoEnrollState;
    frameSize: Size;
  } | null>(null);

  const cancel = useCallback(() => {
    const run = session.current;
    if (!run) return;
    session.current = null;
    finishSession(run);
    setVideo(null);
  }, []);

  useEffect(
    () => () => {
      const run = session.current;
      session.current = null;
      if (run) finishSession(run);
    },
    [],
  );

  const advance = useCallback(
    function advance(run: Session, action: VideoEnrollAction) {
      if (session.current !== run) return;
      const previous = run.state;
      if (
        previous.phase === 'searching' &&
        'timestampMs' in action &&
        action.timestampMs - run.startedAt >= VIDEO_SEARCH_LIMIT_MS
      ) {
        console.info('enroll.video_fallback', { reason: 'search_timeout' });
        cancel();
        return;
      }
      const { state, takeKeyframe } = reduceVideoEnroll(previous, action);
      run.state = state;
      if (state.phase === 'done' || state.phase === 'failed') {
        if (state.phase === 'failed') {
          console.info('enroll.video_fallback', {
            reason: 'insufficient_keyframes',
            keyframe_count: state.keyframes.length,
          });
        }
        session.current = null;
        finishSession(
          run,
          state.phase === 'done'
            ? state.keyframes.map(({ requestId }) => requestId)
            : [],
        );
        setVideo(null);
        return;
      }
      if (
        action.type !== 'tick' ||
        state.lockedObject !== previous.lockedObject ||
        state.detections.length !== previous.detections.length
      ) {
        setVideo({ state, frameSize: run.frameSize });
      }
      if (!takeKeyframe) return;

      const { requestId, box } = takeKeyframe;
      const frameSize = run.frameSize;
      void takePhoto(cameraRef.current, { shutterSound: false }).then(
        (photo) => {
          if (session.current !== run) {
            discardProbePhoto(photo.uri);
            return;
          }
          run.photos.set(requestId, {
            photo,
            center: boxCenter(box),
            frameSize,
          });
          advance(run, { type: 'captureResult', requestId, captured: true });
        },
        (error: unknown) => {
          console.warn('enroll.video_keyframe_failed', error);
          advance(run, { type: 'captureResult', requestId, captured: false });
        },
      );
    },
    [cameraRef, cancel],
  );

  const start = useCallback(
    () =>
      new Promise<Keyframe[] | null>((resolve) => {
        const state = reduceVideoEnroll(createVideoEnrollState(), {
          type: 'start',
        }).state;
        const run: Session = {
          startedAt: performance.now(),
          state,
          frameSize: noFrame,
          photos: new Map(),
          resolve,
          timer: setInterval(
            () =>
              advance(run, { type: 'tick', timestampMs: performance.now() }),
            TICK_MS,
          ),
        };
        session.current = run;
        setVideo({ state, frameSize: noFrame });
      }),
    [advance],
  );

  const onFrame = useCallback(
    ({ detections, size }: CameraVideoFrame) => {
      const run = session.current;
      if (!run) return;
      run.frameSize = size;
      advance(run, {
        type: 'frame',
        timestampMs: performance.now(),
        detections,
      });
    },
    [advance],
  );

  const onTap = useCallback(
    (point: Point) => {
      const run = session.current;
      if (run)
        advance(run, { type: 'tap', timestampMs: performance.now(), point });
    },
    [advance],
  );

  return { video, start, cancel, onFrame, onTap };
}
