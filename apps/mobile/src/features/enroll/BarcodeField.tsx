import { ScanBarcode, X } from '@/components/icons';
import { CircleButton, Text } from '@/components/ui';
import { validBarcode } from '@/features/camera/barcode';
import { colors, radius, space, typography } from '@/theme';
import { CameraView, useCameraPermissions } from 'expo-camera';
import { useRef, useState } from 'react';
import { Modal, StyleSheet, View } from 'react-native';

export function BarcodeField({
  value,
  onChange,
  disabled = false,
  error,
  onScan,
  scanning = false,
}: {
  value: string;
  onChange: (code: string) => void;
  disabled?: boolean;
  error?: string;
  onScan?: () => void;
  scanning?: boolean;
}) {
  const [scanningLocal, setScanningLocal] = useState(false);
  const [permission, requestPermission] = useCameraPermissions();
  const scanned = useRef(false);
  return (
    <View style={styles.group}>
      {value ? (
        <View style={styles.chip}>
          <Text style={styles.value}>{value}</Text>
          <CircleButton
            icon={X}
            accessibilityLabel="Xóa mã vạch"
            onPress={() => onChange('')}
            disabled={disabled}
          />
        </View>
      ) : null}
      <CircleButton
        icon={ScanBarcode}
        accessibilityLabel={scanning ? 'Dừng quét mã vạch' : 'Quét mã vạch'}
        disabled={disabled}
        onPress={() => {
          if (onScan) return onScan();
          scanned.current = false;
          setScanningLocal(true);
          if (!permission?.granted) void requestPermission();
        }}
      />
      {error || (value && !validBarcode(value)) ? (
        <Text accessibilityRole="alert" style={styles.error}>
          {error || 'Mã vạch cần 6–20 chữ số'}
        </Text>
      ) : null}
      {scanningLocal ? (
        <Modal
          onRequestClose={() => setScanningLocal(false)}
          animationType="slide"
        >
          {permission?.granted ? (
            <CameraView
              style={styles.camera}
              facing="back"
              barcodeScannerSettings={{
                barcodeTypes: ['ean13', 'ean8', 'upc_a', 'upc_e', 'code128'],
              }}
              onBarcodeScanned={({ data }) => {
                if (scanned.current || !validBarcode(data)) return;
                scanned.current = true;
                onChange(data);
                setScanningLocal(false);
              }}
            />
          ) : (
            <Text style={styles.error}>Cần quyền camera để quét mã vạch</Text>
          )}
        </Modal>
      ) : null}
    </View>
  );
}

const styles = StyleSheet.create({
  group: { flexDirection: 'row', alignItems: 'center', gap: space[2] },
  chip: {
    flexDirection: 'row',
    alignItems: 'center',
    gap: space[2],
    paddingLeft: space[3],
    borderRadius: radius.full,
    backgroundColor: colors.surfaceSoft,
  },
  value: { ...typography.caption, color: colors.ink },
  error: { ...typography.caption, color: colors.danger },
  camera: { flex: 1, backgroundColor: colors.cameraBg },
});
