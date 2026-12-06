import { type ComponentRef, useCallback, useEffect, useRef } from 'react';
import { Platform, Pressable, StyleSheet, Text, View } from 'react-native';
import {
  GestureDetector,
  type NativeGesture,
  usePanGesture,
} from 'react-native-gesture-handler';

import { Minus, Plus } from '@/components/icons';
import { Icon } from '@/components/ui/Icon';
import { colors, radius, space, typography } from '@/theme';

const STEP_DISTANCE = 20;

type Props = {
  name: string;
  quantity: number;
  onChange: (quantity: number) => void;
  scrollGesture?: NativeGesture;
  testID?: string;
};

export function QuantityWheel({
  name,
  quantity,
  onChange,
  scrollGesture,
  testID,
}: Props) {
  const wheelRef = useRef<ComponentRef<typeof View>>(null);
  const canDecrease = quantity > 1;
  const adjust = useCallback(
    (delta: number) => {
      const next = Math.max(1, quantity + delta);
      if (next !== quantity) onChange(next);
    },
    [quantity, onChange],
  );

  const pan = usePanGesture({
    testID,
    block: scrollGesture,
    runOnJS: true,
    activeOffsetY: [-8, 8],
    failOffsetX: [-16, 16],
    onDeactivate: ({ canceled, translationY }) => {
      if (!canceled) adjust(Math.trunc(-translationY / STEP_DISTANCE));
    },
  });

  useEffect(() => {
    if (Platform.OS !== 'web') return;
    const wheel = wheelRef.current as unknown as HTMLElement | null;
    const handleWheel = (event: WheelEvent) => {
      if (event.ctrlKey || Math.abs(event.deltaY) <= Math.abs(event.deltaX))
        return;
      event.preventDefault();
      adjust(-Math.sign(event.deltaY));
    };
    wheel?.addEventListener('wheel', handleWheel, { passive: false });
    return () => wheel?.removeEventListener('wheel', handleWheel);
  }, [adjust]);

  return (
    <View style={styles.wheel}>
      <Pressable
        accessibilityRole="button"
        accessibilityLabel={`Giảm ${name}`}
        accessibilityState={{ disabled: !canDecrease }}
        disabled={!canDecrease}
        style={styles.action}
        onPress={() => adjust(-1)}
      >
        <Icon
          icon={Minus}
          size={17}
          color={canDecrease ? colors.ink : colors.lineStrong}
        />
      </Pressable>
      <GestureDetector gesture={pan} touchAction="none">
        <View
          ref={wheelRef}
          accessible
          accessibilityRole="adjustable"
          accessibilityLabel={`Số lượng ${name}`}
          accessibilityValue={{ min: 1, now: quantity, text: String(quantity) }}
          accessibilityActions={[
            { name: 'increment' },
            ...(canDecrease ? [{ name: 'decrement' }] : []),
          ]}
          onAccessibilityAction={({ nativeEvent: { actionName } }) => {
            if (actionName === 'increment') adjust(1);
            if (actionName === 'decrement') adjust(-1);
          }}
          style={styles.value}
        >
          <Text style={styles.text}>{quantity}</Text>
        </View>
      </GestureDetector>
      <Pressable
        accessibilityRole="button"
        accessibilityLabel={`Tăng ${name}`}
        style={styles.action}
        onPress={() => adjust(1)}
      >
        <Icon icon={Plus} size={17} color={colors.ink} />
      </Pressable>
    </View>
  );
}

const styles = StyleSheet.create({
  wheel: { flexDirection: 'row', alignItems: 'center' },
  action: {
    minWidth: 44,
    minHeight: 44,
    justifyContent: 'center',
    alignItems: 'center',
  },
  value: {
    minWidth: 44,
    minHeight: 44,
    paddingHorizontal: space[1],
    justifyContent: 'center',
    alignItems: 'center',
    borderRadius: radius.sm,
    backgroundColor: colors.surfaceSoft,
  },
  text: { ...typography.label, color: colors.ink },
});
