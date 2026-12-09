import type { BarcodeScanningResult } from 'expo-camera';
import { useCallback, useEffect, useRef, useState } from 'react';

import { useLookupBarcode } from '@/lib/api';
import { useCartStore, type CartLine } from '@/stores/cart';

import type { DraftProduct } from '../voice/draft';
import { validBarcode } from './barcode';
import type { Search } from './LiveCameraCart';
import type { PendingCartDetection } from './SegmentedCartList';
import { useBarcodeScanner } from './useBarcodeScanner';
import type { useLiveCameraScene } from './useLiveCameraScene';

const noop = () => {};

export function useLiveCameraSearch({
  scene,
  scanId,
}: {
  scene: Pick<
    ReturnType<typeof useLiveCameraScene>,
    'confirmDetection' | 'replaceProduct' | 'emitFeedback' | 'setHighlightedId'
  >;
  scanId?: string;
}) {
  const { confirmDetection, replaceProduct, emitFeedback, setHighlightedId } =
    scene;
  const scanningRef = useRef(false);
  const [scanningBarcode, setScanningBarcode] = useState(false);
  const [scannedBarcode, setScannedBarcode] = useState<string>();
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
  const [search, setSearch] = useState<Search>();
  const barcodeSwap = barcodeSwapOn && !!search;
  /** Closing the sheet always ends barcode swap mode, so reopening never auto-scans. */
  const closeSearch = useCallback(() => {
    setSearch(undefined);
    setBarcodeSwap(false);
  }, []);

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
        scanId: scanId,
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
  const requestSwap = useCallback((item: CartLine) => {
    setSearch({ query: '', item });
  }, []);
  const requestProduct = (detection: PendingCartDetection) => {
    setHighlightedId(detection.id);
    setSearch({ query: '', detection });
  };

  return {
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
  };
}
