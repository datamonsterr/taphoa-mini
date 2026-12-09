import {
  useCallback,
  useEffect,
  useRef,
  useState,
  type ComponentProps,
} from 'react';

import type { Detection } from '@/lib/api/types';
import { fill, useT } from '@/lib/i18n';
import { newUuid } from '@/lib/uuid';
import { cartLineKey, useCartStore, type CartLine } from '@/stores/cart';

import type { DraftProduct } from '../voice/draft';
import type { CameraSegmentationOverlay } from './CameraSegmentationOverlay';
import {
  requestCameraSegmentation,
  type CameraPointSegmentation,
} from './cameraSegmentation';
import { restoreLine, swapProduct } from './liveCameraCartEdits';
import { useCameraReview, type CameraScene } from './liveCameraReview';
import type { ClientFeedbackEvent } from './liveMode';
import { detectionBbox, resolveLiveDetections } from './liveScanDetections';
import { recordInteraction } from './liveCameraInteractions';
import type { PendingCartDetection } from './SegmentedCartList';
import { useLiveAgent } from './useLiveAgent';
import { useLiveCameraUndo } from './useLiveCameraUndo';
import { strings } from './strings';
import { useScanFeedback } from './useScanFeedback';

type MissedItem = {
  id: string;
  segmentation: CameraPointSegmentation | null;
  productId?: string;
};

export function useLiveCameraScene({
  unnamed,
  canEnroll,
  onFeedbackEdit,
  onCartOpen,
}: {
  unnamed: string;
  canEnroll: boolean;
  onFeedbackEdit?: (event: ClientFeedbackEvent) => void;
  onCartOpen: () => void;
}) {
  const t = useT(strings);
  const pendingRef = useRef<PendingCartDetection[]>([]);
  const [pending, setPending] = useState<PendingCartDetection[]>([]);
  const [latest, setLatest] = useState<CameraScene>();
  const [highlightedId, setHighlightedId] = useState<string>();
  const [swapRequest, setSwapRequest] = useState<{ id: string }>();
  const [missed, setMissed] = useState<MissedItem>();
  const [segmenting, setSegmenting] = useState(false);
  const segmentRequest = useRef<AbortController | null>(null);
  const clearSegmentation = useCallback(() => {
    segmentRequest.current?.abort();
    segmentRequest.current = null;
    setSegmenting(false);
    setMissed(undefined);
    setHighlightedId(undefined);
    setSwapRequest(undefined);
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
    (scene: CameraScene, preserveMissed?: string) => {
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
      // Keep review rows in their original positions as the seller resolves them.
      // The next capture starts a new review order.
      const reviewOrder = scene.reviewOrder ?? [
        ...new Set([
          ...resolved.pending.map(({ id }) => id),
          ...scene.visible.flatMap(({ id, match }) =>
            match === 'matched' ? [] : [id],
          ),
        ]),
      ];
      setLatest({ ...scene, ...resolved.scene, reviewOrder });
    },
    [unnamed, updatePending],
  );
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
    return sendFeedback({
      ...event,
      proposalId:
        event.proposalId ?? detection?.proposal_id ?? line?.proposalId,
      bbox: event.bbox ?? detectionBbox(detection?.bbox) ?? line?.detectionBbox,
    });
  };
  const { undo, runUndo, removeWithUndo, offerUndo } =
    useLiveCameraUndo(emitFeedback);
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
      onCartOpen();
    },
  });
  useEffect(() => () => segmentRequest.current?.abort(), []);

  const replaceProduct = (
    item: CartLine,
    product: DraftProduct,
    resolveReview = false,
  ) => {
    const restoreLine = swapProduct(item, product);
    if (!restoreLine) return;
    const scanId = latest?.scan.id;
    const previousProducts = [...(latest?.products ?? [])].filter(
      ([id, productId]) =>
        id === item.detectionId ||
        (!item.unitId && productId === item.productId),
    );
    const newlyResolved = resolveReview
      ? (detectionIdsByRow.get(cartLineKey(item)) ?? []).filter(
          (id) => !latest?.resolvedIds?.has(id),
        )
      : [];
    const missedId =
      !item.unitId && missed?.productId === item.productId
        ? missed.id
        : undefined;
    const updateSceneProduct = (restore: boolean) => {
      if (previousProducts.length || newlyResolved.length)
        setLatest((current) => {
          if (!current || current.scan.id !== scanId) return current;
          const products = new Map(current.products);
          for (const [id, previous] of previousProducts) {
            if (!restore || products.get(id) === product.id) {
              products.set(id, restore ? previous : product.id);
            }
          }
          const resolvedIds = new Set(current.resolvedIds);
          for (const id of newlyResolved) {
            if (restore) resolvedIds.delete(id);
            else resolvedIds.add(id);
          }
          return { ...current, products, resolvedIds };
        });
      if (missedId)
        setMissed((current) =>
          current?.id === missedId
            ? { ...current, productId: restore ? item.productId : product.id }
            : current,
        );
    };
    updateSceneProduct(false);
    return () => {
      restoreLine();
      updateSceneProduct(true);
    };
  };

  const swapFromChip = (
    item: CartLine,
    product: DraftProduct,
    swapped?: Promise<string | undefined>,
  ) => {
    const restore = replaceProduct(item, product, true);
    if (!restore) return;
    recordInteraction('chip_replace');
    offerUndo(
      fill(t('segmentSwapDone'), { name: product.name }),
      restore,
      {
        type: 'undo',
        source: 'ui_list',
        scanId: item.scanId,
        detectionId: item.detectionId,
        originalProductId: item.productId,
      },
      swapped,
    );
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
    recordInteraction('chip_replace');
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
          resolvedIds: new Set(current.resolvedIds).add(id),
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
  const onCameraTap: ComponentProps<
    typeof CameraSegmentationOverlay
  >['onTap'] = ({ detection, point, segmentation }) => {
    if (!latest) return;
    if (detection) {
      recordInteraction('segment_tap');
      const item = getDetectionProduct(detection.id);
      setSwapRequest(item && { id: cartLineKey(item) });
      setHighlightedId(detection.id);
      onCartOpen();
      return;
    }
    if (segmentation && missed) {
      recordInteraction('segment_tap');
      const item = getDetectionProduct(missed.id);
      setSwapRequest(item && { id: cartLineKey(item) });
      setHighlightedId(missed.id);
      onCartOpen();
      return;
    }
    const { scan, imageSize } = latest;
    if (!scan.image.id) return;
    recordInteraction('add_missed');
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
      onCartOpen();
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
    recordInteraction('row_tap');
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

  const missedProduct = missed && getDetectionProduct(missed.id);
  const { presentation, detectionIdsByRow, reviewRanks, uncertain } =
    useCameraReview({
      latest,
      missedId: missed?.id,
      lines,
      pending,
      getDetectionProduct,
    });

  const removeCartItem = (
    item: CartLine,
    removed?: Promise<string | undefined>,
  ) =>
    removeWithUndo(
      item.name,
      () => {
        const index = useCartStore
          .getState()
          .lines.findIndex((line) => cartLineKey(line) === cartLineKey(item));
        useCartStore.getState().remove(cartLineKey(item));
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
        ...(item.detectionId && { detectionId: item.detectionId }),
      },
    );

  return {
    lines,
    latest,
    pending,
    missed,
    segmenting,
    highlightedId,
    highlightedRow,
    message,
    submitUtterance,
    chooseCount,
    dismiss,
    isSpeaking,
    undo,
    runUndo,
    emitFeedback,
    clearScene,
    applyDetections,
    replaceProduct,
    swapFromChip,
    swapRequest,
    presentation,
    detectionIdsByRow,
    reviewRanks,
    uncertain,
    missedProduct,
    dismissPending,
    confirmDetection,
    onCameraTap,
    dismissDetection,
    getDetectionProduct,
    highlightRow,
    setHighlightedId,
    removeCartItem,
  };
}
