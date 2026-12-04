import { memo, type ComponentProps } from 'react';
import { Pressable, Text, View } from 'react-native';

import { formatVnd } from '@/lib/format';
import { selectCount, selectTotal, useCartStore } from '@/stores/cart';

import { styles } from './cameraStyles';
import { SmartRecordButton } from './SmartRecordButton';

export const LiveCameraControls = memo(function LiveCameraControls({
  onPay,
  ...record
}: ComponentProps<typeof SmartRecordButton> & { onPay: () => void }) {
  const count = useCartStore(selectCount);
  const total = formatVnd(useCartStore(selectTotal));
  return (
    <View style={styles.liveControls}>
      <SmartRecordButton {...record} />
      {count > 0 ? (
        <View pointerEvents="box-none" style={styles.livePaySlot}>
          <Pressable
            accessibilityRole="button"
            accessibilityLabel={`Thanh toán, ${count} món, ${total}`}
            onPress={onPay}
            style={styles.livePay}
          >
            <Text numberOfLines={1} style={styles.livePayTitle}>
              Thanh toán
            </Text>
            <Text numberOfLines={1} style={styles.livePayTotal}>
              {total}
            </Text>
          </Pressable>
        </View>
      ) : null}
    </View>
  );
});
