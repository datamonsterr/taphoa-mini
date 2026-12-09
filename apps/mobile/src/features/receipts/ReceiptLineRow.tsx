import { ChevronRight, Trash2 } from '@/components/icons';
import { StyleSheet, View } from 'react-native';

import { Icon, PressableScale, Text } from '@/components/ui';
import { useProduct } from '@/lib/api';
import { formatVnd } from '@/lib/format';
import { fill, useT } from '@/lib/i18n';
import {
  colors,
  fontFamily,
  fontSize,
  radius,
  space,
  typography,
} from '@/theme';

import { ReceiptLineStatus } from './ReceiptLineStatus';
import { ReceiptPricePill } from './ReceiptPrice';
import { ReceiptQuantityStepper } from './ReceiptQuantityStepper';
import { lineTotal, type EditableLine } from './receiptReviewLine';
import { strings } from './strings';

function ProductChip({
  line,
  disabled,
  onPress,
}: {
  line: EditableLine;
  disabled: boolean;
  onPress: () => void;
}) {
  const t = useT(strings);
  const product = useProduct(line.productId ?? undefined);
  const name =
    product.data?.name ??
    line.line?.candidates.find((c) => c.product_id === line.productId)?.name ??
    line.name;
  return (
    <PressableScale
      accessibilityRole="button"
      accessibilityLabel={`${name}, ${t('changeProduct')}`}
      disabled={disabled}
      accessibilityState={{ disabled }}
      onPress={onPress}
      style={styles.product}
    >
      <Text numberOfLines={1} style={[styles.name, styles.grow]}>
        {name}
      </Text>
      <Icon icon={ChevronRight} size={20} color={colors.inkMuted} />
    </PressableScale>
  );
}

export function ReceiptLineRow({
  line,
  disabled,
  editingPrice,
  onPick,
  onDrop,
  onQuantityChange,
  onEditPrice,
}: {
  line: EditableLine;
  disabled: boolean;
  editingPrice: boolean;
  onPick: () => void;
  onDrop: () => void;
  onQuantityChange: (quantity: number) => void;
  onEditPrice: () => void;
}) {
  const t = useT(strings);
  return (
    <View
      testID="receipt-review-line"
      style={[styles.line, !line.productId && styles.unmatched]}
    >
      <View style={styles.fields}>
        <View style={styles.grow}>
          <ProductChip line={line} disabled={disabled} onPress={onPick} />
        </View>
        <ReceiptLineStatus productId={line.productId} price={line.unitPrice} />
        <PressableScale
          accessibilityRole="button"
          accessibilityLabel={`${t('drop')} ${line.name}`}
          accessibilityState={{ disabled }}
          disabled={disabled}
          hitSlop={10}
          onPress={onDrop}
          style={styles.drop}
        >
          <Icon icon={Trash2} size={20} color={colors.inkMuted} />
        </PressableScale>
      </View>
      {line.line?.raw_text ? (
        <Text style={styles.meta}>
          {fill(t('source'), { text: line.line.raw_text })}
        </Text>
      ) : null}
      <View style={styles.amounts}>
        <ReceiptQuantityStepper
          name={line.name}
          value={line.quantity}
          disabled={disabled}
          onChange={onQuantityChange}
        />
        <Text style={styles.meta}>×</Text>
        <ReceiptPricePill
          name={line.name}
          price={line.unitPrice}
          disabled={disabled}
          editing={editingPrice}
          onPress={onEditPrice}
        />
        <Text
          numberOfLines={1}
          adjustsFontSizeToFit
          minimumFontScale={0.7}
          accessibilityLabel={`${t('cost')}: ${line.name}`}
          style={styles.lineTotal}
        >
          {formatVnd(lineTotal(line))}
        </Text>
      </View>
    </View>
  );
}

const styles = StyleSheet.create({
  grow: { flex: 1, minWidth: 0 },
  name: {
    fontFamily: fontFamily.semibold,
    fontSize: fontSize[17],
    lineHeight: 22,
  },
  meta: { ...typography.caption, color: colors.inkMuted },
  line: {
    gap: space[2],
    padding: space[3],
    borderRadius: radius.md,
    backgroundColor: colors.surfaceSoft,
  },
  unmatched: { backgroundColor: colors.warningSoft },
  product: {
    minHeight: 40,
    flexDirection: 'row',
    alignItems: 'center',
    gap: space[2],
  },
  fields: { flexDirection: 'row', alignItems: 'center', gap: space[2] },
  // Board 19b: stepper, ×, unit price and line total share one row.
  amounts: { flexDirection: 'row', alignItems: 'center', gap: space[1] },
  lineTotal: {
    fontFamily: fontFamily.extrabold,
    fontSize: fontSize[16],
    lineHeight: 22,
    textAlign: 'right',
    flex: 1,
    flexShrink: 0,
    minWidth: 0,
    fontVariant: ['tabular-nums'],
  },
  drop: {
    width: 36,
    height: 36,
    alignItems: 'center',
    justifyContent: 'center',
    borderRadius: radius.full,
  },
});
