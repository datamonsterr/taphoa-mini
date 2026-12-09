import { onlineManager } from '@tanstack/react-query';
import {
  useCallback,
  useEffect,
  useRef,
  useState,
  type RefObject,
} from 'react';
import { Alert } from 'react-native';

import { isApiError } from '@/lib/api';
import { downsizeForUpload } from '@/lib/api/downsize';
import { segmentPoints, uploadImage } from '@/lib/api/images';
import { mapBox, type Size } from '@/lib/bbox';
import { newUuid } from '@/lib/uuid';

import { discardProbePhoto, takePhoto, type PictureTaker } from './capture';
import type { Photo } from './scanReducer';
import {
  cancelOneTrip,
  centerPoint,
  markOneTripStart,
  markVideoCaptureFinished,
  ONE_TRIP_ANGLE_TIPS,
  ONE_TRIP_GAP_MS,
  ONE_TRIP_SHOTS,
} from './oneTrip';
import { quickPhotoAlert } from './quickEnrollParts';
import { useQuickEnrollStore } from './quickEnroll';
import type { Point } from './videoEnroll/geometry';
import { useVideoKeyframes } from './videoEnroll/useVideoKeyframes';

type Args = {
  cameraRef: RefObject<PictureTaker | null>;
  canEnroll: boolean;
  cameraReady: boolean;
  focused: boolean;
  videoAvailable?: boolean;
  onVideoStart?: () => void;
  /** All angles are taken (their cut-outs may still be on the way): open the sheet. */
  onCaptured: () => void;
};

function sleep(ms: number, signal: AbortSignal) {
  return new Promise<void>((resolve) => {
    const wake = () => {
      clearTimeout(timer);
      signal.removeEventListener('abort', wake);
      resolve();
    };
    const timer = setTimeout(wake, ms);
    if (signal.aborted) wake();
    else signal.addEventListener('abort', wake, { once: true });
  });
}

function waitForOnline(signal: AbortSignal): Promise<void> {
  if (signal.aborted || onlineManager.isOnline()) return Promise.resolve();
  return new Promise((resolve) => {
    const wake = () => {
      unsubscribe();
      signal.removeEventListener('abort', wake);
      resolve();
    };
    const unsubscribe = onlineManager.subscribe((online) => {
      if (online) wake();
    });
    signal.addEventListener('abort', wake, { once: true });
  });
}

/** The backend answers 503 at once while its single inference slot is taken (a scan, a cut-out). */
const BUSY_TRIES = 4;
const BUSY_WAIT_MS = 400;
const MAX_RESIZES = 2;

async function resizePhoto(
  photo: Photo,
  pending: Set<Promise<unknown>>,
  signal: AbortSignal,
) {
  while (pending.size >= MAX_RESIZES && !signal.aborted)
    await Promise.race(pending);
  if (signal.aborted) return;
  const job = downsizeForUpload(photo.uri, photo.width, photo.height);
  const settled = job.catch(() => undefined);
  pending.add(settled);
  try {
    return await job;
  } finally {
    pending.delete(settled);
  }
}

async function segmentWithRetry(
  imageId: string,
  point: ReturnType<typeof centerPoint>,
  signal: AbortSignal,
) {
  for (let attempt = 1; ; attempt++) {
    await waitForOnline(signal);
    if (signal.aborted) return;
    try {
      return await segmentPoints(
        { image_id: imageId, points: [point] },
        signal,
      );
    } catch (error) {
      if (attempt >= BUSY_TRIES || !isApiError(error) || error.status !== 503)
        throw error;
      await sleep(error.retryAfterMs ?? BUSY_WAIT_MS * attempt, signal);
    }
  }
}

/**
 * One-trip capture: one press takes `ONE_TRIP_SHOTS` photos `ONE_TRIP_GAP_MS` apart. Each photo
 * uploads and is cut out from a centre point in the background, so the sheet opens as soon as
 * the last photo is taken and the seller says the name and price while the cut-outs finish.
 */
export function useOneTripCapture({
  cameraRef,
  canEnroll,
  cameraReady,
  focused,
  videoAvailable,
  onVideoStart,
  onCaptured,
}: Args) {
  const dispatch = useQuickEnrollStore((s) => s.dispatch);
  const [capturing, setCapturing] = useState(false);
  const [preparingPhotos, setPreparingPhotos] = useState(false);
  const [stillCount, setStillCount] = useState(0);
  const capturingRef = useRef(false);
  const {
    video,
    start: startVideo,
    cancel: cancelVideo,
    onFrame: onVideoFrame,
    onTap: onVideoTap,
  } = useVideoKeyframes(cameraRef);
  const activeCapture = useRef<AbortController | null>(null);
  // Native resizes may finish after cancellation. Keep their slots across shutter presses.
  const pendingResizes = useRef(new Set<Promise<unknown>>());
  // Hold the inference slot until the transport settles, even when the capture is cancelled.
  const segmentSlot = useRef<Promise<unknown>>(Promise.resolve());
  const captured = useRef(onCaptured);
  useEffect(() => {
    captured.current = onCaptured;
  });

  const cancel = useCallback(() => {
    activeCapture.current?.abort();
    cancelVideo();
    capturingRef.current = false;
    setCapturing(false);
    setPreparingPhotos(false);
    cancelOneTrip();
  }, [cancelVideo]);

  useEffect(
    () => () => {
      activeCapture.current?.abort();
      cancelOneTrip();
    },
    [],
  );
  useEffect(() => {
    // Focus loss drops the capture in flight and its late answers.
    // eslint-disable-next-line react-hooks/set-state-in-effect
    if (!focused) cancel();
  }, [focused, cancel]);

  const start = useCallback(async () => {
    if (!canEnroll || !cameraReady || !focused || capturingRef.current) return;
    activeCapture.current?.abort();
    const controller = new AbortController();
    activeCapture.current = controller;
    const { signal } = controller;
    const files = new Set<string>();
    const discard = (uri: string) => {
      if (files.delete(uri)) discardProbePhoto(uri);
    };
    signal.addEventListener('abort', () => files.forEach(discard), {
      once: true,
    });

    markOneTripStart();
    capturingRef.current = true;
    setStillCount(0);
    setCapturing(true);
    const jobs: Promise<boolean>[] = [];

    async function process(
      photo: Photo,
      tracked?: { center: Point; frameSize: Size },
      previous?: Promise<unknown>,
    ): Promise<boolean> {
      files.add(photo.uri);
      let downsized: Photo | undefined;
      try {
        downsized = await resizePhoto(photo, pendingResizes.current, signal);
        if (!downsized) return true;
        if (signal.aborted) {
          if (downsized.uri !== photo.uri) discardProbePhoto(downsized.uri);
          return true;
        }
        files.add(downsized.uri);
        if (downsized.uri !== photo.uri) discard(photo.uri);
        await waitForOnline(signal);
        if (signal.aborted) return true;
        const image = await uploadImage(
          { uri: downsized.uri, name: 'enrollment.jpg', type: 'image/jpeg' },
          'enrollment',
          signal,
        );
        if (signal.aborted) return true;
        await previous;
        if (signal.aborted) return true;
        const point = tracked
          ? trackedPoint(tracked.center, tracked.frameSize, downsized)
          : centerPoint(downsized.width, downsized.height);
        const turn = segmentSlot.current.then(() =>
          segmentWithRetry(image.id, point, signal),
        );
        segmentSlot.current = turn.catch(() => undefined);
        const result = await turn;
        if (!result || signal.aborted) return true;
        const id = newUuid();
        dispatch({
          type: 'auto',
          shot: {
            id,
            ...downsized,
            imageId: image.id,
            points: [point],
            mask: {
              width: result.mask.width,
              height: result.mask.height,
              pngBase64: result.mask.png_base64,
            },
            bbox: result.bbox as [number, number, number, number],
            cutoutImageId: result.cutout_image_id,
            ...(tracked && { videoKeyframe: true }),
          },
        });
        if (useQuickEnrollStore.getState().shots.some((shot) => shot.id === id))
          files.delete(downsized.uri);
        return true;
      } catch (error) {
        if (signal.aborted) return true;
        console.warn('one_trip.photo_failed', error);
        return false;
      } finally {
        discard(photo.uri);
        if (downsized) discard(downsized.uri);
      }
    }

    if (videoAvailable) onVideoStart?.();
    const keyframes = videoAvailable ? await startVideo() : null;
    if (signal.aborted) {
      keyframes?.forEach(({ photo }) => discardProbePhoto(photo.uri));
      return;
    }
    try {
      // Resize and upload independently, then cut out and dispatch in capture order.
      let previous = Promise.resolve<unknown>(undefined);
      if (keyframes) {
        markVideoCaptureFinished();
        for (const keyframe of keyframes) {
          const job = process(keyframe.photo, keyframe, previous);
          jobs.push(job);
          previous = previous.then(() => job);
        }
      }
      setStillCount(jobs.length);
      while (jobs.length < ONE_TRIP_SHOTS) {
        if (jobs.length > 0) await sleep(ONE_TRIP_GAP_MS, signal);
        if (signal.aborted) return;
        const photo = await takePhoto(cameraRef.current, {
          shutterSound: false,
        });
        if (signal.aborted) {
          discardProbePhoto(photo.uri);
          return;
        }
        const job = process(photo, undefined, previous);
        jobs.push(job);
        setStillCount(jobs.length);
        previous = previous.then(() => job);
      }
    } catch (error) {
      if (signal.aborted) return;
      controller.abort();
      capturingRef.current = false;
      setCapturing(false);
      cancelOneTrip();
      const { title, message } = quickPhotoAlert('capture', error);
      Alert.alert(title, message);
      return;
    }
    setPreparingPhotos(true);
    setCapturing(false);
    captured.current();
    const results = await Promise.all(jobs);
    if (signal.aborted) return;
    activeCapture.current = null;
    capturingRef.current = false;
    setPreparingPhotos(false);
    if (results.includes(false))
      Alert.alert(
        'Có ảnh chưa tách được',
        'Bấm ô máy ảnh trong bảng để chụp thêm góc.',
      );
    return true;
  }, [
    canEnroll,
    cameraReady,
    focused,
    cameraRef,
    dispatch,
    startVideo,
    videoAvailable,
    onVideoStart,
  ]);

  const frameCount = video?.state.keyframes.length ?? stillCount;
  const angleStage = Math.min(
    ONE_TRIP_ANGLE_TIPS.length - 1,
    Math.floor((frameCount * ONE_TRIP_ANGLE_TIPS.length) / ONE_TRIP_SHOTS),
  );
  return {
    oneTripCapturing: capturing,
    preparingPhotos,
    frameCount,
    angleStage,
    startOneTrip: start,
    stopOneTrip: cancel,
    video,
    onVideoFrame,
    onVideoTap,
  };
}

/** A narrower camera stream is centered within the uncropped still photo. */
function trackedPoint(center: Point, frame: Size, image: Size) {
  const { x, y } = mapBox(
    [center.x * frame.width, center.y * frame.height, 0, 0],
    frame,
    image,
    'contain',
  );
  return {
    x: Math.min(image.width - 1, Math.round(x)),
    y: Math.min(image.height - 1, Math.round(y)),
    label: 1 as const,
  };
}
