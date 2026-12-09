import * as Haptics from 'expo-haptics';
import { useLocalSearchParams, useRouter } from 'expo-router';
import { useCallback, useEffect, useMemo, useRef, useState } from 'react';
import { StyleSheet, View } from 'react-native';

import { PressableScale, Text } from '@/components/ui';
import { validBarcode } from '@/features/camera/barcode';
import {
  isApiError,
  useAddProductImage,
  useCreateProduct,
  usePatchProduct,
  useUploadImage,
  type Candidate,
} from '@/lib/api';
import { fetchProductPrefill, type ProductPrefill } from '@/lib/api/prefill';
import { parseCrop } from '@/lib/bbox';
import { formatVnd } from '@/lib/format';
import { newUuid } from '@/lib/uuid';
import { useCartStore } from '@/stores/cart';
import { useWarmRecognition } from '@/features/recognition/useWarmRecognition';
import { colors, radius, space, typography } from '@/theme';

import {
  ProductForm,
  type ProductPhoto,
  type ProductValues,
} from './ProductForm';

import { barcodeConflict } from './barcodeConflict';

import { cropPhoto } from './cropPhoto';
import {
  enrollFailure,
  enrollFailureText,
  type EnrollFailure,
} from './enrollError';
import { toLocalPhoto } from './localPhoto';
import { enqueueProductImport } from './asyncImportQueue';

const FALLBACK_NAME = 'Hàng mới';

export function EnrollScreen() {
  useWarmRecognition();
  const router = useRouter();
  // `scanId` and `detectionId` are the camera's hand-off; CreateProductRequest has no field for
  // them yet. `crop` ("x,y,w,h" in photo pixels) is the pressed detection's box.
  // From the dashboard, `manualLineId`, `name`, `price` and `cropUrl` prefill a sold-without-
  // catalog item; saving then resolves that line.
  const {
    photoUri,
    imageId,
    crop,
    manualLineId,
    name: nameParam,
    price: priceParam,
    cropUrl,
    barcode: barcodeParam,
  } = useLocalSearchParams<{
    photoUri?: string;
    imageId?: string;
    scanId?: string;
    detectionId?: string;
    crop?: string;
    manualLineId?: string;
    name?: string;
    price?: string;
    cropUrl?: string;
    barcode?: string;
  }>();
  const cropRect = parseCrop(crop);
  const upload = useUploadImage();
  const createProduct = useCreateProduct();
  const addImage = useAddProductImage();
  const patchProduct = usePatchProduct();
  const addToCart = useCartStore((s) => s.add);

  // The photo list stays empty until the crop (or the downloaded manual-line crop) is ready, so
  // the whole frame is never uploaded by mistake; if cropping fails it falls back to the photo.
  const remoteCrop = !photoUri && !!cropUrl;
  const [preparing, setPreparing] = useState(
    () => (!!photoUri && !!cropRect) || remoteCrop,
  );
  const [capturedPhotos, setPhotos] = useState<ProductPhoto[]>(() =>
    photoUri && !cropRect ? [{ id: newUuid(), uri: photoUri }] : [],
  );
  useEffect(() => {
    let job: Promise<string> | null = null;
    if (photoUri && cropRect) {
      job = cropPhoto(photoUri, cropRect).catch(() => photoUri);
    } else if (remoteCrop && cropUrl) {
      job = toLocalPhoto(cropUrl);
    }
    if (!job) return undefined;
    let cancelled = false;
    job
      .then((uri) => {
        if (cancelled) return;
        const photo = { id: newUuid(), uri };
        setPhotos((list) => [photo, ...list]);
      })
      .catch(() => undefined)
      .finally(() => {
        if (!cancelled) setPreparing(false);
      });
    return () => {
      cancelled = true;
    };
    // The route params never change while the sheet is open.
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [photoUri, crop, cropUrl]);
  const [barcode, setBarcode] = useState(barcodeParam ?? '');
  const lookupBarcode = validBarcode(barcode) ? barcode : undefined;
  const [prefillResult, setPrefillResult] = useState<{
    barcode: string | undefined;
    imageId: string | undefined;
    product: ProductPrefill | null;
  }>();
  useEffect(() => {
    if (!lookupBarcode && !imageId) return;
    const controller = new AbortController();
    void fetchProductPrefill(
      {
        ...(lookupBarcode ? { barcode: lookupBarcode } : {}),
        ...(imageId ? { image_id: imageId } : {}),
      },
      controller.signal,
    )
      .then((product) => {
        if (!controller.signal.aborted) {
          setPrefillResult({
            barcode: lookupBarcode,
            imageId,
            product: product?.basis === 'none' ? null : product,
          });
        }
      })
      .catch(() => undefined);
    return () => controller.abort();
  }, [lookupBarcode, imageId]);
  const prefill =
    prefillResult &&
    prefillResult.barcode === lookupBarcode &&
    prefillResult.imageId === imageId
      ? prefillResult.product
      : null;
  const suggestedImage = prefill?.image_url;
  const photos = useMemo(
    () =>
      suggestedImage
        ? [{ id: suggestedImage, uri: suggestedImage }, ...capturedPhotos]
        : capturedPhotos,
    [capturedPhotos, suggestedImage],
  );
  const values = useRef<ProductValues>({
    name: nameParam ?? '',
    barcode: barcodeParam ?? '',
    price: Number(priceParam) || 0,
  });
  const [saving, setSaving] = useState(false);
  const [barcodeError, setBarcodeError] = useState('');
  const [failed, setFailed] = useState<EnrollFailure | null>(null);
  // The server found a look-alike: the person decides to merge the photos or to create anyway.
  const [duplicate, setDuplicate] = useState<Candidate | null>(null);
  const productId = useRef(newUuid()).current;
  const uploaded = useRef(new Map<string, string>()).current;

  const close = useCallback(() => router.back(), [router]);

  const save = useCallback(
    async (mode: 'check' | 'force' | 'merge' = 'check') => {
      const { name, price, barcode } = values.current;
      setSaving(true);
      setFailed(null);
      setBarcodeError('');
      try {
        const imageIds: string[] = [];
        for (const [index, photo] of photos.slice(0, 1).entries()) {
          let id = uploaded.get(photo.id);
          if (!id) {
            const uri =
              photo.uri === suggestedImage
                ? await toLocalPhoto(photo.uri)
                : photo.uri;
            const image = await upload.mutateAsync({
              file: {
                uri,
                name: `enroll-${index + 1}.jpg`,
                type: 'image/jpeg',
              },
              purpose: 'enrollment',
            });
            id = image.id;
            uploaded.set(photo.id, id);
          }
          imageIds.push(id);
        }
        if (mode === 'merge' && duplicate) {
          if (barcode)
            await patchProduct.mutateAsync({
              id: duplicate.product_id,
              patch: { barcode },
            });
          for (const imageId of imageIds) {
            await addImage.mutateAsync({
              id: duplicate.product_id,
              image_id: imageId,
            });
          }
          addToCart({
            productId: duplicate.product_id,
            name: duplicate.name ?? FALLBACK_NAME,
            price: duplicate.price,
          });
        } else {
          const trimmed = name.trim();
          const product = await createProduct.mutateAsync({
            id: productId,
            price,
            ...(barcode ? { barcode } : {}),
            image_ids: imageIds,
            force_new: mode === 'force',
            ...(manualLineId ? { from_manual_line_id: manualLineId } : {}),
            ...(trimmed ? { name: trimmed } : {}),
          });
          const extraFrames = photos
            .slice(1)
            .map((photo) => ({ uri: photo.uri }));
          void enqueueProductImport(product.id, extraFrames);
          // A manual line is already sold: enrolling it must not put the product in the cart.
          if (!manualLineId) {
            addToCart({
              productId: product.id,
              name: product.name ?? FALLBACK_NAME,
              price: product.price,
              imageUrl: product.images[0]?.url,
            });
          }
        }
        void Haptics.notificationAsync(
          Haptics.NotificationFeedbackType.Success,
        );
        router.back();
      } catch (error) {
        const conflict = await barcodeConflict(error, barcode ?? '');
        if (conflict) {
          setBarcodeError(conflict);
          return;
        }
        const candidate = duplicateOf(error);
        if (candidate) {
          setDuplicate(candidate);
        } else {
          setFailed(enrollFailure(error));
        }
      } finally {
        setSaving(false);
      }
    },
    [
      photos,
      suggestedImage,
      uploaded,
      upload,
      createProduct,
      addImage,
      patchProduct,
      duplicate,
      productId,
      manualLineId,
      addToCart,
      router,
    ],
  );

  const onSave = useCallback(
    (next: ProductValues) => {
      values.current = next;
      void save();
    },
    [save],
  );
  const onMerge = useCallback(() => {
    void save('merge');
  }, [save]);
  const onForce = useCallback(() => {
    setDuplicate(null);
    void save('force');
  }, [save]);

  return (
    <ProductForm
      photos={photos}
      onSave={onSave}
      onValuesChange={(next) => {
        values.current = next;
      }}
      saving={saving}
      disabled={preparing}
      initialName={nameParam}
      initialPrice={priceParam}
      initialBarcode={barcodeParam}
      prefill={prefill}
      barcodeError={barcodeError}
      onBarcodeChange={(next) => {
        setBarcode(next);
        setBarcodeError('');
      }}
      onClose={close}
      formSupplement={
        duplicate ? (
          <View style={styles.duplicate}>
            <Text accessibilityRole="alert" style={styles.error}>
              {`Giống "${duplicate.name ?? FALLBACK_NAME}" (${formatVnd(duplicate.price)}). Gộp ảnh vào món đó?`}
            </Text>
            <PressableScale
              accessibilityRole="button"
              accessibilityLabel="Gộp ảnh vào món có sẵn"
              disabled={saving}
              onPress={onMerge}
              style={styles.choice}
            >
              <Text style={styles.choiceText}>Gộp ảnh vào món có sẵn</Text>
            </PressableScale>
            <PressableScale
              accessibilityRole="button"
              accessibilityLabel="Vẫn tạo món mới"
              disabled={saving}
              onPress={onForce}
              style={[styles.choice, styles.choiceAlt]}
            >
              <Text style={styles.choiceAltText}>Vẫn tạo món mới</Text>
            </PressableScale>
          </View>
        ) : undefined
      }
      footer={
        <View style={styles.footer}>
          {failed ? (
            <Text accessibilityRole="alert" style={styles.error}>
              {enrollFailureText[failed]}
            </Text>
          ) : null}
        </View>
      }
    ></ProductForm>
  );
}

/** The look-alike the server reported with `409 duplicate_suspected`, if this error is one. */
function duplicateOf(error: unknown): Candidate | null {
  if (!isApiError(error) || error.code !== 'duplicate_suspected') return null;
  const candidates = error.body.details?.candidates;
  return Array.isArray(candidates)
    ? ((candidates[0] as Candidate) ?? null)
    : null;
}

const styles = StyleSheet.create({
  footer: { gap: space[2] },
  duplicate: { gap: space[2] },
  choice: {
    minHeight: 56,
    alignItems: 'center',
    justifyContent: 'center',
    borderRadius: radius.full,
    backgroundColor: colors.ink,
  },
  choiceText: { ...typography.label, color: colors.onInk },
  choiceAlt: { backgroundColor: colors.surfaceSoft },
  choiceAltText: { ...typography.label, color: colors.ink },
  error: { ...typography.label, color: colors.danger, textAlign: 'center' },
});
