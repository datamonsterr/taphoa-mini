import { ALargeSmall, Eye, Globe, Lock, Volume2 } from '@/components/icons';
import { memo, useCallback } from 'react';
import { StyleSheet, View } from 'react-native';

import {
  Icon,
  PressableScale,
  ScaledText,
  Switch,
  Text,
} from '@/components/ui';
import { useCurrentSessionSignOut } from '@/features/auth/useCurrentSessionSignOut';
import { useT } from '@/lib/i18n';
import { useSettingsStore, type Language } from '@/stores/settings';
import {
  FONT_SCALE_MAX,
  colors,
  fontFamily,
  fontSize,
  formatScale,
  radius,
  space,
  stepFontScale,
  useFontScale,
  useMinFontScale,
} from '@/theme';

import { strings } from './strings';

const LANGUAGES: readonly { id: Language; label: string }[] = [
  { id: 'vi', label: 'VI' },
  { id: 'en', label: 'EN' },
];

export const ElderRow = memo(function ElderRow() {
  const t = useT(strings);
  const elder = useSettingsStore((s) => s.elderMode);
  const setElder = useSettingsStore((s) => s.setElderMode);
  return (
    <View style={[styles.row, styles.rowRight12]}>
      <Icon icon={Eye} color={colors.inkMuted} />
      <ScaledText variant="label" style={styles.grow}>
        {t('elder')}
      </ScaledText>
      <Switch
        value={elder}
        onValueChange={setElder}
        accessibilityLabel={t('elder')}
      />
    </View>
  );
});

export const SpeakRow = memo(function SpeakRow() {
  const t = useT(strings);
  const speak = useSettingsStore((s) => s.speakTotal);
  const setSpeak = useSettingsStore((s) => s.setSpeakTotal);
  return (
    <View style={[styles.row, styles.rowRight12]}>
      <Icon icon={Volume2} color={colors.inkMuted} />
      <ScaledText variant="label" style={styles.grow}>
        {t('speak')}
      </ScaledText>
      <Switch
        value={speak}
        onValueChange={setSpeak}
        accessibilityLabel={t('speak')}
      />
    </View>
  );
});

const StepButton = memo(function StepButton({
  label,
  glyphSize,
  disabled,
  onPress,
}: {
  label: string;
  glyphSize: number;
  disabled: boolean;
  onPress: () => void;
}) {
  return (
    <PressableScale
      accessibilityRole="button"
      accessibilityLabel={label}
      accessibilityState={{ disabled }}
      disabled={disabled}
      hitSlop={2}
      onPress={onPress}
      style={[styles.stepButton, disabled && styles.disabled]}
    >
      <Text
        style={[styles.glyph, { fontSize: glyphSize, lineHeight: glyphSize }]}
      >
        A
      </Text>
    </PressableScale>
  );
});

export const TextSizeRow = memo(function TextSizeRow() {
  const t = useT(strings);
  const scale = useFontScale();
  const minScale = useMinFontScale();
  const setScale = useSettingsStore((s) => s.setFontScale);
  const smaller = useCallback(
    () => setScale(stepFontScale(scale, -1)),
    [scale, setScale],
  );
  const bigger = useCallback(
    () => setScale(stepFontScale(scale, 1)),
    [scale, setScale],
  );
  return (
    <View style={[styles.row, styles.rowRight8]}>
      <Icon icon={ALargeSmall} color={colors.inkMuted} />
      <View style={styles.grow} />
      <View accessibilityLabel={t('textSize')} style={styles.step}>
        <StepButton
          label={t('smaller')}
          glyphSize={16}
          disabled={scale <= minScale}
          onPress={smaller}
        />
        <ScaledText accessibilityLiveRegion="polite" style={styles.stepValue}>
          {formatScale(scale)}
        </ScaledText>
        <StepButton
          label={t('bigger')}
          glyphSize={24}
          disabled={scale >= FONT_SCALE_MAX}
          onPress={bigger}
        />
      </View>
    </View>
  );
});

export const LanguageRow = memo(function LanguageRow() {
  const t = useT(strings);
  const language = useSettingsStore((s) => s.language);
  const setLanguage = useSettingsStore((s) => s.setLanguage);
  return (
    <View style={[styles.row, styles.rowRight8]}>
      <Icon icon={Globe} color={colors.inkMuted} />
      <View style={styles.grow} />
      <View
        accessibilityRole="radiogroup"
        accessibilityLabel={t('language')}
        style={styles.chips}
      >
        {LANGUAGES.map(({ id, label }) => {
          const on = id === language;
          return (
            <PressableScale
              key={id}
              accessibilityRole="radio"
              accessibilityLabel={label}
              accessibilityState={{ checked: on, selected: on }}
              aria-checked={on}
              aria-selected={on}
              hitSlop={{ top: 4, bottom: 4 }}
              pressedScale={0.96}
              onPress={() => setLanguage(id)}
              style={[styles.chip, on && styles.chipOn]}
            >
              <ScaledText
                variant="label"
                style={[styles.chipText, on && styles.chipTextOn]}
              >
                {label}
              </ScaledText>
            </PressableScale>
          );
        })}
      </View>
    </View>
  );
});

/** Board 12: "Mã PIN khóa máy" with a pill: "Đổi" once a PIN exists, "Đặt mã PIN" before. */
export const PinRow = memo(function PinRow({
  hasPin,
  onPress,
}: {
  hasPin: boolean;
  onPress: () => void;
}) {
  const t = useT(strings);
  const action = t(hasPin ? 'pin.change' : 'pin.set');
  return (
    <View style={[styles.row, styles.rowRight8]}>
      <Icon icon={Lock} color={colors.inkMuted} />
      <ScaledText variant="label" style={styles.grow}>
        {t('pin.row')}
      </ScaledText>
      <PressableScale
        accessibilityRole="button"
        accessibilityLabel={hasPin ? t('pin.changeLabel') : action}
        pressedScale={0.96}
        onPress={onPress}
        style={styles.pill}
      >
        <ScaledText variant="label">{action}</ScaledText>
      </PressableScale>
    </View>
  );
});

export const SignOutRow = memo(function SignOutRow() {
  const t = useT(strings);
  const { busy, failed, available, signOut } = useCurrentSessionSignOut();
  return (
    <PressableScale
      accessibilityRole="button"
      accessibilityLabel={t('logout')}
      accessibilityState={{ disabled: busy, busy }}
      testID="account-sign-out"
      disabled={busy || !available}
      pressedScale={0.98}
      onPress={() => {
        void signOut();
      }}
      style={[styles.signOut, busy && styles.disabled]}
    >
      <ScaledText
        variant="label"
        style={failed ? styles.error : styles.signOutText}
      >
        {failed ? t('logoutError') : t('logout')}
      </ScaledText>
    </PressableScale>
  );
});

export const accountRowStyles = StyleSheet.create({
  grow: { flex: 1, minWidth: 0 },
  row: {
    flexDirection: 'row',
    alignItems: 'center',
    gap: space[3],
    minHeight: 72,
    paddingLeft: space[4],
    borderRadius: radius.lg,
    backgroundColor: colors.surfaceSoft,
  },
  error: { color: colors.danger },
});

const styles = StyleSheet.create({
  ...accountRowStyles,
  pill: {
    minHeight: 48,
    paddingHorizontal: space[4],
    alignItems: 'center',
    justifyContent: 'center',
    borderRadius: radius.full,
    backgroundColor: colors.surface,
  },
  // Board Welcome: sign out is a plain muted text link, not a row.
  signOut: {
    alignSelf: 'center',
    minHeight: 56,
    paddingHorizontal: space[4],
    alignItems: 'center',
    justifyContent: 'center',
  },
  signOutText: { color: colors.inkMuted },
  rowRight12: { paddingRight: space[3] },
  rowRight8: { paddingRight: space[2] },
  step: {
    flexDirection: 'row',
    alignItems: 'center',
    gap: space[1],
    padding: space[1],
    borderRadius: radius.full,
    backgroundColor: colors.surfaceSoft,
  },
  stepButton: {
    width: 52,
    height: 52,
    alignItems: 'center',
    justifyContent: 'center',
    borderRadius: radius.full,
    backgroundColor: colors.surface,
  },
  glyph: { fontFamily: fontFamily.bold, color: colors.ink },
  stepValue: {
    minWidth: 40,
    textAlign: 'center',
    fontFamily: fontFamily.bold,
    fontSize: fontSize[22],
    lineHeight: 28,
    color: colors.ink,
    fontVariant: ['tabular-nums'],
  },
  disabled: { opacity: 0.4 },
  chips: { flexDirection: 'row', gap: space[1] },
  chip: {
    minHeight: 48,
    paddingHorizontal: 20,
    alignItems: 'center',
    justifyContent: 'center',
    borderRadius: radius.full,
    backgroundColor: colors.surface,
  },
  chipOn: { backgroundColor: colors.ink },
  chipText: { fontSize: fontSize[17], lineHeight: 22, color: colors.ink },
  chipTextOn: { color: colors.onInk },
});
