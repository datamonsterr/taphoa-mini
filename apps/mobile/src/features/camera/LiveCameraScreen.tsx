import { onlineManager } from '@tanstack/react-query';
import { useCameraPermissions, type BarcodeScanningResult } from 'expo-camera';
import { Image } from 'expo-image';
import { useIsFocused, useRouter } from 'expo-router';
import { StatusBar } from 'expo-status-bar';
import { useCallback, useEffect, useRef, useState } from 'react';
import { Linking, Pressable, Text, View } from 'react-native';
import { GestureDetector, usePanGesture } from 'react-native-gesture-handler';
import { useSafeAreaInsets } from 'react-native-safe-area-context';

import { PostHogMaskView } from '@/components/ui/ReplayMask';
import { SheetDismissHandle } from '@/components/ui/Sheet';
import { shouldOpenInventory } from '@/components/camera/SwipeHandle';
import { useVoiceInput } from '@/features/assistant/voice/useVoiceInput';
import { useCanEnroll } from '@/features/auth/useMembership';
import { useWarmRecognition } from '@/features/recognition/useWarmRecognition';
import { useLookupBarcode, useUploadImage } from '@/lib/api';
import { createScan } from '@/lib/api/images';
import { formatVnd } from '@/lib/format';
import { useT } from '@/lib/i18n';
import { newUuid } from '@/lib/uuid';
import {
  cartLineKey,
  selectCount,
  selectTotal,
  useCartStore,
  type CartLine,
} from '@/stores/cart';
import { useSettingsStore } from '@/stores/settings';
import { space } from '@/theme';

import { CatalogSearch } from '../voice/CatalogSearch';
import type { DraftProduct } from '../voice/draft';
import { AgentChatOverlay } from './AgentChatOverlay';
import { LiveCameraControls } from './CameraControls';
import { CameraSegmentationOverlay } from './CameraSegmentationOverlay';
import {
  requestCameraSegmentation,
  type CameraPointSegmentation,
} from './cameraSegmentation';
import {
  discardProbePhoto,
  takePhoto,
  toUploadFile,
  type PictureTaker,
} from './capture';
import { styles } from './cameraStyles';
import {
  isNativeObjectDetectorAvailable,
  LivePreview,
  useNativeCameraEnabled,
} from './LivePreview';
import type { Detection } from '@/lib/api/types';
import type { ClientFeedbackEvent } from './liveMode';
import {
  detectionBbox,
  resolveLiveDetections,
  type LiveScan,
} from './liveScanDetections';
import { ONE_TRIP_ANGLE_TIPS, parseNamePrice } from './oneTrip';
import { PermissionPrompt } from './PermissionPrompt';
import { selectCurrent, useQuickEnrollStore } from './quickEnroll';
import { validBarcode } from './barcode';
import { QuickEnrollLayer } from './QuickEnrollLayer';
import { InteractiveTutorialOverlay } from '@/features/tutorial/InteractiveTutorialOverlay';
import {
  SegmentedCartList,
  type PendingCartDetection,
} from './SegmentedCartList';
import { strings } from './strings';
import { useLiveAgent } from './useLiveAgent';
import { useOneTripCapture } from './useOneTripCapture';
import { useQuickCapture } from './useQuickCapture';
import { UndoToast } from './UndoToast';
import { useBarcodeScanner } from './useBarcodeScanner';
import { useScanFeedback } from './useScanFeedback';
import {
  logScanTiming,
  SCAN_FAILED_MESSAGE,
  SCAN_OFFLINE_MESSAGE,
  SCAN_SLOW_MESSAGE,
  SCAN_TIMEOUT_MS,
} from './scanFeedback';
import { isVideoEnrollEnabled } from './videoEnroll/flags';
import { VideoEnrollOverlay } from './videoEnroll/VideoEnrollOverlay';

export type LiveCameraScreenProps = {
  fixture?: string;
  onFeedbackEdit?: (event: ClientFeedbackEvent) => void;
};

type Search = {
  query: string;
  item?: CartLine;
  detection?: PendingCartDetection;
};
type MissedItem = {
  id: string;
  segmentation: CameraPointSegmentation | null;
  productId?: string;
};
const noop = () => {};

function swapProduct(item: CartLine, product: DraftProduct) {
  useCartStore.setState((state) => {
    const current = state.lines.find(
      (line) => cartLineKey(line) === cartLineKey(item),
    );
    if (!current || current.productId === product.id) return state;
    const changed: CartLine = {
      ...current,
      productId: product.id,
      name: product.name,
      price: product.price,
      imageUrl: product.imageUrl,
      unitId: undefined,
      unitName: undefined,
      manual: false,
    };
    const existing = state.lines.find(
      (line) => cartLineKey(line) === cartLineKey(changed),
    );
    return {
      lines: state.lines.flatMap((line) =>
        line === current
          ? [{ ...changed, qty: changed.qty + (existing?.qty ?? 0) }]
          : line === existing
            ? []
            : [line],
      ),
    };
  });
}

const setQuantity = (item: CartLine, qty: number) => {
  useCartStore.setState((state) => ({
    lines: state.lines.map((line) =>
      cartLineKey(line) === cartLineKey(item) ? { ...line, qty } : line,
    ),
  }));
};

const removeProduct = (item: CartLine) =>
  useCartStore.getState().remove(cartLineKey(item));

/** Inverse of removing `qty` of `line`: bump a re-added line, else re-insert at its old slot. */
const restoreLine = (line: CartLine, index: number, qty: number) =>
  useCartStore.setState((state) => {
    const key = cartLineKey(line);
    if (state.lines.some((item) => cartLineKey(item) === key)) {
      return {
        lines: state.lines.map((item) =>
          cartLineKey(item) === key ? { ...item, qty: item.qty + qty } : item,
        ),
      };
    }
    const lines = [...state.lines];
    lines.splice(Math.min(index, lines.length), 0, { ...line, qty });
    return { lines };
  });

export function LiveCameraScreen({
  fixture,
  onFeedbackEdit,
}: LiveCameraScreenProps) {
  const t = useT(strings);
  const unnamed = t('unnamed');
  const router = useRouter();
  const insets = useSafeAreaInsets();
  const focused = useIsFocused();
  useWarmRecognition(focused);
  const [permission, requestPermission] = useCameraPermissions();
  const cameraRef = useRef<PictureTaker>(null);
  const scanningRef = useRef(false);
  const [scanningBarcode, setScanningBarcode] = useState(false);
  const [scannedBarcode, setScannedBarcode] = useState<string>();
  const [ready, setReady] = useState(false);
  const [frozen, setFrozen] = useState<{
    uri: string;
    request: ReturnType<typeof createScan>;
  }>();
  const [cartOpen, setCartOpen] = useState(false);
  const [tutorialStep, setTutorialStep] = useState(1);
  const tutorialCompleted = useSettingsStore(
    (state) => state.tutorialCompleted,
  );
  const setTutorialCompleted = useSettingsStore(
    (state) => state.setTutorialCompleted,
  );
  const [micStarting, setMicStarting] = useState(false);
  const [stillScanning, setStillScanning] = useState(false);
  const stillPending = useRef(false);
  const [holding, setHolding] = useState(false);
  const [viewSize, setViewSize] = useState({ width: 0, height: 0 });
  const [notice, setNotice] = useState('');
  const generation = useRef(0);
  const pendingRef = useRef<PendingCartDetection[]>([]);
  const [pending, setPending] = useState<PendingCartDetection[]>([]);
  const [latest, setLatest] = useState<LiveScan>();
  const [highlightedId, setHighlightedId] = useState<string>();
  const [missed, setMissed] = useState<MissedItem>();
  const [segmenting, setSegmenting] = useState(false);
  const segmentRequest = useRef<AbortController | null>(null);
  const clearSegmentation = useCallback(() => {
    segmentRequest.current?.abort();
    segmentRequest.current = null;
    setSegmenting(false);
    setMissed(undefined);
    setHighlightedId(undefined);
  }, []);
  const updatePending = useCallback((detections: PendingCartDetection[]) => {
    pendingRef.current = detections;
    setPending(detections);
  }, []);
  const clearScene = useCallback(() => {
    updatePending([]);
    setLatest(undefined);
    clearSegmentation();
  }, [clearSegmentation, updatePending]);
  const applyDetections = useCallback(
    (scene: LiveScan, preserveMissed?: string) => {
      const resolved = resolveLiveDetections(
        scene,
        scene.visible,
        true,
        unnamed,
      );
      const { add } = useCartStore.getState();
      resolved.cart.forEach(add);
      updatePending([
        ...resolved.pending,
        ...pendingRef.current.filter(({ id }) => id === preserveMissed),
      ]);
      setLatest(resolved.scene);
    },
    [unnamed, updatePending],
  );

  const nativeCamera = useNativeCameraEnabled();
  const canDetect = nativeCamera && isNativeObjectDetectorAvailable();
  const canEnroll = useCanEnroll();
  const [enrolling, setEnrolling] = useState(false);
  const enrollmentGeneration = useRef(0);
  const [formOpen, setFormOpen] = useState(false);
  const [spoken, setSpoken] = useState<{ name: string; price?: number }>();
  const currentShot = useQuickEnrollStore(selectCurrent);
  const acceptedCount = useQuickEnrollStore(
    (state) => state.shots.filter((shot) => shot.status === 'accepted').length,
  );
  const dispatch = useQuickEnrollStore((state) => state.dispatch);
  /** The swap sheet's barcode fallback owns the scanner while true. */
  const [barcodeSwapOn, setBarcodeSwap] = useState(false);
  const barcodeSwapScan = useRef<(result: BarcodeScanningResult) => void>(noop);
  const handleBarcodeScanned = useCallback((result: BarcodeScanningResult) => {
    if (!scanningRef.current) return;
    if (barcodeSwapScan.current !== noop) {
      barcodeSwapScan.current(result);
      return;
    }
    if (validBarcode(result.data)) {
      setScannedBarcode(result.data);
      scanningRef.current = false;
      setScanningBarcode(false);
    }
  }, []);
  const { mutateAsync: uploadImage } = useUploadImage();
  const videoAvailable = canDetect && isVideoEnrollEnabled();
  const {
    startOneTrip,
    stopOneTrip,
    oneTripCapturing,
    angleStage,
    video,
    onVideoFrame,
    onVideoTap,
  } = useOneTripCapture({
    cameraRef,
    canEnroll,
    cameraReady: ready,
    focused,
    videoAvailable,
    onCaptured: () => setFormOpen(true),
  });
  const { captureQuickPhoto, cancelCapture, segmentCurrent } = useQuickCapture({
    cameraRef,
    canEnroll,
    cameraReady: ready,
    focused,
    reset: noop,
    uploadImage,
  });

  const [search, setSearch] = useState<Search>();
  const barcodeSwap = barcodeSwapOn && !!search;
  /** Closing the sheet always ends barcode swap mode, so reopening never auto-scans. */
  const closeSearch = () => {
    setSearch(undefined);
    setBarcodeSwap(false);
  };
  const language = useSettingsStore((state) => state.language);
  const lines = useCartStore((state) => state.lines);
  const count = useCartStore(selectCount);
  const total = formatVnd(useCartStore(selectTotal));
  const canOpenCart = !!latest || count > 0;
  const collapseCart = useCallback(() => {
    setCartOpen(false);
    if (tutorialStep === 3) setTutorialStep(4);
  }, [tutorialStep]);
  const sendFeedback = useScanFeedback(onFeedbackEdit);
  const emitFeedback = (event: ClientFeedbackEvent) => {
    const detection =
      latest?.scan.id === event.scanId
        ? latest?.scan.detections.find(({ id }) => id === event.detectionId)
        : undefined;
    const line = lines.find(
      (item) =>
        item.scanId === event.scanId &&
        item.detectionId === event.detectionId &&
        item.productId === event.originalProductId,
    );
    return sendFeedback({
      ...event,
      proposalId:
        event.proposalId ?? detection?.proposal_id ?? line?.proposalId,
      bbox: event.bbox ?? detectionBbox(detection?.bbox) ?? line?.detectionBbox,
    });
  };
  const [undo, setUndo] = useState<{
    message: string;
    restore: () => void;
    event: ClientFeedbackEvent;
    removed?: Promise<string | undefined>;
  }>();
  const undoTimer = useRef<ReturnType<typeof setTimeout>>(undefined);
  useEffect(() => () => clearTimeout(undoTimer.current), []);
  /**
   * Runs a removal, then offers a 5 s one-tap undo. `apply` returns the exact
   * inverse of what it removed (never a snapshot, so later scans survive) and
   * the pending `remove_fp` event id the undo must target.
   */
  const removeWithUndo = (
    name: string,
    apply: () => {
      restore: () => void;
      removed?: Promise<string | undefined>;
    },
    event?: ClientFeedbackEvent,
  ) => {
    const { restore, removed } = apply();
    clearTimeout(undoTimer.current);
    setUndo({
      message: `Đã bỏ ${name}`,
      event: { type: 'undo', source: 'ui_list', ...event },
      restore,
      removed,
    });
    undoTimer.current = setTimeout(() => setUndo(undefined), 5000);
  };
  const runUndo = () => {
    if (!undo) return;
    clearTimeout(undoTimer.current);
    undo.restore();
    const { event, removed } = undo;
    setUndo(undefined);
    void (removed ?? Promise.resolve(undefined)).then((targetEventId) =>
      emitFeedback({ ...event, ...(targetEventId && { targetEventId }) }),
    );
  };
  const {
    message,
    submitUtterance,
    selectCount: chooseCount,
    dismiss,
    isSpeaking,
  } = useLiveAgent({
    scan: latest?.scan,
    items: lines,
    onSelectCount: (selected, source, quantity) => {
      if (!latest) return;
      const selectedIds = new Set(selected.map(({ id }) => id));
      const feedbackSource = source === 'voice' ? 'voice_glm' : 'ui_list';
      if (source === 'voice')
        sendFeedback({
          type: 'voice_glm',
          scanId: latest.scan.id,
          source: feedbackSource,
          quantity,
        });
      const added = new Map(latest.added);
      const removed = new Map<string, number>();
      for (const detection of latest.visible) {
        if (selectedIds.has(detection.id)) continue;
        if (added.delete(detection.id)) {
          const line = getDetectionProduct(detection.id);
          if (line) {
            const key = cartLineKey(line);
            removed.set(key, (removed.get(key) ?? 0) + 1);
          }
        }
        emitFeedback({
          type: 'remove_fp',
          scanId: latest.scan.id,
          detectionId: detection.id,
          originalProductId: detection.candidates[0]?.product_id,
          source: feedbackSource,
        });
      }
      if (removed.size) {
        useCartStore.setState((state) => ({
          lines: state.lines.flatMap((line) => {
            const decrement = removed.get(cartLineKey(line));
            if (!decrement) return [line];
            const qty = line.qty - decrement;
            return qty > 0 ? [{ ...line, qty }] : [];
          }),
        }));
      }
      if (
        highlightedId &&
        highlightedId !== missed?.id &&
        !selectedIds.has(highlightedId)
      )
        setHighlightedId(undefined);
      applyDetections({ ...latest, added, visible: selected }, missed?.id);
      setCartOpen(true);
    },
  });
  const voicePurpose = useRef<
    'live' | 'catalog' | 'enroll' | 'swap' | undefined
  >(undefined);
  const searchCatalog = (text: string) =>
    setSearch((current) =>
      current?.item || current?.detection ? current : { query: text },
    );
  const {
    available: voiceAvailable,
    start: startVoice,
    stop: stopVoice,
    cancel: cancelVoice,
    partial,
    listening,
  } = useVoiceInput({
    language,
    onUtterance: (text) => {
      if (voicePurpose.current === 'live' && !isSpeaking)
        void submitUtterance(text);
    },
    onFinal: (text) => {
      if (voicePurpose.current === 'enroll') {
        const values = parseNamePrice(text);
        if (values.name || values.price) setSpoken(values);
      } else if (voicePurpose.current === 'catalog') searchCatalog(text);
      else if (voicePurpose.current === 'swap') {
        voicePurpose.current = undefined;
        setSearch((current) => current && { ...current, query: text });
      }
    },
  });

  const stopMic = useCallback(() => {
    voicePurpose.current = undefined;
    cancelVoice();
    setMicStarting(false);
  }, [cancelVoice]);
  useEffect(() => {
    if (isSpeaking && voicePurpose.current === 'live') stopMic();
  }, [isSpeaking, stopMic]);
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
  useEffect(() => () => segmentRequest.current?.abort(), []);
  useEffect(
    () => () => {
      if (useQuickEnrollStore.getState().active && enrolling)
        dispatch({ type: 'toggle' });
    },
    [dispatch, enrolling],
  );

  const resetCapture = useCallback(() => {
    generation.current += 1;
    stillPending.current = false;
    setStillScanning(false);
    setFrozen(undefined);
    setCartOpen(false);
    setNotice('');
    closeSearch();
    clearScene();
    stopMic();
    dismiss();
  }, [clearScene, stopMic, dismiss]);

  useEffect(() => {
    if (!focused) {
      enrollmentGeneration.current += 1;
      // eslint-disable-next-line react-hooks/set-state-in-effect
      setHolding(false);
      setEnrolling(false);
      setFormOpen(false);
      scanningRef.current = false;
      setScanningBarcode(false);
      resetCapture();
    }
  }, [focused, resetCapture]);

  const capture = async () => {
    if (!focused || !ready || stillPending.current || frozen) return;
    stillPending.current = true;
    const mine = generation.current;
    const started = performance.now();
    let timeout: ReturnType<typeof setTimeout> | undefined;
    setStillScanning(true);
    setCartOpen(false);
    setNotice('');
    closeSearch();
    stopMic();
    try {
      if (
        !onlineManager.isOnline() ||
        (typeof navigator !== 'undefined' && navigator.onLine === false)
      ) {
        throw new Error(SCAN_OFFLINE_MESSAGE);
      }
      const photo = await takePhoto(cameraRef.current, { shutterSound: false });
      if (mine !== generation.current) {
        discardProbePhoto(photo.uri);
        return;
      }
      setReady(false);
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
      applyDetections({
        scan,
        imageSize: { width: photo.width, height: photo.height },
        visible: scan.detections,
        previous: new Map(),
        added: new Map(),
        products: new Map(),
      });
      setCartOpen(true);
      if (tutorialStep === 2) setTutorialStep(3);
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

  const micOn = !!latest && (listening || micStarting);
  const toggleMic = () => {
    if (micOn) {
      stopMic();
    } else if (focused && latest && voiceAvailable && !isSpeaking) {
      if (tutorialStep === 4) setTutorialCompleted(true);
      voicePurpose.current = 'live';
      setMicStarting(true);
      void startVoice().finally(() => setMicStarting(false));
    }
  };

  const startHold = () => {
    resetCapture();
    setHolding(true);
    voicePurpose.current = canEnroll ? 'enroll' : 'catalog';
    if (voiceAvailable) void startVoice();
    if (!canEnroll) {
      if (!voiceAvailable) setSearch({ query: '' });
      return;
    }
    setSpoken(undefined);
    setEnrolling(true);
    if (!useQuickEnrollStore.getState().active) dispatch({ type: 'toggle' });
    const mine = ++enrollmentGeneration.current;
    void startOneTrip().then((completed) => {
      if (!completed && mine === enrollmentGeneration.current)
        closeEnrollment();
    });
  };
  const endHold = () => {
    setHolding(false);
    stopVoice();
  };
  const closeEnrollment = () => {
    enrollmentGeneration.current += 1;
    stopOneTrip();
    cancelCapture();
    setReady(!!focused && !!permission?.granted);
    voicePurpose.current = undefined;
    cancelVoice();
    setEnrolling(false);
    setFormOpen(false);
    scanningRef.current = false;
    setScanningBarcode(false);
    if (useQuickEnrollStore.getState().active) dispatch({ type: 'toggle' });
  };
  const pay = () => {
    resetCapture();
    router.push('/pay');
  };

  const replaceProduct = (item: CartLine, product: DraftProduct) => {
    if (item.productId === product.id) return;
    swapProduct(item, product);
    setLatest((current) => {
      if (!current) return current;
      const products = new Map(current.products);
      for (const [id, productId] of products) {
        if (
          id === item.detectionId ||
          (!item.unitId && productId === item.productId)
        ) {
          products.set(id, product.id);
        }
      }
      return { ...current, products };
    });
    if (!item.unitId) {
      setMissed((current) =>
        current?.productId === item.productId
          ? { ...current, productId: product.id }
          : current,
      );
    }
  };

  const dismissPending = (detection: PendingCartDetection) => {
    const suggested = detection.alternatives[0];
    removeWithUndo(
      suggested?.name ?? unnamed,
      () => {
        const index = pendingRef.current.indexOf(detection);
        const wasHighlighted = highlightedId === detection.id;
        updatePending(pendingRef.current.filter((item) => item !== detection));
        if (wasHighlighted) setHighlightedId(undefined);
        const removed = emitFeedback({
          type: 'remove_fp',
          scanId: detection.scanId,
          detectionId: detection.id,
          originalProductId: suggested?.id,
          source: 'ui_list',
        });
        return {
          removed,
          restore: () => {
            const rows = pendingRef.current;
            if (!rows.includes(detection)) {
              updatePending([
                ...rows.slice(0, index),
                detection,
                ...rows.slice(index),
              ]);
            }
            if (wasHighlighted) setHighlightedId(detection.id);
          },
        };
      },
      {
        type: 'undo',
        scanId: detection.scanId,
        detectionId: detection.id,
        source: 'ui_list',
      },
    );
  };

  const confirmDetection = (
    detection: PendingCartDetection,
    product: DraftProduct,
  ) => {
    if (!latest || !pendingRef.current.includes(detection)) return;
    const { id, scanId, cropUri, alternatives } = detection;
    const fromCamera = missed?.id === id;
    const original = latest.scan.detections.find((item) => item.id === id);
    const suggestedProductId = original && alternatives[0]?.id;
    const bbox = fromCamera
      ? detectionBbox(missed.segmentation?.bbox)
      : detectionBbox(original?.bbox);
    updatePending(pendingRef.current.filter((item) => item !== detection));
    useCartStore.getState().add({
      productId: product.id,
      name: product.name,
      price: product.price,
      imageUrl: product.imageUrl,
      scanId,
      detectionId: original?.id,
      proposalId: original?.proposal_id ?? undefined,
      suggestedProductId,
      detectionBbox: bbox,
      cropUri,
      alternatives,
      source: 'multi_photo',
    });
    setLatest(
      (current) =>
        current && {
          ...current,
          added: new Map(current.added).set(id, product.id),
          products: new Map(current.products).set(id, product.id),
        },
    );
    if (fromCamera) setMissed({ ...missed, productId: product.id });
    setHighlightedId(id);
    emitFeedback({
      type: fromCamera ? 'add_missed' : 'tap_add',
      scanId,
      detectionId: original?.id,
      bbox,
      originalProductId: suggestedProductId,
      selectedProductId: product.id,
      quantity: 1,
      source: fromCamera ? 'camera_tap' : 'ui_list',
    });
  };

  const pick = (product: DraftProduct) => {
    if (search?.detection) {
      confirmDetection(search.detection, product);
    } else if (search?.item) {
      const item = search.item;
      replaceProduct(item, product);
      if (item.productId !== product.id)
        emitFeedback({
          type: 'swap',
          scanId: item.scanId,
          detectionId: item.detectionId,
          originalProductId: item.productId,
          selectedProductId: product.id,
          source: 'ui_list',
        });
    } else {
      useCartStore.getState().add({
        productId: product.id,
        name: product.name,
        price: product.price,
        imageUrl: product.imageUrl,
        source: 'voice',
      });
      emitFeedback({
        type: 'tap_add',
        scanId: latest?.scan.id,
        selectedProductId: product.id,
        quantity: 1,
        source: 'ui_list',
      });
    }
    closeSearch();
  };
  const lookupBarcode = useLookupBarcode();
  const { scan: scanSwapBarcode } = useBarcodeScanner({
    enabled: barcodeSwap,
    lookup: lookupBarcode,
    onResult: (code, product) => {
      setBarcodeSwap(false);
      if (product)
        pick({
          id: product.id,
          name: product.name ?? '',
          price: product.price,
          ...(product.images[0]?.url
            ? { imageUrl: product.images[0].url }
            : {}),
        });
      else setSearch((current) => current && { ...current, query: code });
    },
    onError: () => setBarcodeSwap(false),
  });
  useEffect(() => {
    barcodeSwapScan.current = barcodeSwap ? scanSwapBarcode : noop;
    if (barcodeSwap) scanningRef.current = true;
    else if (!scanningBarcode) scanningRef.current = false;
  }, [barcodeSwap, scanSwapBarcode, scanningBarcode]);
  const speakSwapQuery = () => {
    voicePurpose.current = 'swap';
    void startVoice();
  };
  const requestSwap = useCallback((item: CartLine) => {
    setSearch({ query: '', item });
  }, []);
  const requestProduct = (detection: PendingCartDetection) => {
    setHighlightedId(detection.id);
    setSearch({ query: '', detection });
  };
  const onCameraTap: React.ComponentProps<
    typeof CameraSegmentationOverlay
  >['onTap'] = ({ detection, point, segmentation }) => {
    if (!latest) return;
    if (detection) {
      setHighlightedId(detection.id);
      return;
    }
    if (segmentation && missed) {
      setHighlightedId(missed.id);
      return;
    }
    const { scan, imageSize } = latest;
    if (!scan.image.id) return;
    segmentRequest.current?.abort();
    const controller = new AbortController();
    segmentRequest.current = controller;
    const id = newUuid();
    const showMissed = (result: CameraPointSegmentation | null) => {
      if (controller.signal.aborted) return;
      segmentRequest.current = null;
      setSegmenting(false);
      setMissed({ id, segmentation: result });
      setHighlightedId(id);
      updatePending([
        ...pendingRef.current.filter((item) => item.id !== missed?.id),
        { id, scanId: scan.id, alternatives: [] },
      ]);
    };
    if (!canEnroll) {
      showMissed(null);
      return;
    }
    setSegmenting(true);
    void requestCameraSegmentation(
      scan.image,
      point.pixel,
      controller.signal,
      imageSize,
    ).then(showMissed, () => showMissed(null));
  };

  const dismissDetection = (detection: Detection) => {
    if (!latest) return;
    const item = getDetectionProduct(detection.id);
    const name = item?.name ?? detection.candidates[0]?.name ?? unnamed;
    removeWithUndo(
      name,
      () => {
        const scene = latest;
        const wasHighlighted = highlightedId === detection.id;
        const addedKey = scene.added.get(detection.id);
        const current = useCartStore.getState().lines;
        const line = item && cartLineKey(item);
        const index = current.findIndex((l) => cartLineKey(l) === line);
        const before = current[index];
        if (before) {
          useCartStore.setState((state) => ({
            lines: state.lines.flatMap((l) => {
              if (cartLineKey(l) !== line) return [l];
              return l.qty > 1 ? [{ ...l, qty: l.qty - 1 }] : [];
            }),
          }));
        }
        const added = new Map(scene.added);
        added.delete(detection.id);
        setLatest({
          ...scene,
          visible: scene.visible.filter(({ id }) => id !== detection.id),
          added,
        });
        if (wasHighlighted) setHighlightedId(undefined);
        const removed = emitFeedback({
          type: 'remove_fp',
          scanId: scene.scan.id,
          detectionId: detection.id,
          originalProductId: detection.candidates[0]?.product_id,
          source: 'camera_tap',
        });
        return {
          removed,
          restore: () => {
            if (before) restoreLine(before, index, 1);
            setLatest((now) => {
              if (now?.scan.id !== scene.scan.id) return now;
              const restored = new Map(now.added);
              if (addedKey !== undefined) restored.set(detection.id, addedKey);
              return {
                ...now,
                visible: now.visible.some(({ id }) => id === detection.id)
                  ? now.visible
                  : [...now.visible, detection],
                added: restored,
              };
            });
            if (wasHighlighted) setHighlightedId(detection.id);
          },
        };
      },
      {
        type: 'undo',
        scanId: latest.scan.id,
        detectionId: detection.id,
        originalProductId: detection.candidates[0]?.product_id,
        source: 'camera_tap',
      },
    );
  };

  const getDetectionProduct = (id: string) =>
    lines.find((item) => item.detectionId === id) ??
    lines.find(
      (item) =>
        !item.unitId &&
        item.productId ===
          (id === missed?.id ? missed.productId : latest?.products.get(id)),
    );
  const highlightRow = (id: string) => {
    const matches = (detectionId: string) => {
      const item = getDetectionProduct(detectionId);
      return !!item && cartLineKey(item) === id;
    };
    const detection = latest?.visible.find((item) => matches(item.id));
    setHighlightedId(
      detection?.id ?? (missed && matches(missed.id) ? missed.id : id),
    );
  };
  const highlightedProduct =
    highlightedId && getDetectionProduct(highlightedId);
  const highlightedRow = pending.some(({ id }) => id === highlightedId)
    ? highlightedId
    : highlightedProduct
      ? cartLineKey(highlightedProduct)
      : lines.some((item) => cartLineKey(item) === highlightedId)
        ? highlightedId
        : undefined;

  const inventorySwipeEnabled =
    focused &&
    !!permission?.granted &&
    !enrolling &&
    !holding &&
    !stillScanning &&
    !frozen;
  const openInventory = () => {
    if (inventorySwipeEnabled) router.push('/inventory');
  };
  const inventorySwipe = usePanGesture({
    testID: 'live-camera-inventory-pan',
    enabled: inventorySwipeEnabled,
    runOnJS: true,
    activeOffsetY: -8,
    failOffsetX: [-25, 25],
    onDeactivate: ({ canceled, translationY, velocityY }) => {
      if (!canceled && shouldOpenInventory(translationY, velocityY))
        openInventory();
    },
  });

  const statusText =
    notice ||
    (enrolling && oneTripCapturing
      ? 'Đang ghi hình sản phẩm…'
      : segmenting
        ? 'Đang tách sản phẩm…'
        : stillScanning
          ? 'Đang nhận diện…'
          : holding || micOn
            ? partial || 'Đang nghe…'
            : ready && !frozen
              ? 'Sẵn sàng quét'
              : '');

  return (
    <View testID="live-camera-screen" style={styles.liveScreen}>
      {focused ? <StatusBar style="light" /> : null}
      <GestureDetector gesture={inventorySwipe} touchAction="none">
        <View
          testID="live-camera-finder"
          style={styles.liveFinder}
          accessible={inventorySwipeEnabled && !latest}
          accessibilityLabel={
            inventorySwipeEnabled ? 'Khung máy ảnh' : undefined
          }
          accessibilityHint={
            inventorySwipeEnabled ? 'Vuốt lên để mở cửa hàng' : undefined
          }
          accessibilityActions={
            inventorySwipeEnabled
              ? [{ name: 'activate', label: 'Mở cửa hàng' }]
              : undefined
          }
          onAccessibilityAction={({ nativeEvent }) => {
            if (nativeEvent.actionName === 'activate') openInventory();
          }}
          onLayout={({
            nativeEvent: {
              layout: { width, height },
            },
          }) => setViewSize({ width, height })}
        >
          {focused && frozen && !barcodeSwap ? (
            <PostHogMaskView style={styles.livePhoto}>
              <Image
                testID="live-camera-photo"
                source={{ uri: frozen.uri }}
                contentFit="cover"
                cachePolicy="none"
                style={styles.livePhoto}
              />
            </PostHogMaskView>
          ) : focused && permission?.granted ? (
            <LivePreview
              cameraRef={cameraRef}
              onReadyChange={setReady}
              onBarcodeScanned={handleBarcodeScanned}
              scanningRef={scanningRef}
              dropHandler={false}
              objectDetection={false}
              prepareVideoDetection={enrolling && videoAvailable && !formOpen}
              onVideoFrame={video ? onVideoFrame : undefined}
            />
          ) : null}
          {permission && !permission.granted ? (
            <PermissionPrompt
              title={t('permissionTitle')}
              actionLabel={t(
                permission.canAskAgain ? 'permissionAsk' : 'permissionSettings',
              )}
              onPress={() =>
                void (permission.canAskAgain
                  ? requestPermission()
                  : Linking.openSettings())
              }
            />
          ) : null}
          {focused && permission?.granted && latest && !enrolling ? (
            <CameraSegmentationOverlay
              scan={{ ...latest.scan, detections: latest.visible }}
              imageSize={latest.imageSize}
              viewSize={viewSize}
              selectedDetectionId={highlightedId}
              segmentation={missed?.segmentation ?? undefined}
              segmentationSelected={!!missed && highlightedId === missed.id}
              segmentationLabel={missed && getDetectionProduct(missed.id)?.name}
              disabled={stillScanning || !!search}
              getLabel={(detection) =>
                getDetectionProduct(detection.id)?.name ??
                detection.candidates[0]?.name ??
                unnamed
              }
              onTap={onCameraTap}
              onDoubleTap={dismissDetection}
              onDismiss={dismissDetection}
            />
          ) : null}
          {video ? (
            <VideoEnrollOverlay
              state={video.state}
              frameSize={video.frameSize}
              previewSize={viewSize}
              topInset={insets.top + 52}
              onTap={onVideoTap}
            />
          ) : null}
        </View>
      </GestureDetector>
      {statusText ? (
        <View
          pointerEvents="none"
          style={[styles.liveStatus, { top: insets.top + space[2] }]}
        >
          <Text numberOfLines={2} style={styles.liveStatusText}>
            {statusText}
          </Text>
        </View>
      ) : null}
      {focused && !enrolling && !search ? (
        <AgentChatOverlay
          message={message}
          onSelectCount={chooseCount}
          style={[styles.liveAgent, { top: insets.top + 52 }]}
        />
      ) : null}
      {enrolling && oneTripCapturing ? (
        <View pointerEvents="none" style={styles.liveEnrollGuide}>
          <Text style={styles.liveStatusText}>
            {ONE_TRIP_ANGLE_TIPS[angleStage]}
          </Text>
        </View>
      ) : null}
      {focused && !enrolling && (search || (canOpenCart && cartOpen)) ? (
        <View
          testID={search ? undefined : 'live-camera-cart'}
          style={[styles.liveDock, search && styles.liveSearchDock]}
        >
          {search ? (
            <>
              <View style={styles.liveSearchHeader}>
                <Text numberOfLines={1} style={styles.liveSearchTitle}>
                  {search.item ? `Đổi ${search.item.name}` : 'Thêm vào giỏ'}
                </Text>
                <Pressable
                  accessibilityRole="button"
                  style={styles.liveCancel}
                  onPress={() => closeSearch()}
                >
                  <Text style={styles.liveCancelText}>Hủy</Text>
                </Pressable>
              </View>
              {search.item || search.detection ? (
                <View style={styles.liveSearchHeader}>
                  <Pressable
                    testID="swap-barcode"
                    accessibilityRole="button"
                    accessibilityLabel="Quét mã vạch"
                    accessibilityState={{ selected: barcodeSwap }}
                    style={styles.liveCancel}
                    onPress={() => setBarcodeSwap((on) => !on)}
                  >
                    <Text style={styles.liveCancelText}>
                      {barcodeSwap ? 'Đang quét mã…' : 'Quét mã vạch'}
                    </Text>
                  </Pressable>
                  {voiceAvailable ? (
                    <Pressable
                      testID="swap-voice"
                      accessibilityRole="button"
                      accessibilityLabel="Nói tên sản phẩm"
                      style={styles.liveCancel}
                      onPress={speakSwapQuery}
                    >
                      <Text style={styles.liveCancelText}>
                        {listening ? 'Đang nghe…' : 'Nói tên'}
                      </Text>
                    </Pressable>
                  ) : null}
                </View>
              ) : null}
              <CatalogSearch
                key={search.query}
                initialQuery={search.query}
                onPick={pick}
              />
            </>
          ) : (
            <>
              <SheetDismissHandle onClose={collapseCart} />
              <SegmentedCartList
                items={lines}
                pending={pending}
                onConfirm={confirmDetection}
                onRequestProduct={requestProduct}
                highlightedId={highlightedRow}
                onHighlight={highlightRow}
                onSwap={replaceProduct}
                onRequestSwap={requestSwap}
                onSetQty={(item, qty) => {
                  setQuantity(item, qty);
                  if (tutorialStep === 3) setTutorialStep(4);
                }}
                onRemove={(item, removed) =>
                  removeWithUndo(
                    item.name,
                    () => {
                      const index = useCartStore
                        .getState()
                        .lines.findIndex(
                          (line) => cartLineKey(line) === cartLineKey(item),
                        );
                      removeProduct(item);
                      return {
                        removed,
                        restore: () => restoreLine(item, index, item.qty),
                      };
                    },
                    {
                      type: 'undo',
                      source: 'ui_list',
                      originalProductId: item.productId,
                      ...(item.scanId && { scanId: item.scanId }),
                      ...(item.detectionId && {
                        detectionId: item.detectionId,
                      }),
                    },
                  )
                }
                onDismiss={dismissPending}
                onFeedbackEdit={emitFeedback}
              />
              {count > 0 ? (
                <Pressable
                  accessibilityRole="button"
                  accessibilityLabel={`Thanh toán, ${count} món, ${total}`}
                  onPress={pay}
                  style={styles.livePay}
                >
                  <Text style={styles.livePayTitle}>Thanh toán · {total}</Text>
                </Pressable>
              ) : null}
            </>
          )}
        </View>
      ) : null}
      {undo ? (
        <View
          pointerEvents="box-none"
          style={{ alignItems: 'center', paddingBottom: space[2] }}
        >
          <UndoToast message={undo.message} onUndo={runUndo} />
        </View>
      ) : null}
      {focused ? (
        <View pointerEvents="box-none" style={{ paddingBottom: insets.bottom }}>
          <LiveCameraControls
            frozen={!!frozen}
            disabled={!ready}
            busy={stillScanning || (enrolling && !holding)}
            onCapture={() => void capture()}
            onRetake={resetCapture}
            onHoldStart={startHold}
            onHoldEnd={endHold}
            showMic={!enrolling && !search}
            micOn={micOn}
            micDisabled={!latest || !voiceAvailable || isSpeaking}
            onMic={toggleMic}
            cartCount={count + pending.length}
            showCart={canOpenCart && !cartOpen && !search && !enrolling}
            onOpenCart={() => {
              setCartOpen(true);
              if (tutorialStep === 3) setTutorialStep(4);
            }}
          />
        </View>
      ) : null}
      {enrolling ? (
        <QuickEnrollLayer
          currentShot={currentShot}
          acceptedCount={acceptedCount}
          formOpen={formOpen}
          onTap={(point) => {
            if (!selectCurrent(useQuickEnrollStore.getState())?.imageId) return;
            dispatch({ type: 'addPoint', point });
            void segmentCurrent();
          }}
          onUndo={() => {
            dispatch({ type: 'undoPoint' });
            void segmentCurrent();
          }}
          onRetake={() => {
            cancelCapture();
            dispatch({ type: 'retake' });
            void captureQuickPhoto();
          }}
          onNext={() => {
            dispatch({ type: 'accept' });
          }}
          onCloseForm={closeEnrollment}
          oneTrip={{ fixture, spoken }}
          scanning={scanningBarcode}
          scannedBarcode={scannedBarcode}
          onScan={() => {
            const next = !scanningRef.current;
            scanningRef.current = next;
            setScanningBarcode(next);
            if (!next) setScannedBarcode(undefined);
          }}
          onClearBarcode={() => setScannedBarcode(undefined)}
          onCreated={(product) => {
            closeEnrollment();
            setNotice(`Đã thêm ${product.name ?? unnamed}`);
            if (tutorialStep === 1) setTutorialStep(2);
          }}
        />
      ) : null}
      {!tutorialCompleted ? (
        <InteractiveTutorialOverlay
          step={tutorialStep}
          onStepChange={(step) => setTutorialStep(step)}
          onComplete={() => setTutorialCompleted(true)}
          onSampleVoice={() => {
            void submitUtterance('Hôm nay bán được bao nhiêu?');
            setTutorialCompleted(true);
          }}
        />
      ) : null}
    </View>
  );
}
