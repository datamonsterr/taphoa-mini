import { useRef, useState } from 'react';
import { Alert, View } from 'react-native';

import { InlineEnrollBar, type InlineEnrollValues } from './InlineEnrollBar';
import { enqueueProductImport } from '@/features/enroll/asyncImportQueue';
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
  MIN_SHOTS,
  selectReferences,
  useQuickEnrollStore,
} from './quickEnroll';

type Props = {
  active?: boolean;
  onClose: () => void;
  onCreated: (product: Product) => void;
  /** One-trip enrollment: spoken name and price, and the C1 timing on save. */
  oneTrip?: OneTripOptions;
  scanning?: boolean;
  scannedBarcode?: string;
  onScan: () => void;
  onClearBarcode: () => void;
};

export type OneTripOptions = {
  fixture?: string;
  spoken?: { name: string; price?: number };
};

export function QuickEnrollForm({
  active = true,
  onClose,
  onCreated,
  oneTrip,
  scanning,
  scannedBarcode,
  onScan,
  onClearBarcode,
}: Props) {
  const dispatch = useQuickEnrollStore((s) => s.dispatch);
  const referenceCount = useQuickEnrollStore((s) => selectReferences(s).length);
  const create = useCreateProduct();
  const [barcodeError, setBarcodeError] = useState('');
  const [saving, setSaving] = useState(false);
  const productId = useRef<string | null>(null);
  const pending = useRef(false);
  const [speechDraft, setSpeechDraft] = useState<OneTripOptions['spoken']>();
  const spoken = speechDraft ?? oneTrip?.spoken;

  async function save(values: InlineEnrollValues, forceNew = false) {
    if (pending.current) return;
    const snapshot = useQuickEnrollStore.getState();
    let references = selectReferences(snapshot).slice(0, MIN_SHOTS);
    if (references.length < MIN_SHOTS) return;
    productId.current ??= newUuid();
    pending.current = true;
    setSaving(true);
    try {
      const product = await create.mutateAsync({
        id: productId.current,
        ...values,
        references,
        force_new: forceNew,
      });
      const imported = snapshot.shots
        .filter((shot) => shot.uri)
        .filter(
          (shot) =>
            !references.some(
              (reference) => reference.image_id === shot.imageId,
            ),
        )
        .map((shot) => ({
          uri: shot.uri,
          width: shot.width,
          height: shot.height,
        }));
      void enqueueProductImport(product.id, imported);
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
    <View style={{ position: 'absolute', left: 0, right: 0, bottom: 104 }}>
      <InlineEnrollBar
        scannedBarcode={scannedBarcode}
        initialName={spoken?.name}
        initialPrice={spoken?.price}
        barcodeError={barcodeError}
        saveDisabled={referenceCount < MIN_SHOTS}
        scanning={scanning}
        onScan={onScan}
        onClearBarcode={onClearBarcode}
        onSave={(values) => void save(values)}
        saving={saving}
        onCancel={() => {
          if (!pending.current) onClose();
        }}
      />
      {oneTrip ? (
        <OneTripVoice
          active={active}
          fixture={oneTrip.fixture}
          autoStart={!oneTrip.fixture && !spoken}
          onResult={({ name, price }) =>
            setSpeechDraft((prev) => ({
              name: name || prev?.name || oneTrip.spoken?.name || '',
              price: price ?? prev?.price ?? oneTrip.spoken?.price,
            }))
          }
        />
      ) : null}
    </View>
  );
}
