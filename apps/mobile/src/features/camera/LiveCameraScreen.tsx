import { onlineManager } from '@tanstack/react-query';
import { useCameraPermissions } from 'expo-camera';
import { useIsFocused, useRouter } from 'expo-router';
import { StatusBar } from 'expo-status-bar';
import { useCallback, useEffect, useRef, useState } from 'react';
import { Linking, Pressable, Text, View } from 'react-native';
import { GestureDetector, usePanGesture } from 'react-native-gesture-handler';
import { useSafeAreaInsets } from 'react-native-safe-area-context';

import { shouldOpenInventory } from '@/components/camera/SwipeHandle';
import { useVoiceInput } from '@/features/assistant/voice/useVoiceInput';
import { useCanEnroll } from '@/features/auth/useMembership';
import { useWarmRecognition } from '@/features/recognition/useWarmRecognition';
import { useUploadImage } from '@/lib/api';
import { createScan } from '@/lib/api/images';
import type { Detection } from '@/lib/api/types';
import { mapBox, type Size } from '@/lib/bbox';
import { useT } from '@/lib/i18n';
import { newUuid } from '@/lib/uuid';
import { cartLineKey, useCartStore, type CartLine } from '@/stores/cart';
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
import type { ClientFeedbackEvent } from './liveMode';
import {
  detectionBbox,
  resolveLiveDetections,
  type LiveScan,
} from './liveScanDetections';
import { ONE_TRIP_ANGLE_TIPS, ONE_TRIP_SHOTS, parseNamePrice } from './oneTrip';
import { PermissionPrompt } from './PermissionPrompt';
import { selectCurrent, useQuickEnrollStore } from './quickEnroll';
import { QuickEnrollLayer } from './QuickEnrollLayer';
import {
  SegmentedCartList,
  type PendingCartDetection,
} from './SegmentedCartList';
import { strings } from './strings';
import { useAutoCapture } from './useAutoCapture';
import { useLiveAgent } from './useLiveAgent';
import { useOneTripCapture } from './useOneTripCapture';
import { useQuickCapture } from './useQuickCapture';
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
import type { DetectedObject } from './vision/objectDetectionGeometry';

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
  const [ready, setReady] = useState(false);
  const [requested, setRequested] = useState(false);
  const [stillScanning, setStillScanning] = useState(false);
  const stillPending = useRef(false);
  const [holding, setHolding] = useState(false);
  const [viewSize, setViewSize] = useState({ width: 0, height: 0 });
  const [frame, setFrame] = useState<{
    objects: DetectedObject[];
    size: Size;
  }>();
  const [notice, setNotice] = useState('');
  const generation = useRef(0);
  const sceneCounts = useRef(new Map<string, number>());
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
    generation.current += 1;
    sceneCounts.current = new Map();
    updatePending([]);
    setLatest(undefined);
    clearSegmentation();
  }, [clearSegmentation, updatePending]);
  const applyDetections = useCallback(
    (
      scene: LiveScan,
      visible: Detection[],
      acceptMatches: boolean,
      preserveMissed?: string,
    ) => {
      const resolved = resolveLiveDetections(
        scene,
        visible,
        acceptMatches,
        unnamed,
      );
      const { add } = useCartStore.getState();
      resolved.cart.forEach(add);
      sceneCounts.current = resolved.counts;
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
  const [sheetOpen, setSheetOpen] = useState(false);
  const [addingAngle, setAddingAngle] = useState(false);
  const [spoken, setSpoken] = useState<{ name: string; price?: number }>();
  const currentShot = useQuickEnrollStore(selectCurrent);
  const acceptedCount = useQuickEnrollStore(
    (state) => state.shots.filter((shot) => shot.status === 'accepted').length,
  );
  const dispatch = useQuickEnrollStore((state) => state.dispatch);
  const { mutateAsync: uploadImage } = useUploadImage();
  const videoAvailable = canDetect && isVideoEnrollEnabled();
  const {
    startOneTrip,
    stopOneTrip,
    oneTripCapturing,
    preparingPhotos,
    frameCount,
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
    onCaptured: () => setSheetOpen(true),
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
  const language = useSettingsStore((state) => state.language);
  const lines = useCartStore((state) => state.lines);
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
    sendFeedback({
      ...event,
      proposalId:
        event.proposalId ?? detection?.proposal_id ?? line?.proposalId,
      bbox: event.bbox ?? detectionBbox(detection?.bbox) ?? line?.detectionBbox,
    });
  };
  const { message, submitUtterance, selectCount, dismiss, isSpeaking } =
    useLiveAgent({
      scan: latest?.scan,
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
        for (const detection of latest.visible) {
          if (!selectedIds.has(detection.id) && !latest.added.has(detection.id))
            emitFeedback({
              type: 'remove_fp',
              scanId: latest.scan.id,
              detectionId: detection.id,
              originalProductId: detection.candidates[0]?.product_id,
              source: feedbackSource,
            });
        }
        if (
          highlightedId &&
          highlightedId !== missed?.id &&
          !selectedIds.has(highlightedId)
        )
          setHighlightedId(undefined);
        applyDetections(latest, selected, true, missed?.id);
      },
    });
  const voicePurpose = useRef<'live' | 'catalog' | 'enroll' | undefined>(
    undefined,
  );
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
    },
  });

  const liveActive = focused && requested && !enrolling;
  const autoEnabled = canDetect && liveActive && ready && !holding && !search;
  const pausedForReply = useRef(false);
  useEffect(() => {
    if (voicePurpose.current !== 'live' || !(liveActive || holding)) {
      pausedForReply.current = false;
      return;
    }
    if (isSpeaking) {
      pausedForReply.current = true;
      cancelVoice();
    } else if (pausedForReply.current && voiceAvailable) {
      pausedForReply.current = false;
      void startVoice();
    }
  }, [
    isSpeaking,
    liveActive,
    holding,
    voiceAvailable,
    cancelVoice,
    startVoice,
  ]);
  useEffect(
    () => () => {
      generation.current += 1;
    },
    [autoEnabled, focused],
  );
  useEffect(() => () => cancelVoice(), [cancelVoice]);
  useEffect(() => () => segmentRequest.current?.abort(), []);
  useEffect(
    () => () => {
      if (useQuickEnrollStore.getState().active && enrolling)
        dispatch({ type: 'toggle' });
    },
    [dispatch, enrolling],
  );

  const capture = useCallback(
    async (trackTap = false) => {
      const mine = generation.current;
      const started = performance.now();
      let timeout: ReturnType<typeof setTimeout> | undefined;
      let uri: string | undefined;
      setNotice('');
      try {
        if (
          !onlineManager.isOnline() ||
          (typeof navigator !== 'undefined' && navigator.onLine === false)
        ) {
          throw new Error(SCAN_OFFLINE_MESSAGE);
        }
        const photo = await takePhoto(cameraRef.current, {
          shutterSound: false,
        });
        uri = photo.uri;
        if (mine !== generation.current) return false as const;
        const scan = await Promise.race([
          createScan({ image: toUploadFile(photo), mode: 'multi' }),
          new Promise<never>((_, reject) => {
            timeout = setTimeout(
              () => reject(new Error(SCAN_SLOW_MESSAGE)),
              SCAN_TIMEOUT_MS,
            );
          }),
        ]);
        if (mine !== generation.current) return false as const;
        if (trackTap) logScanTiming(started, true, scan.detections.length);
        clearSegmentation();
        applyDetections(
          {
            scan,
            imageSize: { width: photo.width, height: photo.height },
            previewMirrored: photo.previewMirrored,
            visible: scan.detections,
            previous: sceneCounts.current,
            added: new Map(),
            products: new Map(),
          },
          scan.detections,
          scan.detections.length === 1,
        );
      } catch (error) {
        if (mine === generation.current) {
          if (trackTap) logScanTiming(started, false, 0);
          const reason = error instanceof Error ? error.message : '';
          setNotice(
            reason === SCAN_OFFLINE_MESSAGE || reason === SCAN_SLOW_MESSAGE
              ? reason
              : SCAN_FAILED_MESSAGE,
          );
        }
        throw error;
      } finally {
        clearTimeout(timeout);
        if (uri) discardProbePhoto(uri);
      }
    },
    [applyDetections, clearSegmentation],
  );
  const { onFrame, status, stableProgress, resetScene } = useAutoCapture({
    enabled: autoEnabled,
    onCapture: capture,
    onSceneCleared: clearScene,
  });
  useEffect(() => {
    if (!focused) {
      enrollmentGeneration.current += 1;
      voicePurpose.current = undefined;
      cancelVoice();
      // Do not reopen the microphone or resume capture on return to this route.
      // eslint-disable-next-line react-hooks/set-state-in-effect
      setRequested(false);
      setHolding(false);
      setEnrolling(false);
      setSheetOpen(false);
      setAddingAngle(false);
      setFrame(undefined);
      setSearch(undefined);
      resetScene();
      clearScene();
    }
  }, [focused, cancelVoice, resetScene, clearScene]);
  const onObjects = useCallback(
    (
      objects: DetectedObject[],
      timestampMs: number,
      sharpness: number | undefined,
      size: Size,
    ) => {
      setFrame({ objects, size });
      onFrame({ objects, timestampMs, sharpness });
    },
    [onFrame],
  );

  const finishLive = () => {
    generation.current += 1;
    resetScene();
    dismiss();
    setRequested(false);
    setFrame(undefined);
    setNotice('');
  };
  const toggleLive = () => {
    if (!canDetect) {
      if (stillPending.current) return;
      stillPending.current = true;
      clearScene();
      setSearch(undefined);
      setStillScanning(true);
      void capture(true)
        .catch(noop)
        .finally(() => {
          stillPending.current = false;
          setStillScanning(false);
        });
      return;
    }
    if (liveActive) {
      finishLive();
      voicePurpose.current = undefined;
      stopVoice();
    } else {
      clearScene();
      setSearch(undefined);
      cancelVoice();
      voicePurpose.current = 'live';
      setRequested(true);
      if (voiceAvailable) void startVoice();
    }
  };
  const startHold = () => {
    setHolding(true);
    generation.current += 1;
    if (message?.kind === 'ask_count' && (liveActive || voiceAvailable)) {
      if (!liveActive) {
        cancelVoice();
        voicePurpose.current = 'live';
        if (isSpeaking) pausedForReply.current = true;
        else void startVoice();
      }
      return;
    }
    if (canEnroll || !liveActive) {
      cancelVoice();
      voicePurpose.current = canEnroll ? 'enroll' : latest ? 'live' : 'catalog';
      if (voiceAvailable) void startVoice();
    }
    if (!canEnroll) {
      if (!voiceAvailable) setSearch({ query: '' });
      return;
    }
    finishLive();
    setSearch(undefined);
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
    if (voicePurpose.current !== 'live' || !liveActive) stopVoice();
  };
  const closeEnrollment = () => {
    enrollmentGeneration.current += 1;
    stopOneTrip();
    cancelCapture();
    voicePurpose.current = undefined;
    cancelVoice();
    setEnrolling(false);
    setSheetOpen(false);
    setAddingAngle(false);
    if (useQuickEnrollStore.getState().active) dispatch({ type: 'toggle' });
  };
  const pay = () => {
    finishLive();
    voicePurpose.current = undefined;
    cancelVoice();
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
    sceneCounts.current.set(
      product.id,
      (sceneCounts.current.get(product.id) ?? 0) + 1,
    );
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
    setSearch(undefined);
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
    !stillScanning;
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
        : stillScanning || (liveActive && status === 'capturing')
          ? 'Đang nhận diện…'
          : holding || (liveActive && listening)
            ? partial || 'Đang nghe…'
            : liveActive && status === 'stabilizing'
              ? 'Giữ máy ổn định'
              : liveActive
                ? 'Đang quét trực tiếp'
                : ready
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
          {focused && permission?.granted ? (
            <LivePreview
              cameraRef={cameraRef}
              onReadyChange={setReady}
              onBarcodeScanned={noop}
              scanningRef={scanningRef}
              dropHandler
              objectDetection={canDetect && liveActive}
              onObjects={onObjects}
              prepareVideoDetection={enrolling && videoAvailable && !sheetOpen}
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
          <View pointerEvents="none" style={styles.liveDetectionLayer}>
            {liveActive
              ? frame?.objects.map(({ trackingId, box }, index) => {
                  const size = frame.size;
                  const { x, y, width, height } = mapBox(
                    [
                      box.x * size.width,
                      box.y * size.height,
                      box.width * size.width,
                      box.height * size.height,
                    ],
                    size,
                    viewSize,
                    'cover',
                  );
                  return width && height ? (
                    <View
                      key={trackingId ?? `object-${index}`}
                      testID="live-object-box"
                      style={[
                        styles.liveBox,
                        { left: x, top: y, width, height },
                      ]}
                    />
                  ) : null;
                })
              : null}
          </View>
          {focused && permission?.granted && latest && !enrolling ? (
            <CameraSegmentationOverlay
              scan={{ ...latest.scan, detections: latest.visible }}
              imageSize={latest.imageSize}
              mirrored={latest.previewMirrored}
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
          {liveActive && status === 'stabilizing' ? (
            <View style={styles.liveProgressTrack}>
              <View
                style={[
                  styles.liveProgressBar,
                  { width: `${stableProgress * 100}%` },
                ]}
              />
            </View>
          ) : null}
        </View>
      ) : null}
      {focused && !enrolling && !search ? (
        <AgentChatOverlay
          message={message}
          onSelectCount={selectCount}
          style={[styles.liveAgent, { top: insets.top + 52 }]}
        />
      ) : null}
      {enrolling && oneTripCapturing ? (
        <View pointerEvents="none" style={styles.liveEnrollGuide}>
          <Text style={styles.liveEnrollCount}>
            Đã chụp {frameCount}/{ONE_TRIP_SHOTS} ảnh
          </Text>
          <Text style={styles.liveStatusText}>
            {ONE_TRIP_ANGLE_TIPS[angleStage]}
          </Text>
          <View
            accessible
            accessibilityRole="progressbar"
            accessibilityLabel="Tiến độ chụp các góc"
            aria-valuemin={0}
            aria-valuemax={ONE_TRIP_SHOTS}
            aria-valuenow={frameCount}
            accessibilityValue={{
              min: 0,
              max: ONE_TRIP_SHOTS,
              now: frameCount,
            }}
            style={styles.liveProgressTrack}
          >
            <View
              style={[
                styles.liveProgressBar,
                { width: `${(frameCount / ONE_TRIP_SHOTS) * 100}%` },
              ]}
            />
          </View>
        </View>
      ) : null}
      <View
        testID="live-camera-cart"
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
                onPress={() => setSearch(undefined)}
              >
                <Text style={styles.liveCancelText}>Hủy</Text>
              </Pressable>
            </View>
            <CatalogSearch
              key={search.query}
              initialQuery={search.query}
              onPick={pick}
            />
          </>
        ) : (
          <SegmentedCartList
            items={lines}
            pending={pending}
            onConfirm={confirmDetection}
            onRequestProduct={requestProduct}
            highlightedId={highlightedRow}
            onHighlight={highlightRow}
            listening={liveActive}
            onSwap={replaceProduct}
            onRequestSwap={requestSwap}
            onSetQty={setQuantity}
            onRemove={removeProduct}
            onFeedbackEdit={emitFeedback}
          />
        )}
      </View>
      <View style={[styles.liveActionBar, { paddingBottom: insets.bottom }]}>
        <LiveCameraControls
          liveActive={liveActive}
          stillOnly={!canDetect}
          disabled={!ready}
          busy={stillScanning || (enrolling && !holding)}
          onToggleLive={toggleLive}
          onHoldStart={startHold}
          onHoldEnd={endHold}
          onPay={pay}
        />
      </View>
      {enrolling ? (
        <QuickEnrollLayer
          currentShot={currentShot}
          acceptedCount={acceptedCount}
          sheetOpen={sheetOpen}
          addingAngle={addingAngle}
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
            if (!selectCurrent(useQuickEnrollStore.getState()))
              setAddingAngle(false);
          }}
          onCloseSheet={closeEnrollment}
          onAddPhoto={() => {
            setAddingAngle(true);
            void captureQuickPhoto().then(() => {
              if (!selectCurrent(useQuickEnrollStore.getState()))
                setAddingAngle(false);
            });
          }}
          oneTrip={{ fixture, preparing: preparingPhotos, spoken }}
          onCreated={(product) => {
            closeEnrollment();
            setNotice(`Đã thêm ${product.name ?? unnamed}`);
          }}
        />
      ) : null}
    </View>
  );
}
