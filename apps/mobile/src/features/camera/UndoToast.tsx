import { Pressable, StyleSheet, Text, View } from 'react-native';

import { colors, radius, space, typography } from '@/theme';
import { useT } from '@/lib/i18n';

import { strings } from './strings';

type Props = { message: string; onUndo: () => void };

/** One-tap undo for a cart edit; the caller decides how long it stays. */
export function UndoToast({ message, onUndo }: Props) {
  const t = useT(strings);
  return (
    <View
      testID="undo-toast"
      accessibilityLiveRegion="polite"
      style={styles.toast}
    >
      <Text numberOfLines={1} style={styles.message}>
        {message}
      </Text>
      <Pressable
        accessibilityRole="button"
        accessibilityLabel={t('undo')}
        onPress={onUndo}
        style={styles.action}
      >
        <Text style={styles.actionLabel}>{t('undo')}</Text>
      </Pressable>
    </View>
  );
}

const styles = StyleSheet.create({
  toast: {
    flexDirection: 'row',
    alignItems: 'center',
    gap: space[2],
    paddingLeft: space[3],
    borderRadius: radius.full,
    backgroundColor: colors.ink,
  },
  message: { ...typography.caption, flexShrink: 1, color: colors.surface },
  action: {
    minHeight: 44,
    minWidth: 44,
    justifyContent: 'center',
    paddingHorizontal: space[3],
  },
  actionLabel: { ...typography.label, color: colors.accentSoft },
});
