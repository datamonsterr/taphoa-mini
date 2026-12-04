import {
  Pressable,
  StyleSheet,
  View,
  type StyleProp,
  type ViewStyle,
} from 'react-native';

import { Text } from '@/components/ui/ScaledText';
import { camera, colors, radius, space, typography } from '@/theme';

import {
  LIVE_AGENT_COUNT_PILL_MAX,
  type LiveAgentMessage,
} from './useLiveAgent';

type AgentChatOverlayProps = {
  message: LiveAgentMessage | null;
  onSelectCount: (count: number) => void;
  style?: StyleProp<ViewStyle>;
};

const quickCounts = [1, 2, 3, 4, LIVE_AGENT_COUNT_PILL_MAX];

export function AgentChatOverlay({
  message,
  onSelectCount,
  style,
}: AgentChatOverlayProps) {
  if (!message) return null;

  return (
    <View pointerEvents="box-none" style={[styles.position, style]}>
      <View pointerEvents="box-none" style={styles.bubble}>
        {message.reply ? (
          <Text accessibilityLiveRegion="polite" style={styles.message}>
            {message.reply}
          </Text>
        ) : null}
        <Text accessibilityLiveRegion="polite" style={styles.message}>
          {message.text}
        </Text>
        {message.kind === 'ask_count' && (
          <>
            <View pointerEvents="box-none" style={styles.options}>
              {quickCounts.map((count) => (
                <Pressable
                  accessibilityRole="button"
                  accessibilityLabel={
                    count === LIVE_AGENT_COUNT_PILL_MAX
                      ? `${count} món trở lên`
                      : `${count} món`
                  }
                  key={count}
                  onPress={() => onSelectCount(count)}
                  style={({ pressed }) => [
                    styles.option,
                    pressed && styles.pressed,
                  ]}
                >
                  <Text style={styles.message}>
                    {count === LIVE_AGENT_COUNT_PILL_MAX ? `${count}+` : count}
                  </Text>
                </Pressable>
              ))}
            </View>
            <Text style={styles.hint}>Hoặc nói số món qua mic.</Text>
          </>
        )}
      </View>
    </View>
  );
}

const styles = StyleSheet.create({
  position: {
    position: 'absolute',
    left: space[4],
    right: space[4],
    top: space[4],
    alignItems: 'center',
  },
  bubble: {
    maxWidth: '100%',
    backgroundColor: camera.chipDark,
    borderRadius: radius.md,
    padding: space[3],
    gap: space[2],
  },
  message: {
    ...typography.label,
    color: colors.cameraInk,
    textAlign: 'center',
  },
  options: {
    flexDirection: 'row',
    flexWrap: 'wrap',
    justifyContent: 'center',
    gap: space[1],
  },
  option: {
    minWidth: 44,
    minHeight: 44,
    alignItems: 'center',
    justifyContent: 'center',
    borderRadius: radius.sm,
    backgroundColor: camera.glass,
    paddingHorizontal: space[2],
  },
  pressed: { backgroundColor: colors.accent },
  hint: { ...typography.caption, color: colors.cameraInk, textAlign: 'center' },
});
