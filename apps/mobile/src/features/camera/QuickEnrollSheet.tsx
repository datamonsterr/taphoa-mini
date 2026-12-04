import { useRef, useState } from 'react';
import { Alert } from 'react-native';

import { ProductForm, type ProductValues } from '@/features/enroll/ProductForm';
import {
  isApiError,
  useCreateProduct,
  type Candidate,
  type Product,
} from '@/lib/api';
import { barcodeConflict } from '@/features/enroll/barcodeConflict';
import { newUuid } from '@/lib/uuid';

import { finishOneTrip } from './oneTrip';
import { OneTripVoice } from './OneTripVoice';

import {
  MAX_SHOTS,
  MIN_SHOTS,
  selectReferences,
  useQuickEnrollStore,
} from './quickEnroll';

type Props = {
  active?: boolean;
  onClose: () => void;
  onAddPhoto: () => void;
  onCreated: (product: Product) => void;
  /** One-trip enrollment: spoken name and price, and the C1 timing on save. */
  oneTrip?: OneTripOptions;
};

export type OneTripOptions = {
  fixture?: string;
  preparing?: boolean;
  spoken?: { name: string; price?: number };
};

const LEGACY_REFERENCE_LIMIT = 8;

export function QuickEnrollSheet({
  active = true,
  onClose,
  onAddPhoto,
  onCreated,
  oneTrip,
}: Props) {
  const shots = useQuickEnrollStore((s) => s.shots);
  const dispatch = useQuickEnrollStore((s) => s.dispatch);
  const create = useCreateProduct();
  const [barcodeError, setBarcodeError] = useState('');
  const [saving, setSaving] = useState(false);
  const productId = useRef<string | null>(null);
  const referenceLimit = useRef(MAX_SHOTS);
  const pending = useRef(false);
  const [sheetSpeech, setSheetSpeech] = useState<OneTripOptions['spoken']>();
  const spoken = sheetSpeech ?? oneTrip?.spoken;
  const accepted = shots.filter((s) => s.status === 'accepted');

  async function save(values: ProductValues, forceNew = false) {
    if (pending.current || oneTrip?.preparing) return;
    const snapshot = useQuickEnrollStore.getState();
    let references = selectReferences(snapshot).slice(
      0,
      referenceLimit.current,
    );
    if (references.length < MIN_SHOTS) return;
    productId.current ??= newUuid();
    pending.current = true;
    setSaving(true);
    try {
      const body = {
        id: productId.current,
        ...values,
        references,
        force_new: forceNew,
      };
      const product = await create.mutateAsync(body).catch((error: unknown) => {
        if (
          references.length <= LEGACY_REFERENCE_LIMIT ||
          !isApiError(error) ||
          error.status !== 409 ||
          error.code !== 'image_limit'
        )
          throw error;
        referenceLimit.current = LEGACY_REFERENCE_LIMIT;
        references = references.slice(0, LEGACY_REFERENCE_LIMIT);
        return create.mutateAsync({ ...body, references });
      });
      if (oneTrip)
        finishOneTrip({
          shot_count: references.length,
          voice_used: spoken !== undefined,
          keyframe_count: snapshot.shots.filter(
            (shot) =>
              shot.videoKeyframe &&
              references.some(({ image_id }) => image_id === shot.imageId),
          ).length,
        });
      onCreated(product);
      if (useQuickEnrollStore.getState().active) dispatch({ type: 'toggle' });
    } catch (error) {
      const conflict = await barcodeConflict(error, values.barcode ?? '');
      if (conflict) {
        setBarcodeError(conflict);
        return;
      }
      if (isApiError(error) && error.code === 'duplicate_suspected') {
        const candidates = error.body.details?.candidates;
        const candidate = Array.isArray(candidates)
          ? (candidates[0] as Candidate | undefined)
          : undefined;
        Alert.alert(
          `Giống "${candidate?.name ?? 'hàng có sẵn'}"?`,
          'Vẫn tạo sản phẩm mới?',
          [
            { text: 'Hủy', style: 'cancel' },
            { text: 'Vẫn tạo món mới', onPress: () => void save(values, true) },
          ],
        );
      } else {
        Alert.alert('Không lưu được', 'Bạn đã nhập vẫn còn, thử lại.');
      }
    } finally {
      pending.current = false;
      setSaving(false);
    }
  }

  return (
    <ProductForm
      spoken={spoken}
      footer={
        oneTrip ? (
          <OneTripVoice
            active={active}
            fixture={oneTrip.fixture}
            autoStart={!oneTrip.fixture && !spoken}
            onResult={({ name, price }) =>
              setSheetSpeech((prev) => ({
                name: name || prev?.name || oneTrip.spoken?.name || '',
                price: price ?? prev?.price ?? oneTrip.spoken?.price,
              }))
            }
          />
        ) : undefined
      }
      testID="quick-enroll-sheet"
      title="Thêm hàng nhanh"
      photos={accepted.map((shot) => ({ id: shot.id, uri: shot.uri }))}
      maxPhotos={MAX_SHOTS}
      minPhotos={MIN_SHOTS}
      onAddPhoto={onAddPhoto}
      onRemovePhoto={(id) => dispatch({ type: 'remove', id })}
      onSave={(values) => void save(values)}
      saving={saving}
      preparingPhotos={oneTrip?.preparing}
      barcodeError={barcodeError}
      onBarcodeChange={() => setBarcodeError('')}
      onClose={() => {
        if (!pending.current) onClose();
      }}
      saveLabel="Lưu sản phẩm"
    />
  );
}
