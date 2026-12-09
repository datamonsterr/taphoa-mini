import type { ComponentProps } from 'react';
import { Pressable, Text, View } from 'react-native';

import { SheetDismissHandle } from '@/components/ui/Sheet';
import { fill, useT } from '@/lib/i18n';
import type { CartLine } from '@/stores/cart';

import { CatalogSearch } from '../voice/CatalogSearch';
import type { DraftProduct } from '../voice/draft';
import { styles } from './cameraStyles';
import {
  SegmentedCartList,
  type PendingCartDetection,
} from './SegmentedCartList';
import { strings } from './strings';

export type Search = {
  query: string;
  item?: CartLine;
  detection?: PendingCartDetection;
};

export function LiveCameraCart({
  search,
  closeSearch,
  pick,
  barcodeSwap,
  toggleBarcodeSwap,
  voiceAvailable,
  speakSwapQuery,
  listening,
  collapseCart,
  list,
  count,
  total,
  pay,
}: {
  search?: Search;
  closeSearch: () => void;
  pick: (product: DraftProduct) => void;
  barcodeSwap: boolean;
  toggleBarcodeSwap: () => void;
  voiceAvailable: boolean;
  speakSwapQuery: () => void;
  listening: boolean;
  collapseCart: () => void;
  list: ComponentProps<typeof SegmentedCartList>;
  count: number;
  total: string;
  pay: () => void;
}) {
  const t = useT(strings);
  return (
    <View
      testID={search ? undefined : 'live-camera-cart'}
      style={[styles.liveDock, search && styles.liveSearchDock]}
    >
      {search ? (
        <>
          <View style={styles.liveSearchHeader}>
            <Text numberOfLines={1} style={styles.liveSearchTitle}>
              {search.item ? `Đổi ${search.item.name}` : 'Thêm vào giỏ'}
            </Text>
            <Pressable
              accessibilityRole="button"
              style={styles.liveCancel}
              onPress={closeSearch}
            >
              <Text style={styles.liveCancelText}>Hủy</Text>
            </Pressable>
          </View>
          {search.item || search.detection ? (
            <View style={styles.liveSearchHeader}>
              <Pressable
                testID="swap-barcode"
                accessibilityRole="button"
                accessibilityLabel="Quét mã vạch"
                accessibilityState={{ selected: barcodeSwap }}
                style={styles.liveCancel}
                onPress={toggleBarcodeSwap}
              >
                <Text style={styles.liveCancelText}>
                  {barcodeSwap ? 'Đang quét mã…' : 'Quét mã vạch'}
                </Text>
              </Pressable>
              {voiceAvailable ? (
                <Pressable
                  testID="swap-voice"
                  accessibilityRole="button"
                  accessibilityLabel="Nói tên sản phẩm"
                  style={styles.liveCancel}
                  onPress={speakSwapQuery}
                >
                  <Text style={styles.liveCancelText}>
                    {listening ? 'Đang nghe…' : 'Nói tên'}
                  </Text>
                </Pressable>
              ) : null}
            </View>
          ) : null}
          <CatalogSearch
            key={search.query}
            initialQuery={search.query}
            onPick={pick}
          />
        </>
      ) : (
        <>
          <SheetDismissHandle onClose={collapseCart} />
          <SegmentedCartList {...list} />
          {count > 0 ? (
            <Pressable
              accessibilityRole="button"
              accessibilityLabel={fill(t('livePayAccessibility'), {
                count,
                total,
              })}
              onPress={pay}
              style={styles.livePay}
            >
              <Text style={styles.livePayTitle}>
                {fill(t('livePay'), { total })}
              </Text>
            </Pressable>
          ) : null}
        </>
      )}
    </View>
  );
}
