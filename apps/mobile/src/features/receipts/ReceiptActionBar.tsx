import { Banknote, Check, QrCode } from '@/components/icons';
import { ActivityIndicator, StyleSheet, View } from 'react-native';

import { Icon, PressableScale, Text } from '@/components/ui';
import type { ReceiptConfirm } from '@/lib/api';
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

import { ReceiptPriceKeypad } from './ReceiptPrice';
import type { EditableLine } from './receiptReviewLine';
import { strings } from './strings';

export function ReceiptActionBar({
  readonly,
  priceLine,
  count,
  total,
  error,
  busy,
  canConfirm,
  paidWith,
  onPriceChange,
  onPriceDone,
  onPaymentChange,
  onSave,
  onDiscard,
}: {
  readonly: boolean;
  priceLine: EditableLine | undefined;
  count: number;
  total: number;
  error: 'save' | 'offline' | null;
  busy: boolean;
  canConfirm: boolean;
  paidWith: ReceiptConfirm['paid_with'];
  onPriceChange: (lineKey: string, unitPrice: number) => void;
  onPriceDone: () => void;
  onPaymentChange: (paidWith: ReceiptConfirm['paid_with']) => void;
  onSave: () => void;
  onDiscard: () => void;
}) {
  const t = useT(strings);
  return (
    <View style={styles.footer}>
      {!readonly && priceLine ? (
        <ReceiptPriceKeypad
          key={priceLine.key}
          name={priceLine.name}
          price={priceLine.unitPrice}
          onChange={(unitPrice) => onPriceChange(priceLine.key, unitPrice)}
          onDone={onPriceDone}
        />
      ) : (
        <>
          <View style={styles.fields}>
            <Text style={[typography.label, styles.grow]}>
              {readonly ? t('total') : fill(t('itemTotal'), { count })}
            </Text>
            <Text
              accessibilityLabel={t('total')}
              accessibilityLiveRegion="polite"
              style={styles.total}
            >
              {formatVnd(total)}
            </Text>
          </View>
          {error ? (
            <Text accessibilityRole="alert" style={styles.error}>
              {t(error === 'offline' ? 'offlineError' : 'saveError')}
            </Text>
          ) : null}
          {!readonly ? (
            <>
              <View
                accessibilityRole="radiogroup"
                accessibilityLabel={t('payment')}
                style={styles.fields}
              >
                {(['cash_box', 'other'] as const).map((value) => (
                  <PressableScale
                    key={value}
                    accessibilityRole="radio"
                    accessibilityLabel={t(value)}
                    accessibilityState={{
                      checked: paidWith === value,
                      disabled: busy,
                    }}
                    disabled={busy}
                    onPress={() => onPaymentChange(value)}
                    style={[
                      styles.toggle,
                      paidWith === value && styles.toggleOn,
                    ]}
                  >
                    <Icon
                      icon={value === 'cash_box' ? Banknote : QrCode}
                      color={paidWith === value ? colors.onInk : colors.ink}
                    />
                  </PressableScale>
                ))}
                <Text style={[styles.meta, styles.grow]}>
                  {t('expenseHint')}
                </Text>
              </View>
              <Action
                label={t('confirm')}
                success
                disabled={!canConfirm}
                onPress={onSave}
              />
              <PressableScale
                accessibilityRole="button"
                accessibilityLabel={t('discard')}
                disabled={busy}
                onPress={onDiscard}
                style={styles.discard}
              >
                <Text style={styles.error}>{t('discard')}</Text>
              </PressableScale>
              {busy ? (
                <ActivityIndicator accessibilityLabel={t('saving')} />
              ) : null}
            </>
          ) : null}
        </>
      )}
    </View>
  );
}

export function Action({
  label,
  onPress,
  disabled = false,
  success = false,
  check = false,
}: {
  label: string;
  onPress: () => void;
  disabled?: boolean;
  success?: boolean;
  check?: boolean;
}) {
  return (
    <PressableScale
      accessibilityRole="button"
      accessibilityLabel={label}
      accessibilityState={{ disabled }}
      disabled={disabled}
      onPress={onPress}
      style={[
        styles.action,
        success && styles.success,
        disabled && styles.disabled,
      ]}
    >
      {success || check ? <Icon icon={Check} color={colors.onInk} /> : null}
      <Text style={styles.actionText}>{label}</Text>
    </PressableScale>
  );
}

const styles = StyleSheet.create({
  grow: { flex: 1, minWidth: 0 },
  meta: { ...typography.caption, color: colors.inkMuted },
  fields: { flexDirection: 'row', alignItems: 'center', gap: space[2] },
  footer: { padding: space[4], gap: space[3] },
  total: {
    fontFamily: fontFamily.extrabold,
    fontSize: fontSize[28],
    lineHeight: 32,
    fontVariant: ['tabular-nums'],
  },
  toggle: {
    minWidth: 72,
    minHeight: 56,
    borderRadius: radius.full,
    alignItems: 'center',
    justifyContent: 'center',
    backgroundColor: colors.surfaceSoft,
  },
  toggleOn: { backgroundColor: colors.ink },
  action: {
    flexDirection: 'row',
    gap: space[2],
    minHeight: 64,
    padding: space[3],
    borderRadius: radius.full,
    backgroundColor: colors.ink,
    alignItems: 'center',
    justifyContent: 'center',
  },
  success: { backgroundColor: colors.success },
  actionText: { ...typography.label, color: colors.onInk },
  disabled: { opacity: 0.4 },
  error: { ...typography.caption, color: colors.danger },
  discard: {
    minHeight: 56,
    alignItems: 'center',
    justifyContent: 'center',
    borderRadius: radius.full,
  },
});
