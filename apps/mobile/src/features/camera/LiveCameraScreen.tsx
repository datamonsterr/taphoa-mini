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
import { cartLineKey, useCartStore, type CartLine } from '@/stores/cart';
import { useSettingsStore } from '@/stores/settings';
import { space } from '@/theme';

import { CatalogSearch } from '../voice/CatalogSearch';
import type { DraftProduct } from '../voice/draft';
import { LiveCameraControls } from './CameraControls';
import {
  discardProbePhoto,
  takePhoto,
  toUploadFile,
  type PictureTaker,
} from './capture';
import { styles } from './cameraStyles';
import { toCartLines } from './detections';
import {
  isNativeObjectDetectorAvailable,
  LivePreview,
  useNativeCameraEnabled,
} from './LivePreview';
import type { ClientFeedbackEvent } from './liveMode';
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
import { useOneTripCapture } from './useOneTripCapture';
import { useQuickCapture } from './useQuickCapture';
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

type Search = { query: string; item?: CartLine };
const noop = () => {};

const liveAlternatives = ({ candidates }: Detection, unnamed: string) =>
  candidates.map((candidate) => ({
    id: candidate.product_id,
    name: candidate.name ?? unnamed,
    price: candidate.price,
    imageUrl: candidate.thumbnail_url,
  }));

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
  const updatePending = useCallback((detections: PendingCartDetection[]) => {
    pendingRef.current = detections;
    setPending(detections);
  }, []);
  const clearScene = useCallback(() => {
    sceneCounts.current = new Map();
    updatePending([]);
  }, [updatePending]);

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
  const voicePurpose = useRef<'live' | 'catalog' | 'enroll' | undefined>(
    undefined,
  );
  const searchCatalog = (text: string) =>
    setSearch((current) => (current?.item ? current : { query: text }));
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
      if (voicePurpose.current === 'live') searchCatalog(text);
    },
    onFinal: (text) => {
      if (voicePurpose.current === 'enroll') {
        const values = parseNamePrice(text);
        if (values.name || values.price) setSpoken(values);
      } else if (voicePurpose.current === 'catalog') searchCatalog(text);
    },
  });

  const liveActive = focused && requested && !enrolling;
  const autoEnabled = canDetect && liveActive && ready && !holding;
  useEffect(
    () => () => {
      generation.current += 1;
    },
    [autoEnabled, focused],
  );
  useEffect(() => () => cancelVoice(), [cancelVoice]);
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
      const previous = sceneCounts.current;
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
        const selected = Object.fromEntries(
          scan.detections.map(({ id, match }) => [id, match === 'matched']),
        );
        const byId = new Map(
          scan.detections.map((detection) => [detection.id, detection]),
        );
        const { add } = useCartStore.getState();
        const counts = new Map<string, number>();
        for (const line of toCartLines(scan, selected, {}, unnamed)) {
          const count = (counts.get(line.productId) ?? 0) + 1;
          counts.set(line.productId, count);
          if (count <= (previous.get(line.productId) ?? 0)) continue;
          const detection = byId.get(line.detectionId!)!;
          add({
            ...line,
            cropUri: detection.crop_url ?? undefined,
            alternatives: liveAlternatives(detection, unnamed),
          });
        }
        if (sceneCounts.current === previous) {
          sceneCounts.current = counts;
          updatePending(
            scan.detections
              .filter(
                ({ match, candidates }) =>
                  match === 'ambiguous' && candidates.length,
              )
              .map((detection) => ({
                id: detection.id,
                scanId: scan.id,
                cropUri: detection.crop_url ?? undefined,
                alternatives: liveAlternatives(detection, unnamed),
              })),
          );
        }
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
    [unnamed, updatePending],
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
    if (canEnroll || !liveActive) {
      cancelVoice();
      voicePurpose.current = canEnroll ? 'enroll' : 'catalog';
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
    if (voicePurpose.current !== 'live') stopVoice();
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

  const pick = (product: DraftProduct) => {
    if (search?.item) {
      const item = search.item;
      swapProduct(item, product);
      if (item.productId !== product.id)
        onFeedbackEdit?.({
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
      onFeedbackEdit?.({
        type: 'tap_add',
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
  const confirmDetection = (
    detection: PendingCartDetection,
    product: DraftProduct,
  ) => {
    if (!pendingRef.current.includes(detection)) return;
    updatePending(pendingRef.current.filter((item) => item !== detection));
    const { scanId, id: detectionId, cropUri, alternatives } = detection;
    const suggestedProductId = alternatives[0]!.id;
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
      detectionId,
      suggestedProductId,
      cropUri,
      alternatives,
      source: 'multi_photo',
    });
    onFeedbackEdit?.({
      type: 'tap_add',
      scanId,
      detectionId,
      originalProductId: suggestedProductId,
      selectedProductId: product.id,
      quantity: 1,
      source: 'ui_list',
    });
  };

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
          accessible={inventorySwipeEnabled}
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
      <View testID="live-camera-cart" style={styles.liveDock}>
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
            listening={liveActive}
            onSwap={swapProduct}
            onRequestSwap={requestSwap}
            onSetQty={setQuantity}
            onRemove={removeProduct}
            onFeedbackEdit={onFeedbackEdit}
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
