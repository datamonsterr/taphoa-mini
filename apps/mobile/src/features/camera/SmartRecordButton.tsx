import * as Haptics from 'expo-haptics';
import { memo, useEffect, useRef, useState } from 'react';
import { Pressable, StyleSheet, View } from 'react-native';
import Animated, {
  cancelAnimation,
  useAnimatedStyle,
  useSharedValue,
  withRepeat,
  withTiming,
} from 'react-native-reanimated';

import { Camera, Mic } from '@/components/icons';
import { Icon } from '@/components/ui/Icon';
import { camera, colors, radius, size } from '@/theme';

type Props = {
  liveActive: boolean;
  onToggleLive: () => void;
  onHoldStart: () => void;
  onHoldEnd: () => void;
  stillOnly?: boolean;
  disabled?: boolean;
  busy?: boolean;
};

export const SmartRecordButton = memo(function SmartRecordButton({
  liveActive,
  onToggleLive,
  onHoldStart,
  onHoldEnd,
  stillOnly = false,
  disabled = false,
  busy = false,
}: Props) {
  const [holding, setHolding] = useState(false);
  const holdActive = useRef(false);
  const didHold = useRef(false);
  const phase = useSharedValue(0);
  const inactive = disabled || busy;
  const pulse = liveActive && !holding && !inactive;

  useEffect(() => {
    phase.value = 0;
    if (pulse)
      phase.value = withRepeat(withTiming(1, { duration: 1100 }), -1, true);
    return () => cancelAnimation(phase);
  }, [phase, pulse]);

  const ring = useAnimatedStyle(() => ({
    opacity: 0.8 - phase.value * 0.6,
    transform: [{ scale: 1 + phase.value * 0.17 }],
  }));

  const release = () => {
    if (!holdActive.current) return;
    holdActive.current = false;
    setHolding(false);
    onHoldEnd();
  };

  return (
    <View style={styles.wrap}>
      {pulse ? (
        <Animated.View pointerEvents="none" style={[styles.ring, ring]} />
      ) : null}
      <Pressable
        accessibilityRole="button"
        accessibilityLabel={
          stillOnly
            ? 'Chụp để quét'
            : liveActive
              ? 'Dừng quét trực tiếp'
              : 'Bắt đầu quét trực tiếp'
        }
        accessibilityHint="Giữ để nói tên sản phẩm hoặc ghi hình thêm hàng."
        accessibilityState={{ busy, disabled: inactive, selected: liveActive }}
        disabled={inactive}
        delayLongPress={350}
        onPressIn={() => {
          didHold.current = false;
        }}
        onLongPress={() => {
          if (inactive || didHold.current) return;
          didHold.current = true;
          holdActive.current = true;
          setHolding(true);
          void Haptics.impactAsync(Haptics.ImpactFeedbackStyle.Medium).catch(
            () => {},
          );
          onHoldStart();
        }}
        onPressOut={release}
        onPress={() => {
          if (inactive || didHold.current) return;
          void Haptics.impactAsync(Haptics.ImpactFeedbackStyle.Light).catch(
            () => {},
          );
          onToggleLive();
        }}
        style={[
          styles.button,
          liveActive && styles.live,
          holding && styles.holding,
          inactive && styles.inactive,
        ]}
      >
        {holding ? (
          <View testID="smart-record-holding">
            <Icon icon={Mic} color={colors.onAccent} />
          </View>
        ) : liveActive ? (
          <View style={styles.stop} />
        ) : (
          <Icon icon={Camera} color={camera.white} />
        )}
      </Pressable>
    </View>
  );
});

const styles = StyleSheet.create({
  wrap: {
    width: size.tapLg,
    height: size.tapLg,
  },
  ring: {
    ...StyleSheet.absoluteFill,
    borderWidth: 2,
    borderColor: colors.danger,
    borderRadius: radius.full,
  },
  button: {
    flex: 1,
    alignItems: 'center',
    justifyContent: 'center',
    borderRadius: radius.full,
    backgroundColor: camera.chipDark,
  },
  live: { backgroundColor: colors.danger },
  holding: { backgroundColor: colors.accent },
  inactive: { opacity: 0.45 },
  stop: {
    width: 20,
    height: 20,
    borderRadius: 4,
    backgroundColor: camera.white,
  },
});
