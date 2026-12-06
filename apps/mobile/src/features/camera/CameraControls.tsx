import { memo } from 'react';
import { Pressable, Text, View } from 'react-native';

import { Mic, RotateCcw, ShoppingCart } from '@/components/icons';
import { Icon } from '@/components/ui/Icon';
import { camera } from '@/theme';

import { styles } from './cameraStyles';
import { SmartRecordButton } from './SmartRecordButton';

type Props = {
  frozen: boolean;
  disabled: boolean;
  busy: boolean;
  onCapture: () => void;
  onRetake: () => void;
  onHoldStart: () => void;
  onHoldEnd: () => void;
  showMic: boolean;
  micOn: boolean;
  micDisabled: boolean;
  onMic: () => void;
  cartCount: number;
  showCart: boolean;
  onOpenCart: () => void;
};

export const LiveCameraControls = memo(function LiveCameraControls({
  frozen,
  disabled,
  busy,
  onCapture,
  onRetake,
  onHoldStart,
  onHoldEnd,
  showMic,
  micOn,
  micDisabled,
  onMic,
  cartCount,
  showCart,
  onOpenCart,
}: Props) {
  return (
    <View pointerEvents="box-none" style={styles.liveControls}>
      {frozen ? (
        <Pressable
          accessibilityRole="button"
          onPress={onRetake}
          style={styles.liveRetake}
        >
          <Icon icon={RotateCcw} size={20} color={camera.white} />
          <Text style={styles.liveRetakeText}>Chụp lại</Text>
        </Pressable>
      ) : (
        <SmartRecordButton
          stillOnly
          liveActive={false}
          disabled={disabled}
          busy={busy}
          onToggleLive={onCapture}
          onHoldStart={onHoldStart}
          onHoldEnd={onHoldEnd}
        />
      )}
      {showMic ? (
        <Pressable
          testID="live-camera-mic"
          accessibilityRole="button"
          accessibilityLabel={micOn ? 'Tắt mic' : 'Bật mic'}
          accessibilityState={{ selected: micOn, disabled: micDisabled }}
          disabled={micDisabled}
          onPress={onMic}
          style={[
            styles.liveSideButton,
            styles.liveMic,
            micOn && styles.liveMicOn,
            micDisabled && styles.liveMicDisabled,
          ]}
        >
          <Icon icon={Mic} color={camera.white} />
        </Pressable>
      ) : null}
      {showCart ? (
        <Pressable
          testID="live-cart-bubble"
          accessibilityRole="button"
          accessibilityLabel={`Mở giỏ hàng, ${cartCount} món`}
          onPress={onOpenCart}
          style={[styles.liveSideButton, styles.liveCartBubble]}
        >
          <Icon icon={ShoppingCart} color={camera.white} />
          <View style={styles.liveCartBadge}>
            <Text testID="live-cart-count" style={styles.liveCartBadgeText}>
              {cartCount}
            </Text>
          </View>
        </Pressable>
      ) : null}
    </View>
  );
});
