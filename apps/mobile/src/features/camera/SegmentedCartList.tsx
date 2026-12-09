import {
  type ComponentRef,
  memo,
  type Ref,
  useEffect,
  useMemo,
  useRef,
  useState,
} from 'react';
import {
  FlatList,
  Pressable,
  ScrollView,
  type ScrollViewProps,
  StyleSheet,
  Text,
  View,
} from 'react-native';
import {
  GestureDetector,
  type NativeGesture,
  useNativeGesture,
} from 'react-native-gesture-handler';

import { Plus, RefreshCw, Trash2, X } from '@/components/icons';
import { Icon } from '@/components/ui/Icon';
import { formatVnd } from '@/lib/format';
import { cartLineKey, type CartLine } from '@/stores/cart';
import { colors, radius, space, typography } from '@/theme';

import { LineThumb } from '../checkout/LineThumb';
import type { DraftProduct } from '../voice/draft';
import type { ClientFeedbackEvent } from './liveMode';
import { QuantityWheel } from './QuantityWheel';

const MIN_ROW_HEIGHT = 52;
/** Top-5 shortlist: the server's top_k. */
const MAX_CHIPS = 5;

function ProductChip({
  product,
  label,
  testID,
  disabled,
  onPress,
}: {
  product: DraftProduct;
  label: string;
  testID: string;
  disabled?: boolean;
  onPress: () => void;
}) {
  return (
    <Pressable
      testID={testID}
      accessibilityRole="button"
      accessibilityLabel={label}
      disabled={disabled}
      style={[styles.chip, styles.productChip]}
      onPress={onPress}
    >
      <LineThumb uri={product.imageUrl} dimension={28} />
      <View>
        <Text numberOfLines={1} style={styles.chipLabel}>
          {product.name}
        </Text>
        <Text style={styles.chipPrice}>{formatVnd(product.price)}</Text>
      </View>
    </Pressable>
  );
}

export type SegmentedCartItem = CartLine & { key?: string };
export type PendingCartDetection = {
  id: string;
  scanId: string;
  cropUri?: string;
  alternatives: DraftProduct[];
};

type Props = {
  items: SegmentedCartItem[];
  pending?: PendingCartDetection[];
  /** Cart rows use item.key or cartLineKey(item). Pending rows use detection.id. */
  highlightedId?: string | null;
  onHighlight?: (id: string) => void;
  onConfirm?: (detection: PendingCartDetection, product: DraftProduct) => void;
  onRequestProduct?: (detection: PendingCartDetection) => void;
  listening?: boolean;
  /** One-tap dismiss of a pending detection (false positive). */
  onDismiss?: (detection: PendingCartDetection) => void;
  onSwap: (item: SegmentedCartItem, product: DraftProduct) => void;
  onRequestSwap?: (item: SegmentedCartItem) => void;
  onSetQty: (item: SegmentedCartItem, quantity: number) => void;
  /** `removed` resolves the server event id of the `remove_fp` sent for this removal. */
  onRemove: (
    item: SegmentedCartItem,
    removed?: Promise<string | undefined>,
  ) => void;
  onFeedbackEdit?: (
    event: ClientFeedbackEvent,
  ) => Promise<string | undefined> | void;
};

type Row =
  | { id: string; detection: PendingCartDetection }
  | { id: string; item: SegmentedCartItem };

function CartScrollView({
  gesture,
  ref,
  ...props
}: ScrollViewProps & {
  gesture: NativeGesture;
  ref?: Ref<ComponentRef<typeof ScrollView>>;
}) {
  return (
    <GestureDetector gesture={gesture} touchAction="pan-y">
      <ScrollView {...props} ref={ref} />
    </GestureDetector>
  );
}

export const SegmentedCartList = memo(function SegmentedCartList({
  items,
  pending,
  highlightedId,
  onHighlight,
  onConfirm,
  onRequestProduct,
  listening,
  onDismiss,
  onSwap,
  onRequestSwap,
  onSetQty,
  onRemove,
  onFeedbackEdit,
}: Props) {
  const [openKey, setOpenKey] = useState<string>();
  const list = useRef<FlatList<Row>>(null);
  const scrollGesture = useNativeGesture({});
  const scrollRetry = useRef<ReturnType<typeof setTimeout>>(undefined);
  const scrollAttempts = useRef(0);
  const rows = useMemo<Row[]>(
    () => [
      ...(pending ?? []).map((detection) => ({ id: detection.id, detection })),
      ...items.map((item) => ({ id: item.key ?? cartLineKey(item), item })),
    ],
    [items, pending],
  );
  const highlightedIndex = rows.findIndex(({ id }) => id === highlightedId);

  useEffect(() => {
    if (highlightedIndex < 0) return;
    scrollAttempts.current = 0;
    list.current?.scrollToIndex({
      index: highlightedIndex,
      viewPosition: 0.5,
      animated: true,
    });
    return () => clearTimeout(scrollRetry.current);
  }, [highlightedId, highlightedIndex]);

  return (
    <FlatList
      ref={list}
      testID="segmented-cart-list"
      style={styles.list}
      contentContainerStyle={styles.content}
      data={rows}
      keyExtractor={(row) =>
        `${'detection' in row ? 'pending' : 'cart'}:${row.id}`
      }
      keyboardShouldPersistTaps="handled"
      renderScrollComponent={(props) => (
        <CartScrollView {...props} gesture={scrollGesture} />
      )}
      onScrollToIndexFailed={({ index, averageItemLength }) => {
        if (index !== highlightedIndex || scrollAttempts.current >= 2) return;
        scrollAttempts.current += 1;
        list.current?.scrollToOffset({
          offset: index * (averageItemLength || MIN_ROW_HEIGHT),
          animated: false,
        });
        scrollRetry.current = setTimeout(() => {
          list.current?.scrollToIndex({
            index,
            viewPosition: 0.5,
            animated: true,
          });
        }, 100);
      }}
      ListEmptyComponent={
        <Text style={styles.empty}>
          {listening ? 'Đang chờ sản phẩm…' : 'Giỏ hàng trống'}
        </Text>
      }
      renderItem={({ item: row }) => {
        const { id } = row;
        const selected = id === highlightedId;
        const highlight = onHighlight ? () => onHighlight(id) : undefined;

        if ('detection' in row) {
          const { detection } = row;
          const [suggestion, ...alternatives] = detection.alternatives;
          const add = (product: DraftProduct) =>
            onConfirm?.(detection, product);

          return (
            <View style={[styles.item, selected && styles.selected]}>
              <View style={styles.row}>
                <Pressable
                  accessibilityRole={highlight ? 'button' : undefined}
                  accessibilityLabel={
                    highlight
                      ? `Chọn ảnh ${suggestion?.name ?? 'sản phẩm'}`
                      : undefined
                  }
                  accessibilityState={{ selected }}
                  accessible={!!highlight}
                  onPress={highlight}
                  style={styles.info}
                >
                  <LineThumb uri={detection.cropUri} dimension={40} />
                  <View style={styles.details}>
                    <Text style={styles.name}>Chọn sản phẩm để thêm</Text>
                    {suggestion && (
                      <Text style={styles.price} numberOfLines={1}>
                        {suggestion.name} · {formatVnd(suggestion.price)}
                      </Text>
                    )}
                  </View>
                </Pressable>
                {suggestion ? (
                  <Pressable
                    accessibilityRole="button"
                    accessibilityLabel={`Thêm ${suggestion.name}, ${formatVnd(suggestion.price)}`}
                    disabled={!onConfirm}
                    style={[styles.chip, styles.add]}
                    onPress={() => add(suggestion)}
                  >
                    <Icon icon={Plus} size={16} color={colors.onAccent} />
                    <Text style={styles.addLabel}>Thêm</Text>
                  </Pressable>
                ) : (
                  <Pressable
                    accessibilityRole="button"
                    disabled={!onRequestProduct}
                    style={styles.chip}
                    onPress={() => onRequestProduct?.(detection)}
                  >
                    <Text style={styles.chipLabel}>Chọn sản phẩm</Text>
                  </Pressable>
                )}
                {onDismiss && (
                  <Pressable
                    testID={`pending-dismiss:${id}`}
                    accessibilityRole="button"
                    accessibilityLabel={`Bỏ qua ${suggestion?.name ?? 'sản phẩm'}`}
                    style={styles.action}
                    onPress={() => onDismiss(detection)}
                  >
                    <Icon icon={X} size={17} color={colors.inkMuted} />
                  </Pressable>
                )}
              </View>
              {alternatives.length > 0 && (
                <View style={styles.alternatives}>
                  {alternatives.slice(0, MAX_CHIPS - 1).map((product) => (
                    <ProductChip
                      key={product.id}
                      testID={`pending-chip:${id}:${product.id}`}
                      label={`Thêm ${product.name}, ${formatVnd(product.price)}`}
                      product={product}
                      disabled={!onConfirm}
                      onPress={() => add(product)}
                    />
                  ))}
                </View>
              )}
            </View>
          );
        }

        const { item } = row;
        const uri = item.cropUri ?? item.imageUrl;
        const alternatives =
          item.alternatives?.filter(
            (product) => product.id !== item.productId,
          ) ?? [];
        const isSwapOpen = openKey === id;
        const canSwap = alternatives.length > 0 || !!onRequestSwap;
        const swap = () => {
          if (alternatives.length) setOpenKey(isSwapOpen ? undefined : id);
          else onRequestSwap?.(item);
        };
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

        return (
          <View style={[styles.item, selected && styles.selected]}>
            <View style={styles.row}>
              <Pressable
                accessibilityRole="button"
                accessibilityLabel={
                  highlight ? `Chọn ${item.name}` : `Đổi ${item.name}`
                }
                accessibilityState={
                  highlight ? { selected } : { selected, expanded: isSwapOpen }
                }
                disabled={!highlight && !canSwap}
                onPress={highlight ?? swap}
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
                {!highlight && (
                  <Icon icon={RefreshCw} size={15} color={colors.inkMuted} />
                )}
              </Pressable>
              <View style={styles.controls}>
                {highlight && (
                  <Pressable
                    accessibilityRole="button"
                    accessibilityLabel={`Đổi ${item.name}`}
                    accessibilityState={{ expanded: isSwapOpen }}
                    disabled={!canSwap}
                    onPress={swap}
                    style={styles.action}
                  >
                    <Icon icon={RefreshCw} size={15} color={colors.inkMuted} />
                  </Pressable>
                )}
                <QuantityWheel
                  name={item.name}
                  quantity={item.qty}
                  onChange={(quantity) => {
                    onSetQty(item, quantity);
                    emit({ type: 'qty_change', quantity });
                  }}
                  scrollGesture={scrollGesture}
                  testID={`quantity-wheel:${id}`}
                />
                <Pressable
                  accessibilityRole="button"
                  accessibilityLabel={`Xóa ${item.name}`}
                  style={styles.action}
                  onPress={() => {
                    if (isSwapOpen) setOpenKey(undefined);
                    const removed =
                      item.scanId && item.detectionId
                        ? emit({ type: 'remove_fp' })
                        : undefined;
                    if (removed) onRemove(item, removed);
                    else onRemove(item);
                  }}
                >
                  <Icon icon={Trash2} size={17} color={colors.danger} />
                </Pressable>
              </View>
            </View>
            {isSwapOpen ? (
              <View style={styles.alternatives}>
                {alternatives.slice(0, MAX_CHIPS).map((product) => (
                  <ProductChip
                    key={product.id}
                    testID={`swap-chip:${id}:${product.id}`}
                    label={`Đổi sang ${product.name}, ${formatVnd(product.price)}`}
                    product={product}
                    onPress={() => {
                      setOpenKey(undefined);
                      onSwap(item, product);
                      emit({ type: 'swap', selectedProductId: product.id });
                    }}
                  />
                ))}
                {onRequestSwap ? (
                  <Pressable
                    accessibilityRole="button"
                    accessibilityLabel="Tìm sản phẩm khác"
                    style={styles.chip}
                    onPress={() => {
                      setOpenKey(undefined);
                      onRequestSwap(item);
                    }}
                  >
                    <Text style={styles.chipLabel}>Tìm khác</Text>
                  </Pressable>
                ) : null}
              </View>
            ) : null}
          </View>
        );
      }}
    />
  );
});

const styles = StyleSheet.create({
  list: {
    flexGrow: 0,
    flexShrink: 0,
    height: 220,
    backgroundColor: `${colors.surface}dc`,
    borderRadius: radius.md,
  },
  content: { padding: space[2] },
  item: {
    borderBottomWidth: StyleSheet.hairlineWidth,
    borderBottomColor: colors.surfacePressed,
    paddingHorizontal: space[1],
  },
  selected: {
    backgroundColor: colors.accentSoft,
    borderRadius: radius.sm,
  },
  row: {
    minHeight: MIN_ROW_HEIGHT,
    flexDirection: 'row',
    flexWrap: 'wrap',
    alignItems: 'center',
  },
  info: {
    minHeight: 48,
    minWidth: 120,
    flexGrow: 1,
    flexBasis: 120,
    flexDirection: 'row',
    alignItems: 'center',
    gap: space[2],
  },
  details: { flex: 1 },
  name: { ...typography.label, color: colors.ink },
  price: { ...typography.caption, color: colors.inkMuted },
  controls: { marginLeft: 'auto', flexDirection: 'row', alignItems: 'center' },
  action: {
    minWidth: 44,
    minHeight: 44,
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
  productChip: {
    flexDirection: 'row',
    alignItems: 'center',
    gap: space[2],
    paddingHorizontal: space[2],
    maxWidth: 200,
  },
  chipPrice: { ...typography.caption, color: colors.inkMuted },
  chipLabel: { ...typography.caption, color: colors.accent },
  add: {
    flexDirection: 'row',
    alignItems: 'center',
    gap: space[1],
    backgroundColor: colors.accent,
  },
  addLabel: { ...typography.caption, color: colors.onAccent },
  empty: {
    ...typography.body,
    color: colors.inkMuted,
    paddingVertical: space[3],
  },
});
