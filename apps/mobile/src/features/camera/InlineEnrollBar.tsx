import { ScanBarcode, X } from '@/components/icons';
import { CheckButton, CircleButton, Text } from '@/components/ui';
import { validBarcode } from '@/features/camera/barcode';
import { colors, radius, space, typography } from '@/theme';
import { useState } from 'react';
import {
  KeyboardAvoidingView,
  Platform,
  StyleSheet,
  TextInput,
  View,
} from 'react-native';

export type InlineEnrollValues = {
  name: string;
  price: number;
  barcode?: string;
};

export function InlineEnrollBar({
  onSave,
  onCancel,
  onScan,
  scannedBarcode,
  onClearBarcode,
  saving = false,
}: {
  onSave: (values: InlineEnrollValues) => void;
  onCancel: () => void;
  onScan: () => void;
  scannedBarcode?: string;
  onClearBarcode?: () => void;
  saving?: boolean;
}) {
  const [name, setName] = useState('');
  const [price, setPrice] = useState('');
  const amount = Number(price.replace(/\D/g, '')) || 0;
  return (
    <KeyboardAvoidingView
      behavior={Platform.OS === 'ios' ? 'padding' : undefined}
      style={styles.root}
      testID="inline-enroll-bar"
    >
      <View style={styles.row}>
        <TextInput
          accessibilityLabel="Tên (không bắt buộc)"
          placeholder="Tên sản phẩm"
          value={name}
          onChangeText={setName}
          style={[styles.input, styles.name]}
        />
        <TextInput
          accessibilityLabel="Giá bán"
          placeholder="Giá"
          value={price}
          onChangeText={(value) =>
            setPrice(value.replace(/\D/g, '').slice(0, 9))
          }
          keyboardType="number-pad"
          style={[styles.input, styles.price]}
        />
        <CircleButton
          icon={ScanBarcode}
          accessibilityLabel="Quét mã vạch"
          onPress={onScan}
          disabled={saving}
        />
      </View>
      {scannedBarcode ? (
        <View style={styles.chip}>
          <Text style={styles.chipText}>{scannedBarcode}</Text>
          <CircleButton
            icon={X}
            accessibilityLabel="Xóa mã vạch"
            onPress={onClearBarcode ?? (() => {})}
          />
        </View>
      ) : null}
      <View style={styles.actions}>
        <CircleButton
          icon={X}
          accessibilityLabel="Hủy"
          onPress={onCancel}
          disabled={saving}
        />
        <CheckButton
          accessibilityLabel="Lưu sản phẩm"
          variant="ink"
          onPress={() =>
            onSave({
              name: name.trim(),
              price: amount,
              ...(scannedBarcode && validBarcode(scannedBarcode)
                ? { barcode: scannedBarcode }
                : {}),
            })
          }
          disabled={saving || amount <= 0}
        />
      </View>
    </KeyboardAvoidingView>
  );
}

const styles = StyleSheet.create({
  root: {
    gap: space[2],
    padding: space[3],
    backgroundColor: colors.surface,
    borderTopLeftRadius: radius.lg,
    borderTopRightRadius: radius.lg,
  },
  row: { flexDirection: 'row', alignItems: 'center', gap: space[2] },
  input: {
    minHeight: 48,
    paddingHorizontal: space[3],
    borderRadius: radius.full,
    backgroundColor: colors.surfaceSoft,
    color: colors.ink,
    ...typography.body,
  },
  name: { flex: 1, minWidth: 80 },
  price: { width: 100 },
  chip: {
    alignSelf: 'flex-start',
    flexDirection: 'row',
    alignItems: 'center',
    gap: space[1],
    paddingLeft: space[3],
    borderRadius: radius.full,
    backgroundColor: colors.surfaceSoft,
  },
  chipText: { ...typography.caption, color: colors.ink },
  actions: { flexDirection: 'row', justifyContent: 'flex-end', gap: space[2] },
});
