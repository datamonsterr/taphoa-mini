import { useCameraPermissions } from 'expo-camera';
import { useIsFocused, useRouter } from 'expo-router';
import { StatusBar } from 'expo-status-bar';
import { useCallback, useEffect, useRef, useState } from 'react';
import { Text, View } from 'react-native';
import { useSafeAreaInsets } from 'react-native-safe-area-context';

import { useVoiceInput } from '@/features/assistant/voice/useVoiceInput';
import { useCanEnroll } from '@/features/auth/useMembership';
import { useWarmRecognition } from '@/features/recognition/useWarmRecognition';
import { InteractiveTutorialOverlay } from '@/features/tutorial/InteractiveTutorialOverlay';
import { useUploadImage } from '@/lib/api';
import { formatVnd } from '@/lib/format';
import { useT } from '@/lib/i18n';
import { selectCount, selectTotal, useCartStore } from '@/stores/cart';
import { useSettingsStore } from '@/stores/settings';
import { space } from '@/theme';

import { AgentChatOverlay } from './AgentChatOverlay';
import { LiveCameraControls } from './CameraControls';
import type { PictureTaker } from './capture';
import { styles } from './cameraStyles';
import { setQuantity } from './liveCameraCartEdits';
import {
  recordCapture,
  recordInteraction,
  useCheckoutBasketSync,
  useLiveCameraInteractions,
} from './liveCameraInteractions';
import { LiveCameraCart } from './LiveCameraCart';
import { LiveCameraFinder } from './LiveCameraFinder';
import type { ClientFeedbackEvent } from './liveMode';
import {
  isNativeObjectDetectorAvailable,
  useNativeCameraEnabled,
} from './LivePreview';
import { ONE_TRIP_ANGLE_TIPS, parseNamePrice } from './oneTrip';
import { selectCurrent, useQuickEnrollStore } from './quickEnroll';
import { QuickEnrollLayer } from './QuickEnrollLayer';
import { strings } from './strings';
import { UndoToast } from './UndoToast';
import { useLiveCameraCapture } from './useLiveCameraCapture';
import { useLiveCameraScene } from './useLiveCameraScene';
import { useLiveCameraSearch } from './useLiveCameraSearch';
import { useOneTripCapture } from './useOneTripCapture';
import { useQuickCapture } from './useQuickCapture';
import { isVideoEnrollEnabled } from './videoEnroll/flags';

export type LiveCameraScreenProps = {
  fixture?: string;
  onFeedbackEdit?: (event: ClientFeedbackEvent) => void;
};

const noop = () => {};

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
  const [ready, setReady] = useState(false);
  const [cartOpen, setCartOpen] = useState(false);
  const [tutorialStep, setTutorialStep] = useState(1);
  const tutorialCompleted = useSettingsStore(
    (state) => state.tutorialCompleted,
  );
  const setTutorialCompleted = useSettingsStore(
    (state) => state.setTutorialCompleted,
  );
  const [micStarting, setMicStarting] = useState(false);
  const [holding, setHolding] = useState(false);
  const nativeCamera = useNativeCameraEnabled();
  const canDetect = nativeCamera && isNativeObjectDetectorAvailable();
  const canEnroll = useCanEnroll();
  const { preserveReviewOnPayRef, onVideoStart, cancelStandaloneSweep } =
    useLiveCameraInteractions();
  const [enrolling, setEnrolling] = useState(false);
  const enrollmentGeneration = useRef(0);
  const [formOpen, setFormOpen] = useState(false);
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
    onVideoStart,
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

  const language = useSettingsStore((state) => state.language);
  const scene = useLiveCameraScene({
    unnamed,
    canEnroll,
    onFeedbackEdit,
    onCartOpen: () => setCartOpen(true),
  });
  const {
    latest,
    pending,
    message,
    submitUtterance,
    chooseCount,
    dismiss,
    isSpeaking,
    clearScene,
    applyDetections,
    undo,
    runUndo,
    emitFeedback,
    confirmDetection,
  } = scene;
  const {
    search,
    setSearch,
    closeSearch,
    barcodeSwap,
    setBarcodeSwap,
    pick,
    requestSwap,
    requestProduct,
    scanningRef,
    scanningBarcode,
    setScanningBarcode,
    scannedBarcode,
    setScannedBarcode,
    handleBarcodeScanned,
  } = useLiveCameraSearch({ scene, scanId: latest?.scan.id });
  const count = useCartStore(selectCount);
  const total = formatVnd(useCartStore(selectTotal));
  const canOpenCart = !!latest || count > 0;
  const collapseCart = useCallback(() => {
    setCartOpen(false);
    if (tutorialStep === 3) setTutorialStep(4);
  }, [tutorialStep]);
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
      if (useQuickEnrollStore.getState().active && enrolling)
        dispatch({ type: 'toggle' });
    },
    [dispatch, enrolling],
  );

  const prepareCapture = () => {
    setCartOpen(false);
    closeSearch();
    stopMic();
  };
  const resetScene = useCallback(() => {
    setCartOpen(false);
    closeSearch();
    clearScene();
    stopMic();
    dismiss();
  }, [clearScene, closeSearch, stopMic, dismiss]);
  const { frozen, stillScanning, notice, setNotice, capture, resetCapture } =
    useLiveCameraCapture({
      focused,
      ready,
      cameraRef,
      onCameraNotReady: () => setReady(false),
      onPrepare: prepareCapture,
      onShutter: () => {
        preserveReviewOnPayRef.current = false;
        recordCapture();
      },
      onReset: resetScene,
      onScan: (scan) => {
        applyDetections(scan);
        setCartOpen(true);
        if (tutorialStep === 2) setTutorialStep(3);
      },
    });

  useCheckoutBasketSync({
    count,
    uncertain: scene.uncertain,
    hasScene: !!latest,
    preserveReviewOnPayRef,
    settled: !undo && !stillScanning,
  });

  useEffect(() => {
    if (!focused) {
      cancelStandaloneSweep();
      enrollmentGeneration.current += 1;
      // eslint-disable-next-line react-hooks/set-state-in-effect
      setHolding(false);
      setEnrolling(false);
      setFormOpen(false);
      scanningRef.current = false;
      setScanningBarcode(false);
      resetCapture();
    }
  }, [
    focused,
    resetCapture,
    scanningRef,
    setScanningBarcode,
    cancelStandaloneSweep,
  ]);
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
    cancelStandaloneSweep();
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
    recordInteraction('pay');
    // The camera scene is discarded during navigation, but its review count belongs to this sale.
    preserveReviewOnPayRef.current = true;
    resetCapture();
    router.push('/pay');
  };
  const speakSwapQuery = () => {
    voicePurpose.current = 'swap';
    void startVoice();
  };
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
  const statusText =
    notice ||
    (enrolling && oneTripCapturing
      ? 'Đang ghi hình sản phẩm…'
      : scene.segmenting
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
      <LiveCameraFinder
        focused={focused}
        permission={permission}
        requestPermission={requestPermission}
        photoUri={frozen?.uri}
        barcodeSwap={barcodeSwap}
        preview={{
          cameraRef,
          onReadyChange: setReady,
          onBarcodeScanned: handleBarcodeScanned,
          scanningRef,
          dropHandler: false,
          objectDetection: false,
          prepareVideoDetection: enrolling && videoAvailable && !formOpen,
          onVideoFrame: video ? onVideoFrame : undefined,
        }}
        enrolling={enrolling}
        stillScanning={stillScanning}
        searching={!!search}
        inventorySwipeEnabled={inventorySwipeEnabled}
        openInventory={openInventory}
        scene={scene}
        video={video}
        onVideoTap={onVideoTap}
        topInset={insets.top}
      />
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
        <LiveCameraCart
          search={search}
          closeSearch={closeSearch}
          pick={pick}
          barcodeSwap={barcodeSwap}
          toggleBarcodeSwap={() => setBarcodeSwap((on) => !on)}
          voiceAvailable={voiceAvailable}
          speakSwapQuery={speakSwapQuery}
          listening={listening}
          collapseCart={collapseCart}
          list={{
            items: scene.lines,
            pending,
            presentation: scene.presentation,
            detectionIdsByRow: scene.detectionIdsByRow,
            reviewRanks: scene.reviewRanks,
            swapRequest: scene.swapRequest,
            onConfirm: confirmDetection,
            onRequestProduct: requestProduct,
            highlightedId: scene.highlightedRow,
            onHighlight: scene.highlightRow,
            onSwap: scene.swapFromChip,
            onRequestSwap: requestSwap,
            onSetQty: (item, qty) => {
              recordInteraction('qty_change');
              setQuantity(item, qty);
              if (tutorialStep === 3) setTutorialStep(4);
            },
            onRemove: scene.removeCartItem,
            onDismiss: scene.dismissPending,
            onFeedbackEdit: emitFeedback,
          }}
          count={count}
          total={total}
          pay={pay}
        />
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
