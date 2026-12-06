import { StyleSheet, View } from 'react-native';

import { PointOverlay } from '@/components/camera';
import type { Product } from '@/lib/api';

import type { QuickPoint, Shot } from './quickEnroll';
import { QuickEnrollForm, type OneTripOptions } from './QuickEnrollForm';

type Props = {
  currentShot: Shot | undefined;
  acceptedCount: number;
  formOpen: boolean;
  onTap: (point: QuickPoint) => void;
  onUndo: () => void;
  onRetake: () => void;
  onNext: () => void;
  onCloseForm: () => void;
  onCreated: (product: Product) => void;
  oneTrip?: OneTripOptions;
  scanning?: boolean;
  scannedBarcode?: string;
  onScan?: () => void;
  onClearBarcode?: () => void;
};

/** Quick-enroll overlays the point prompt and inline product form on the camera. */
export function QuickEnrollLayer({
  currentShot,
  acceptedCount,
  formOpen,
  onTap,
  onUndo,
  onRetake,
  onNext,
  onCloseForm,
  onCreated,
  oneTrip,
  scanning,
  scannedBarcode,
  onScan,
  onClearBarcode,
}: Props) {
  return (
    <>
      {currentShot ? (
        <PointOverlay
          key={currentShot.id}
          shot={currentShot}
          tapDisabled={!currentShot.imageId}
          index={acceptedCount}
          acceptedCount={acceptedCount}
          onTap={onTap}
          onUndo={onUndo}
          onRetake={onRetake}
          onNext={onNext}
        />
      ) : null}
      {formOpen ? (
        <View pointerEvents="box-none" style={StyleSheet.absoluteFill}>
          <View style={StyleSheet.absoluteFill} pointerEvents="box-none">
            <QuickEnrollForm
              active={formOpen}
              onClose={onCloseForm}
              onCreated={onCreated}
              oneTrip={oneTrip}
              scanning={scanning}
              scannedBarcode={scannedBarcode}
              onScan={onScan ?? (() => {})}
              onClearBarcode={onClearBarcode ?? (() => {})}
            />
          </View>
        </View>
      ) : null}
    </>
  );
}
