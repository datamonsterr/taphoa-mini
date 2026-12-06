import type { ReactNode } from 'react';
import { memo, useEffect, useMemo } from 'react';
import {
  Platform,
  Pressable,
  ScrollView,
  StyleSheet,
  View,
  useWindowDimensions,
} from 'react-native';
import { Gesture, GestureDetector } from 'react-native-gesture-handler';
import Animated, {
  useAnimatedStyle,
  useSharedValue,
  withSpring,
  withTiming,
} from 'react-native-reanimated';

import { useSafeAreaInsets } from 'react-native-safe-area-context';

import { ChevronDown } from '@/components/icons';
import { colors, radius, shadows, size, space } from '@/theme';

import { Icon } from './Icon';

export const SHEET_PAN_TEST_ID = 'sheet-pan';
const DISMISS_DISTANCE = 120;
const DISMISS_VELOCITY = 800;
const TOP_GAP = 8;

/** A downward drag closes the sheet when far or fast enough. */
export function shouldDismiss(
  translationY: number,
  velocityY: number,
): boolean {
  return translationY > DISMISS_DISTANCE || velocityY > DISMISS_VELOCITY;
}

export type SheetDismissHandleProps = {
  onClose: () => void;
  onDrag?: (translationY: number) => void;
  onDragReset?: () => void;
};

export function SheetDismissHandle({
  onClose,
  onDrag,
  onDragReset,
}: SheetDismissHandleProps) {
  const gesture = useMemo(() => {
    const pan = Gesture.Pan()
      .withTestId(SHEET_PAN_TEST_ID)
      .runOnJS(true)
      .activeOffsetY(8)
      .onUpdate((event) => {
        onDrag?.(Math.max(0, event.translationY));
      })
      .onEnd((event, success) => {
        if (success && shouldDismiss(event.translationY, event.velocityY)) {
          onClose();
        } else {
          onDragReset?.();
        }
      });
    const tap = Gesture.Tap()
      .withTestId('sheet-tap')
      .runOnJS(true)
      .onEnd((_event, success) => {
        if (success) onClose();
      });
    return Gesture.Race(pan, tap);
  }, [onClose, onDrag, onDragReset]);

  return (
    <GestureDetector gesture={gesture}>
      <View
        accessible
        accessibilityRole="button"
        accessibilityLabel="Đóng"
        accessibilityHint="Chạm hoặc vuốt xuống để đóng"
        onAccessibilityTap={onClose}
        accessibilityActions={[{ name: 'activate' }]}
        onAccessibilityAction={onClose}
        onClick={
          Platform.OS === 'web'
            ? ({ nativeEvent }) => {
                // Keyboard and assistive clicks have no pointer click count.
                if ('detail' in nativeEvent && nativeEvent.detail === 0) {
                  onClose();
                }
              }
            : undefined
        }
        style={styles.handleRow}
      >
        <View style={styles.handle} />
        <Icon icon={ChevronDown} size={16} color={colors.inkMuted} />
      </View>
    </GestureDetector>
  );
}

export type SheetProps = {
  children: ReactNode;
  onClose: () => void;
  /** Preferred sheet height, clamped to the window below the top inset; defaults to content height. */
  height?: number;
  /** Wrap content in a ScrollView (default). Pass false when the content scrolls itself. */
  scrollable?: boolean;
  /** Pinned under the scrolling content: stays inside the window whatever the content height. */
  footer?: ReactNode;
  testID?: string;
};

export const Sheet = memo(function Sheet({
  children,
  onClose,
  height,
  scrollable = true,
  footer,
  testID,
}: SheetProps) {
  const { height: screenHeight } = useWindowDimensions();
  const insets = useSafeAreaInsets();
  const maxHeight = Math.max(0, screenHeight - insets.top - TOP_GAP);
  const fixedHeight =
    height === undefined ? undefined : Math.min(height, maxHeight);
  const translateY = useSharedValue(screenHeight);

  const closeFromHandle = () => {
    translateY.value = withTiming(screenHeight, { duration: 200 });
    onClose();
  };
  const trackDrag = (translationY: number) => {
    translateY.value = translationY;
  };
  const resetDrag = () => {
    translateY.value = withSpring(0);
  };

  useEffect(() => {
    translateY.value = withTiming(0, { duration: 280 });
  }, [translateY]);

  const animated = useAnimatedStyle(() => ({
    transform: [{ translateY: translateY.value }],
  }));

  return (
    <View style={styles.root} testID={testID} pointerEvents="box-none">
      <Pressable
        accessible={false}
        importantForAccessibility="no"
        onPress={onClose}
        style={styles.scrim}
        testID="sheet-scrim"
      />
      <Animated.View
        testID="sheet-panel"
        style={[
          styles.sheet,
          { paddingBottom: space[6] + insets.bottom, maxHeight },
          fixedHeight === undefined ? null : { height: fixedHeight },
          animated,
        ]}
      >
        <SheetDismissHandle
          onClose={closeFromHandle}
          onDrag={trackDrag}
          onDragReset={resetDrag}
        />
        {scrollable ? (
          <ScrollView
            testID="sheet-scroll"
            style={styles.scroll}
            contentContainerStyle={styles.scrollContent}
            keyboardShouldPersistTaps="handled"
            showsVerticalScrollIndicator={false}
          >
            {children}
          </ScrollView>
        ) : (
          children
        )}
        {footer === undefined ? null : (
          <View testID="sheet-footer">{footer}</View>
        )}
      </Animated.View>
    </View>
  );
});

const styles = StyleSheet.create({
  root: { ...StyleSheet.absoluteFill, justifyContent: 'flex-end' },
  scrim: { ...StyleSheet.absoluteFill, backgroundColor: colors.scrim },
  sheet: {
    paddingHorizontal: space[4],
    paddingTop: space[4],
    gap: space[3],
    borderTopLeftRadius: radius.xl,
    borderTopRightRadius: radius.xl,
    backgroundColor: colors.surface,
    ...shadows.sheet,
  },
  handleRow: {
    minHeight: size.tapMin,
    alignItems: 'center',
    justifyContent: 'center',
    gap: space[1],
  },
  scroll: { flexShrink: 1 },
  scrollContent: { flexGrow: 1, gap: space[3] },
  handle: {
    width: 40,
    height: 5,
    borderRadius: radius.full,
    backgroundColor: colors.lineStrong,
  },
});
