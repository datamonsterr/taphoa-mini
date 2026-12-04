import { useCameraPermissions } from 'expo-camera';
import { useIsFocused, useLocalSearchParams } from 'expo-router';
import { StatusBar } from 'expo-status-bar';
import { useRef, useState } from 'react';
import { ActivityIndicator, Linking, Text, View } from 'react-native';
import { useSafeAreaInsets } from 'react-native-safe-area-context';

import { Shutter } from '@/components/camera';
import { useCanEnroll } from '@/features/auth/useMembership';
import { useT } from '@/lib/i18n';
import { camera, space } from '@/theme';

import { ReceiptToast } from '../receipts/ReceiptToast';
import { fixtureName } from '../voice/fixture';
import { styles } from './cameraStyles';
import type { PictureTaker } from './capture';
import {
  LiveCameraScreen,
  type LiveCameraScreenProps,
} from './LiveCameraScreen';
import { LivePreview } from './LivePreview';
import { PermissionPrompt } from './PermissionPrompt';
import { strings } from './strings';
import { useReceiptReader } from './useReceiptReader';

const ignoreBarcode = () => {};

export function CameraScreen({
  onFeedbackEdit,
}: Pick<LiveCameraScreenProps, 'onFeedbackEdit'> = {}) {
  const params = useLocalSearchParams<{
    entry?: string;
    mode?: string;
    fixture?: string;
  }>();
  if (params.entry === 'receipt' || params.mode === 'receipt') {
    return <ReceiptCameraScreen />;
  }
  return (
    <LiveCameraScreen
      fixture={fixtureName(params.fixture)}
      onFeedbackEdit={onFeedbackEdit}
    />
  );
}

function ReceiptCameraScreen() {
  const t = useT(strings);
  const insets = useSafeAreaInsets();
  const focused = useIsFocused();
  const canEnroll = useCanEnroll();
  const [permission, requestPermission] = useCameraPermissions();
  const [ready, setReady] = useState(false);
  const cameraRef = useRef<PictureTaker>(null);
  const scanningRef = useRef(false);
  const { notice, readingReceipt, readReceipt } = useReceiptReader(cameraRef);

  return (
    <View testID="receipt-camera-screen" style={styles.liveScreen}>
      {focused ? <StatusBar style="light" /> : null}
      <View style={styles.liveFinder}>
        {focused && permission?.granted ? (
          <LivePreview
            cameraRef={cameraRef}
            onReadyChange={setReady}
            onBarcodeScanned={ignoreBarcode}
            scanningRef={scanningRef}
            dropHandler
          />
        ) : null}
        {permission && !permission.granted ? (
          <PermissionPrompt
            title={t('receiptCameraPermissionTitle')}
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
      </View>
      <View
        style={[
          styles.receiptActions,
          { paddingBottom: insets.bottom + space[2] },
        ]}
      >
        {notice || !canEnroll ? (
          <Text accessibilityLiveRegion="polite" style={styles.receiptNotice}>
            {notice || t('receiptPermission')}
          </Text>
        ) : null}
        <Shutter
          label={t('receiptShutter')}
          busy={!focused || !ready || !canEnroll || readingReceipt}
          onPress={() => void readReceipt()}
        />
      </View>
      {readingReceipt ? (
        <View
          accessibilityViewIsModal
          accessibilityLabel={t('readingReceipt')}
          style={styles.receiptBusy}
        >
          <ActivityIndicator size="large" color={camera.white} />
          <Text style={styles.receiptNotice}>{t('readingReceipt')}</Text>
        </View>
      ) : null}
      <ReceiptToast />
    </View>
  );
}
