import { onlineManager } from '@tanstack/react-query';
import {
  useCallback,
  useEffect,
  useRef,
  useState,
  type RefObject,
} from 'react';

import { createScan } from '@/lib/api/images';

import {
  discardProbePhoto,
  takePhoto,
  toUploadFile,
  type PictureTaker,
} from './capture';
import type { LiveScan } from './liveScanDetections';
import {
  logScanTiming,
  SCAN_FAILED_MESSAGE,
  SCAN_OFFLINE_MESSAGE,
  SCAN_SLOW_MESSAGE,
  SCAN_TIMEOUT_MS,
} from './scanFeedback';

export function useLiveCameraCapture({
  focused,
  ready,
  cameraRef,
  onCameraNotReady,
  onPrepare,
  onShutter,
  onScan,
  onReset,
}: {
  focused: boolean;
  ready: boolean;
  cameraRef: RefObject<PictureTaker | null>;
  onCameraNotReady: () => void;
  onPrepare: () => void;
  /** Fired once the scan is allowed to proceed, just before the photo is taken. */
  onShutter: () => void;
  onScan: (scan: LiveScan) => void;
  onReset: () => void;
}) {
  const [frozen, setFrozen] = useState<{
    uri: string;
    request: ReturnType<typeof createScan>;
  }>();
  const [stillScanning, setStillScanning] = useState(false);
  const stillPending = useRef(false);
  const [notice, setNotice] = useState('');
  const generation = useRef(0);
  useEffect(
    () => () => {
      generation.current += 1;
    },
    [],
  );
  useEffect(
    () => () => {
      if (frozen) {
        const discard = () => discardProbePhoto(frozen.uri);
        void frozen.request.then(discard, discard);
      }
    },
    [frozen],
  );

  const resetCapture = useCallback(() => {
    generation.current += 1;
    stillPending.current = false;
    setStillScanning(false);
    setFrozen(undefined);
    setNotice('');
    onReset();
  }, [onReset]);

  const capture = async () => {
    if (!focused || !ready || stillPending.current || frozen) return;
    stillPending.current = true;
    const mine = generation.current;
    const started = performance.now();
    let timeout: ReturnType<typeof setTimeout> | undefined;
    setStillScanning(true);
    setNotice('');
    onPrepare();
    try {
      if (
        !onlineManager.isOnline() ||
        (typeof navigator !== 'undefined' && navigator.onLine === false)
      ) {
        throw new Error(SCAN_OFFLINE_MESSAGE);
      }
      onShutter();
      const photo = await takePhoto(cameraRef.current, { shutterSound: false });
      if (mine !== generation.current) {
        discardProbePhoto(photo.uri);
        return;
      }
      onCameraNotReady();
      const request = createScan({ image: toUploadFile(photo), mode: 'multi' });
      setFrozen({ uri: photo.uri, request });
      const scan = await Promise.race([
        request,
        new Promise<never>((_, reject) => {
          timeout = setTimeout(
            () => reject(new Error(SCAN_SLOW_MESSAGE)),
            SCAN_TIMEOUT_MS,
          );
        }),
      ]);
      if (mine !== generation.current) return;
      logScanTiming(started, true, scan.detections.length);
      onScan({
        scan,
        imageSize: { width: photo.width, height: photo.height },
        visible: scan.detections,
        previous: new Map(),
        added: new Map(),
        products: new Map(),
      });
    } catch (error) {
      if (mine !== generation.current) return;
      logScanTiming(started, false, 0);
      const reason = error instanceof Error ? error.message : '';
      setNotice(
        reason === SCAN_OFFLINE_MESSAGE || reason === SCAN_SLOW_MESSAGE
          ? reason
          : SCAN_FAILED_MESSAGE,
      );
    } finally {
      clearTimeout(timeout);
      if (mine === generation.current) {
        stillPending.current = false;
        setStillScanning(false);
      }
    }
  };

  return { frozen, stillScanning, notice, setNotice, capture, resetCapture };
}
