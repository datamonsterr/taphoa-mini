import { Pencil, X } from '@/components/icons';
import { useState, type ReactNode } from 'react';
import { StyleSheet, TextInput, View } from 'react-native';

import { CheckButton, CircleButton, Icon, Text } from '@/components/ui';
import { colors, radius, space, typography } from '@/theme';

import { BarcodeField } from './BarcodeField';
import { validBarcode } from '@/features/camera/barcode';

const MAX_DIGITS = 9;
export type ProductValues = { name: string; price: number; barcode?: string };
export type ProductPhoto = { id: string; uri: string };
type Props = {
  photos: ProductPhoto[];
  minPhotos?: number;
  title?: string;
  onSave: (values: ProductValues) => void;
  onValuesChange?: (values: ProductValues) => void;
  saving: boolean;
  preparingPhotos?: boolean;
  disabled?: boolean;
  onClose: () => void;
  initialName?: string;
  initialPrice?: string;
  initialBarcode?: string;
  spoken?: { name: string; price?: number };
  barcodeError?: string;
  onBarcodeChange?: () => void;
  saveLabel?: string;
  testID?: string;
  footer?: ReactNode;
  formSupplement?: ReactNode;
  children?: ReactNode;
};

export function ProductForm({
  photos,
  minPhotos = 1,
  title,
  onSave,
  onValuesChange,
  saving,
  preparingPhotos = false,
  disabled = false,
  onClose,
  initialName = '',
  initialPrice = '',
  initialBarcode = '',
  spoken,
  barcodeError,
  onBarcodeChange,
  saveLabel = 'Lưu vào kho và thêm vào giỏ',
  testID = 'enroll-form',
  footer,
  formSupplement,
  children,
}: Props) {
  const [barcode, setBarcode] = useState(initialBarcode);
  const [initial] = useState(() => ({
    name: initialName,
    price: initialPrice,
  }));
  const [typedName, setName] = useState<string>();
  const [typedDigits, setDigits] = useState<string>();
  const name = typedName ?? (spoken?.name || initial.name);
  const digits =
    typedDigits ??
    String(
      Math.min(
        Number(spoken?.price ?? initial.price) || 0,
        10 ** MAX_DIGITS - 1,
      ) || '',
    );
  const price = Number(digits || '0');
  const canSave =
    price > 0 &&
    photos.length >= minPhotos &&
    !saving &&
    !preparingPhotos &&
    !disabled &&
    (!barcode || validBarcode(barcode));
  return (
    <View testID={testID} style={styles.root}>
      {title ? (
        <Text accessibilityRole="header" style={styles.title}>
          {title}
        </Text>
      ) : null}
      <View style={styles.header}>
        <CircleButton icon={X} accessibilityLabel="Đóng" onPress={onClose} />
      </View>
      <View style={styles.nameField}>
        <Icon icon={Pencil} color={colors.inkMuted} />
        <TextInput
          value={name}
          onChangeText={(next) => {
            setName(next);
            onValuesChange?.({
              name: next,
              price,
              ...(barcode ? { barcode } : {}),
            });
          }}
          placeholder="Tên"
          placeholderTextColor={colors.inkMuted}
          accessibilityLabel="Tên (không bắt buộc)"
          maxLength={120}
          style={styles.nameInput}
        />
      </View>
      <BarcodeField
        value={barcode}
        disabled={saving}
        error={barcodeError}
        onChange={(next) => {
          setBarcode(next);
          onBarcodeChange?.();
          onValuesChange?.({ name, price, ...(next ? { barcode: next } : {}) });
        }}
      />
      <TextInput
        accessibilityLabel="Giá bán"
        value={digits}
        onChangeText={(value) => {
          const next = value.replace(/\D/g, '').slice(0, MAX_DIGITS);
          setDigits(next);
          onValuesChange?.({
            name,
            price: Number(next || '0'),
            ...(barcode ? { barcode } : {}),
          });
        }}
        keyboardType="number-pad"
        placeholder="Giá bán"
        style={styles.price}
      />
      {formSupplement}
      {children}
      <View style={styles.footer}>
        {footer}
        <CheckButton
          variant="ink"
          accessibilityLabel={saveLabel}
          onPress={() =>
            onSave({
              name: name.trim(),
              price,
              ...(barcode ? { barcode } : {}),
            })
          }
          disabled={!canSave}
          block
        />
      </View>
    </View>
  );
}

const styles = StyleSheet.create({
  root: {
    flex: 1,
    gap: space[3],
    padding: space[4],
    backgroundColor: colors.surface,
  },
  title: {
    ...typography.heading,
    color: colors.ink,
    textAlign: 'center',
  },
  header: { flexDirection: 'row', alignItems: 'center', gap: space[3] },
  nameField: {
    flexDirection: 'row',
    alignItems: 'center',
    gap: 10,
    height: 56,
    paddingHorizontal: 20,
    borderRadius: radius.full,
    backgroundColor: colors.surfaceSoft,
  },
  nameInput: { flex: 1, minWidth: 0, ...typography.body, color: colors.ink },
  price: {
    ...typography.total,
    textAlign: 'center',
    paddingVertical: space[1],
    color: colors.ink,
    fontVariant: ['tabular-nums'],
  },
  footer: { gap: space[2] },
});
