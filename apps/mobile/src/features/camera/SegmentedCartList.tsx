import { memo, useState } from 'react';
import { FlatList, Pressable, StyleSheet, Text, View } from 'react-native';

import { Minus, Plus, RefreshCw, Trash2 } from '@/components/icons';
import { Icon } from '@/components/ui/Icon';
import { formatVnd } from '@/lib/format';
import { cartLineKey, type CartLine } from '@/stores/cart';
import { colors, radius, space, typography } from '@/theme';

import { LineThumb } from '../checkout/LineThumb';
import type { DraftProduct } from '../voice/draft';
import type { ClientFeedbackEvent } from './liveMode';

export type SegmentedCartItem = CartLine;
export type PendingCartDetection = {
  id: string;
  scanId: string;
  cropUri?: string;
  alternatives: DraftProduct[];
};

type Props = {
  items: SegmentedCartItem[];
  pending?: PendingCartDetection[];
  onConfirm?: (detection: PendingCartDetection, product: DraftProduct) => void;
  listening?: boolean;
  onSwap: (item: SegmentedCartItem, product: DraftProduct) => void;
  onRequestSwap?: (item: SegmentedCartItem) => void;
  onSetQty: (item: SegmentedCartItem, quantity: number) => void;
  onRemove: (item: SegmentedCartItem) => void;
  onFeedbackEdit?: (event: ClientFeedbackEvent) => void;
};

export const SegmentedCartList = memo(function SegmentedCartList({
  items,
  pending,
  onConfirm,
  listening,
  onSwap,
  onRequestSwap,
  onSetQty,
  onRemove,
  onFeedbackEdit,
}: Props) {
  const [openKey, setOpenKey] = useState<string>();

  return (
    <FlatList
      testID="segmented-cart-list"
      data={items}
      keyExtractor={cartLineKey}
      keyboardShouldPersistTaps="handled"
      ListHeaderComponent={
        pending?.length ? (
          <>
            {pending.map((detection) => (
              <View key={detection.id} style={styles.item}>
                <View style={styles.info}>
                  <LineThumb uri={detection.cropUri} dimension={40} />
                  <Text style={styles.name}>Chọn sản phẩm để thêm</Text>
                </View>
                <View style={styles.alternatives}>
                  {detection.alternatives.map((product) => (
                    <Pressable
                      key={product.id}
                      accessibilityRole="button"
                      accessibilityLabel={`Thêm ${product.name}, ${formatVnd(product.price)}`}
                      style={styles.chip}
                      onPress={() => onConfirm?.(detection, product)}
                    >
                      <Text style={styles.chipLabel}>
                        {product.name} · {formatVnd(product.price)}
                      </Text>
                    </Pressable>
                  ))}
                </View>
              </View>
            ))}
          </>
        ) : undefined
      }
      ListEmptyComponent={
        <Text style={styles.empty}>
          {listening ? 'Đang chờ sản phẩm…' : 'Giỏ hàng trống'}
        </Text>
      }
      renderItem={({ item }) => {
        const key = cartLineKey(item);
        const uri = item.cropUri ?? item.imageUrl;
        const alternatives =
          item.alternatives?.filter(
            (product) => product.id !== item.productId,
          ) ?? [];
        const emit = (
          event: Pick<
            ClientFeedbackEvent,
            'type' | 'quantity' | 'selectedProductId'
          >,
        ) =>
          onFeedbackEdit?.({
            ...event,
            source: 'ui_list',
            originalProductId: item.productId,
            ...(item.scanId && { scanId: item.scanId }),
            ...(item.detectionId && { detectionId: item.detectionId }),
          });
        const changeQuantity = (quantity: number) => {
          if (quantity < 1) return;
          onSetQty(item, quantity);
          emit({ type: 'qty_change', quantity });
        };

        return (
          <View style={styles.item}>
            <View style={styles.row}>
              <Pressable
                accessibilityRole="button"
                accessibilityLabel={`Đổi ${item.name}`}
                accessibilityState={{ expanded: openKey === key }}
                disabled={!alternatives.length && !onRequestSwap}
                onPress={() => {
                  if (alternatives.length)
                    setOpenKey(openKey === key ? undefined : key);
                  else onRequestSwap?.(item);
                }}
                style={styles.info}
              >
                <LineThumb key={uri} uri={uri} dimension={40} />
                <View style={styles.details}>
                  <Text numberOfLines={1} style={styles.name}>
                    {item.name}
                  </Text>
                  <Text numberOfLines={1} style={styles.price}>
                    {formatVnd(item.price * item.qty)}
                  </Text>
                </View>
                <Icon icon={RefreshCw} size={15} color={colors.inkMuted} />
              </Pressable>
              <View style={styles.quantity}>
                <Pressable
                  accessibilityRole="button"
                  accessibilityLabel={`Giảm ${item.name}`}
                  accessibilityState={{ disabled: item.qty <= 1 }}
                  disabled={item.qty <= 1}
                  style={styles.action}
                  onPress={() => changeQuantity(item.qty - 1)}
                >
                  <Icon
                    icon={Minus}
                    size={17}
                    color={item.qty <= 1 ? colors.lineStrong : colors.ink}
                  />
                </Pressable>
                <Text style={styles.name}>{item.qty}</Text>
                <Pressable
                  accessibilityRole="button"
                  accessibilityLabel={`Tăng ${item.name}`}
                  style={styles.action}
                  onPress={() => changeQuantity(item.qty + 1)}
                >
                  <Icon icon={Plus} size={17} color={colors.ink} />
                </Pressable>
              </View>
              <Pressable
                accessibilityRole="button"
                accessibilityLabel={`Xóa ${item.name}`}
                style={styles.action}
                onPress={() => {
                  if (openKey === key) setOpenKey(undefined);
                  onRemove(item);
                  if (item.scanId && item.detectionId)
                    emit({ type: 'remove_fp' });
                }}
              >
                <Icon icon={Trash2} size={17} color={colors.danger} />
              </Pressable>
            </View>
            {openKey === key && alternatives.length ? (
              <View style={styles.alternatives}>
                {alternatives.map((product) => (
                  <Pressable
                    key={product.id}
                    accessibilityRole="button"
                    accessibilityLabel={product.name}
                    style={styles.chip}
                    onPress={() => {
                      setOpenKey(undefined);
                      onSwap(item, product);
                      emit({ type: 'swap', selectedProductId: product.id });
                    }}
                  >
                    <Text style={styles.chipLabel}>{product.name}</Text>
                  </Pressable>
                ))}
              </View>
            ) : null}
          </View>
        );
      }}
    />
  );
});

const styles = StyleSheet.create({
  item: {
    borderBottomWidth: StyleSheet.hairlineWidth,
    borderBottomColor: colors.surfacePressed,
  },
  row: { minHeight: 52, flexDirection: 'row', alignItems: 'center' },
  info: {
    minHeight: 48,
    flex: 1,
    flexDirection: 'row',
    alignItems: 'center',
    gap: space[2],
  },
  details: { flex: 1 },
  name: { ...typography.label, color: colors.ink },
  price: { ...typography.caption, color: colors.inkMuted },
  quantity: { flexDirection: 'row', alignItems: 'center' },
  action: {
    minWidth: 44,
    minHeight: 48,
    justifyContent: 'center',
    alignItems: 'center',
  },
  alternatives: {
    flexDirection: 'row',
    flexWrap: 'wrap',
    gap: space[2],
    paddingVertical: space[2],
  },
  chip: {
    minHeight: 44,
    paddingHorizontal: space[3],
    justifyContent: 'center',
    borderRadius: radius.full,
    backgroundColor: colors.accentSoft,
  },
  chipLabel: { ...typography.caption, color: colors.accent },
  empty: {
    ...typography.body,
    color: colors.inkMuted,
    paddingVertical: space[3],
  },
});
