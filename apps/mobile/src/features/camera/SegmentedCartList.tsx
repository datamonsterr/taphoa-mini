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

import { RefreshCw, Trash2, X } from '@/components/icons';
import { Icon } from '@/components/ui/Icon';
import { formatVnd } from '@/lib/format';
import { fill, useT } from '@/lib/i18n';
import { cartLineKey, type CartLine } from '@/stores/cart';
import { colors, radius, space, typography } from '@/theme';

import { LineThumb } from '../checkout/LineThumb';
import type { DraftProduct } from '../voice/draft';
import {
  cameraSegmentPresentation,
  type CameraSegmentPresentation,
} from './cameraSegmentation';
import type { ClientFeedbackEvent } from './liveMode';
import { QuantityWheel } from './QuantityWheel';
import { strings } from './strings';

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
  presentation?: ReadonlyMap<string, CameraSegmentPresentation>;
  detectionIdsByRow?: ReadonlyMap<string, string[]>;
  reviewRanks?: ReadonlyMap<string, number>;
  swapRequest?: { id: string };
  /** Cart rows use item.key or cartLineKey(item). Pending rows use detection.id. */
  highlightedId?: string | null;
  onHighlight?: (id: string) => void;
  onConfirm?: (detection: PendingCartDetection, product: DraftProduct) => void;
  onRequestProduct?: (detection: PendingCartDetection) => void;
  listening?: boolean;
  /** One-tap dismiss of a pending detection (false positive). */
  onDismiss?: (detection: PendingCartDetection) => void;
  onSwap: (
    item: SegmentedCartItem,
    product: DraftProduct,
    swapped?: Promise<string | undefined>,
  ) => void;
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

type CartRow =
  | { id: string; detection: PendingCartDetection }
  | { id: string; item: SegmentedCartItem };
type Row = CartRow & {
  segments: CameraSegmentPresentation[];
  uncertain: boolean;
  reviewRank: number;
};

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
  presentation,
  detectionIdsByRow,
  reviewRanks,
  swapRequest,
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
  const t = useT(strings);
  const [swapChoice, setSwapChoice] = useState<{
    request: Props['swapRequest'];
    openKey?: string;
  }>();
  const openKey =
    swapChoice?.request === swapRequest ? swapChoice?.openKey : swapRequest?.id;
  const setOpenKey = (openKey?: string) =>
    setSwapChoice({ request: swapRequest, openKey });
  const [closedUncertain, setClosedUncertain] = useState<
    ReadonlyMap<string, Props['swapRequest']>
  >(new Map());
  const list = useRef<FlatList<Row>>(null);
  const scrollGesture = useNativeGesture({});
  const scrollRetry = useRef<ReturnType<typeof setTimeout>>(undefined);
  const scrollAttempts = useRef(0);
  const rows = useMemo<Row[]>(() => {
    const byId =
      presentation ?? cameraSegmentPresentation(undefined, items, pending);
    const cartRows: CartRow[] = [
      ...(pending ?? []).map((detection) => ({ id: detection.id, detection })),
      ...items.map((item) => ({ id: item.key ?? cartLineKey(item), item })),
    ];
    return cartRows
      .map((row) => {
        const ids =
          'detection' in row
            ? [row.detection.id]
            : (detectionIdsByRow?.get(row.id) ?? [row.item.detectionId]);
        const segments = ids.flatMap((id) => {
          const segment = id && byId.get(id);
          return segment ? [segment] : [];
        });
        return {
          ...row,
          segments,
          reviewRank: Math.min(
            ...ids.map(
              (id) =>
                (id === undefined ? undefined : reviewRanks?.get(id)) ??
                Number.MAX_SAFE_INTEGER,
            ),
          ),
          uncertain:
            'detection' in row || segments.some((segment) => segment.uncertain),
        };
      })
      .sort(
        (first, second) =>
          first.reviewRank - second.reviewRank ||
          Number(second.uncertain) - Number(first.uncertain),
      );
  }, [detectionIdsByRow, items, pending, presentation, reviewRanks]);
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
          {t(listening ? 'waitingForProduct' : 'emptyCart')}
        </Text>
      }
      renderItem={({ item: row }) => {
        const { id, segments, uncertain } = row;
        const selected = id === highlightedId;
        const highlight = onHighlight ? () => onHighlight(id) : undefined;
        const reviewLabel = uncertain ? `, ${t('segmentNeedsCheck')}` : '';
        const mainSegment = segments[0];
        const accessibilityHint =
          mainSegment &&
          fill(t('segmentRowHint'), {
            indices: segments.map(({ index }) => index).join(', '),
          });
        const stripe = mainSegment && (
          <View
            testID={`segment-stripe-${'detection' in row ? id : (row.item.detectionId ?? id)}`}
            pointerEvents="none"
            style={[
              styles.stripe,
              {
                borderColor: mainSegment.color,
                borderStyle: uncertain ? 'dashed' : 'solid',
                ...(!uncertain && { backgroundColor: mainSegment.color }),
              },
            ]}
          />
        );
        const badges = (segments.length > 0 || uncertain) && (
          <View style={styles.badges}>
            {segments.map(({ color, index }) => (
              <Text
                key={index}
                style={[styles.indexBadge, { borderColor: color }]}
              >
                {index}
              </Text>
            ))}
            {uncertain && (
              <Text style={styles.reviewBadge}>{t('segmentCheck')}</Text>
            )}
          </View>
        );

        if ('detection' in row) {
          const { detection } = row;
          const [suggestion] = detection.alternatives;
          const name = suggestion?.name ?? t('unnamed');
          const add = (product: DraftProduct) =>
            onConfirm?.(detection, product);

          return (
            <View style={[styles.item, selected && styles.selected]}>
              {stripe}
              <View style={styles.row}>
                <Pressable
                  accessibilityRole={highlight ? 'button' : undefined}
                  accessibilityLabel={
                    highlight
                      ? fill(t('selectSegmentPhoto'), { name }) + reviewLabel
                      : t('chooseSegmentProductToAdd') + reviewLabel
                  }
                  accessibilityHint={accessibilityHint}
                  accessibilityState={{ selected }}
                  accessible
                  onPress={highlight}
                  style={styles.info}
                >
                  <LineThumb uri={detection.cropUri} dimension={40} />
                  <View style={styles.details}>
                    {badges}
                    <Text style={styles.name}>
                      {t('chooseSegmentProductToAdd')}
                    </Text>
                  </View>
                </Pressable>
                {!suggestion && (
                  <Pressable
                    accessibilityRole="button"
                    disabled={!onRequestProduct}
                    style={styles.chip}
                    onPress={() => onRequestProduct?.(detection)}
                  >
                    <Text style={styles.chipLabel}>
                      {t('chooseSegmentProduct')}
                    </Text>
                  </Pressable>
                )}
                {onDismiss && (
                  <Pressable
                    testID={`pending-dismiss:${id}`}
                    accessibilityRole="button"
                    accessibilityLabel={fill(t('dismissPendingProduct'), {
                      name,
                    })}
                    style={styles.action}
                    onPress={() => onDismiss(detection)}
                  >
                    <Icon icon={X} size={17} color={colors.inkMuted} />
                  </Pressable>
                )}
              </View>
              {suggestion && (
                <View style={styles.alternatives}>
                  {detection.alternatives.slice(0, MAX_CHIPS).map((product) => (
                    <ProductChip
                      key={product.id}
                      testID={`pending-chip:${id}:${product.id}`}
                      label={fill(t('addSegmentProduct'), {
                        name: product.name,
                        price: formatVnd(product.price),
                      })}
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
        const lastClose = closedUncertain.get(id);
        const closed =
          closedUncertain.has(id) &&
          !(swapRequest?.id === id && lastClose !== swapRequest);
        const isSwapOpen =
          alternatives.length > 0 && (uncertain ? !closed : openKey === id);
        const canSwap = alternatives.length > 0 || !!onRequestSwap;
        const swap = () => {
          if (!alternatives.length) onRequestSwap?.(item);
          else if (uncertain) {
            setClosedUncertain((current) => {
              const next = new Map(current);
              if (isSwapOpen) next.set(id, swapRequest);
              else next.delete(id);
              return next;
            });
          } else setOpenKey(isSwapOpen ? undefined : id);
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
            {stripe}
            <View style={styles.row}>
              <Pressable
                accessibilityRole="button"
                accessibilityLabel={
                  fill(
                    t(
                      highlight ? 'selectSegmentProduct' : 'swapSegmentProduct',
                    ),
                    {
                      name: item.name,
                    },
                  ) + reviewLabel
                }
                accessibilityHint={accessibilityHint}
                accessibilityState={
                  highlight ? { selected } : { selected, expanded: isSwapOpen }
                }
                disabled={!highlight && !canSwap}
                onPress={highlight ?? swap}
                style={styles.info}
              >
                <LineThumb key={uri} uri={uri} dimension={40} />
                <View style={styles.details}>
                  {badges}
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
                    accessibilityLabel={fill(t('swapSegmentProduct'), {
                      name: item.name,
                    })}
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
                  accessibilityLabel={fill(t('removeSegmentProduct'), {
                    name: item.name,
                  })}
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
                    label={fill(t('swapSegmentTo'), {
                      name: product.name,
                      price: formatVnd(product.price),
                    })}
                    product={product}
                    onPress={() => {
                      setOpenKey(undefined);
                      const swapped = emit({
                        type: 'swap',
                        selectedProductId: product.id,
                      });
                      if (swapped) onSwap(item, product, swapped);
                      else onSwap(item, product);
                    }}
                  />
                ))}
                {onRequestSwap ? (
                  <Pressable
                    accessibilityRole="button"
                    accessibilityLabel={t('findOtherProduct')}
                    style={styles.chip}
                    onPress={() => {
                      setOpenKey(undefined);
                      onRequestSwap(item);
                    }}
                  >
                    <Text style={styles.chipLabel}>{t('findOther')}</Text>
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
    paddingLeft: space[2],
  },
  stripe: {
    position: 'absolute',
    left: 0,
    top: space[1],
    bottom: space[1],
    width: space[1],
    borderWidth: 1,
    borderRadius: radius.sm,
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
  badges: { flexDirection: 'row', flexWrap: 'wrap', gap: space[1] },
  indexBadge: {
    ...typography.caption,
    color: colors.ink,
    borderWidth: 1,
    borderRadius: radius.sm,
    paddingHorizontal: space[1],
  },
  reviewBadge: {
    ...typography.caption,
    color: colors.warning,
    backgroundColor: colors.warningSoft,
    borderRadius: radius.sm,
    paddingHorizontal: space[1],
  },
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
  empty: {
    ...typography.body,
    color: colors.inkMuted,
    paddingVertical: space[3],
  },
});
