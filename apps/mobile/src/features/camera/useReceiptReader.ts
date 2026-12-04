import { useIsFocused, useRouter } from 'expo-router';
import { useEffect, useRef, useState, type RefObject } from 'react';

import {
  isApiError,
  isRateLimited,
  useCreateReceipt,
  useUploadImage,
} from '@/lib/api';
import { useT } from '@/lib/i18n';

import { discardProbePhoto, takePhoto, type PictureTaker } from './capture';
import { strings } from './strings';

export function useReceiptReader(cameraRef: RefObject<PictureTaker | null>) {
  const router = useRouter();
  const focused = useIsFocused();
  const t = useT(strings);
  const [notice, setNotice] = useState('');
  const receiptCreate = useCreateReceipt();
  const receiptPending = useRef(false);
  const [readingReceipt, setReadingReceipt] = useState(false);
  const { mutateAsync: uploadImage } = useUploadImage();
  const retryInput = useRef<{ image_id: string } | undefined>(undefined);
  const generation = useRef(0);
  useEffect(
    () => () => {
      generation.current += 1;
      retryInput.current = undefined;
    },
    [focused],
  );

  const readReceipt = async () => {
    if (receiptPending.current || !focused || !cameraRef.current) return;
    const mine = generation.current;
    let uri: string | undefined;
    receiptPending.current = true;
    setReadingReceipt(true);
    setNotice('');
    const started = performance.now();
    try {
      if (!retryInput.current) {
        const shot = await takePhoto(cameraRef.current);
        uri = shot.uri;
        if (mine !== generation.current) return;
        const image = await uploadImage({
          file: { uri, name: 'receipt.jpg', type: 'image/jpeg' },
          purpose: 'other',
        });
        if (mine !== generation.current) return;
        retryInput.current = { image_id: image.id };
      }
      const receipt = await receiptCreate.mutateAsync(retryInput.current);
      if (mine !== generation.current) return;
      retryInput.current = undefined;
      router.push({ pathname: '/receipts', params: { receiptId: receipt.id } });
      console.info('receipt.tap_to_navigation', {
        duration_ms: Math.round(performance.now() - started),
      });
    } catch (error) {
      if (mine !== generation.current) return;
      if (isApiError(error) && error.status < 500)
        retryInput.current = undefined;
      setNotice(
        t(
          isApiError(error) && error.status === 403
            ? 'receiptPermission'
            : isRateLimited(error)
              ? 'receiptRateLimited'
              : isApiError(error) && error.code === 'no_text'
                ? 'receiptNoText'
                : 'receiptRetry',
        ),
      );
    } finally {
      if (uri) discardProbePhoto(uri);
      receiptPending.current = false;
      setReadingReceipt(false);
    }
  };
  useEffect(() => {
    if (!notice) return;
    const timer = setTimeout(() => setNotice(''), 4000);
    return () => clearTimeout(timer);
  }, [notice]);
  return { notice, readingReceipt, readReceipt };
}
