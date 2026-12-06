import {
  ALargeSmall,
  ChevronRight,
  Crown,
  Eye,
  Globe,
  Lock,
  Landmark,
  User,
  Volume2,
} from '@/components/icons';
import { useAuth, useSessionList } from '@clerk/expo';
import { useRouter } from 'expo-router';
import { memo, useCallback, useEffect, useMemo, useState } from 'react';
import { ActivityIndicator, ScrollView, StyleSheet, View } from 'react-native';
import { useSafeAreaInsets } from 'react-native-safe-area-context';

import {
  Icon,
  PressableScale,
  ScaledText,
  Switch,
  Text,
} from '@/components/ui';
import { useMe, useMembers, useStore, type BankAccount } from '@/lib/api';
import { bankLabel } from '@/lib/banks';
import { useT } from '@/lib/i18n';
import { useAddPerson } from '@/features/auth/addPerson';
import { signedInSessions } from '@/features/auth/deviceSessions';
import { useMembership } from '@/features/auth/useMembership';
import { useCurrentSessionSignOut } from '@/features/auth/useCurrentSessionSignOut';
import { useChromeStore } from '@/stores/chrome';
import { useCurrentStore } from '@/stores/currentStore';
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

import { StockThresholdRow } from './StockThresholdRow';
import { BankSheet } from './BankSheet';
import { DeviceSessions } from './DeviceSessions';
import { InviteSheet } from './InviteSheet';
import { MemberActions } from './MemberActions';
import { MemberRow } from './MemberRow';
import { SetPinSheet } from './SetPinSheet';
import { StorePicker } from './StorePicker';
import { SwitchPinSheet } from './SwitchPinSheet';
import { fill, strings } from './strings';
import { useSwitchSession } from './useSwitchSession';
import { VoiceSetupSection } from '../voice/VoiceSetupSection';
import { formatAccountNumber, initialOf } from './utils';

/** Space under the content for the floating bottom bar (16 + 64 + 32). */
const BAR_CLEARANCE = 112;

const LANGUAGES: readonly { id: Language; label: string }[] = [
  { id: 'vi', label: 'VI' },
  { id: 'en', label: 'EN' },
];

const bankText = (bank: BankAccount | null | undefined, empty: string) =>
  bank
    ? `${bankLabel(bank)} · ${formatAccountNumber(bank.account_number)}`
    : empty;

const ElderRow = memo(function ElderRow() {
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

const SpeakRow = memo(function SpeakRow() {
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

const TextSizeRow = memo(function TextSizeRow() {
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

const LanguageRow = memo(function LanguageRow() {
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
const PinRow = memo(function PinRow({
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

const SignOutRow = memo(function SignOutRow() {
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

type ActiveSheet = 'invite' | 'bank' | 'setPin' | null;

export function AccountScreen() {
  const t = useT(strings);
  const insets = useSafeAreaInsets();
  const me = useMe();
  const membership = useMembership();
  const store = useStore({ live: true });
  const members = useMembers();
  const activeMembers = useMemo(
    () => members.data?.filter((m) => m.active),
    [members.data],
  );
  const [sheet, setSheet] = useState<ActiveSheet>(null);
  const [pinSaved, setPinSaved] = useState(false);
  const [advanced, setAdvanced] = useState(false);
  const router = useRouter();
  const { userId, sessionId } = useAuth();
  const { sessions } = useSessionList();
  const switcher = useSwitchSession();
  const selectStore = useCurrentStore((s) => s.selectStore);
  const setTabBarHidden = useChromeStore((s) => s.setTabBarHidden);
  const sheetOpen = sheet !== null || switcher.target !== null;
  // The floating tab bar sits above this tab's content, so hide it while a sheet is open.
  useEffect(() => {
    setTabBarHidden(sheetOpen);
    return () => setTabBarHidden(false);
  }, [sheetOpen, setTabBarHidden]);
  const closeSheet = useCallback(() => setSheet(null), []);
  const openInvite = useCallback(() => setSheet('invite'), []);
  const openBank = useCallback(() => setSheet('bank'), []);
  const openSetPin = useCallback(() => {
    setPinSaved(false);
    setSheet('setPin');
  }, []);
  const pinSavedDone = useCallback(() => {
    setSheet(null);
    setPinSaved(true);
  }, []);
  const roleLabel = useCallback(
    (role: 'lead' | 'seller') => t(`role.${role}`),
    [t],
  );
  const addPerson = useCallback(() => {
    // Remember who was signed in, so the add routes can tell when the new person arrives.
    useAddPerson.getState().begin(sessionId ?? null);
    router.push('/add-person');
  }, [router, sessionId]);
  const selectedStoreId = membership?.store.id;
  const chooseStore = useCallback(
    (storeId: string) => {
      if (userId && storeId !== selectedStoreId) selectStore(userId, storeId);
    },
    [userId, selectedStoreId, selectStore],
  );

  const contentStyle = [
    styles.content,
    {
      paddingTop: space[6] + insets.top,
      paddingBottom: BAR_CLEARANCE + insets.bottom,
    },
  ];

  if (me.isError || store.isError) {
    return (
      <View style={styles.screen}>
        <ScrollView
          testID="account-scroll"
          contentContainerStyle={contentStyle}
        >
          <ScaledText variant="title" accessibilityRole="header">
            {t('title')}
          </ScaledText>
          <ScaledText variant="body" style={styles.error}>
            {t('loadError')}
          </ScaledText>
          <PressableScale
            accessibilityRole="button"
            accessibilityLabel={t('retry')}
            pressedScale={0.96}
            onPress={() => {
              void me.refetch();
              void store.refetch();
            }}
            style={styles.retry}
          >
            <ScaledText variant="label" style={styles.retryText}>
              {t('retry')}
            </ScaledText>
          </PressableScale>
        </ScrollView>
      </View>
    );
  }

  if (!me.data || !membership || !store.data) {
    return (
      <View style={styles.screen}>
        <ScrollView
          testID="account-scroll"
          contentContainerStyle={contentStyle}
        >
          <ScaledText variant="title" accessibilityRole="header">
            {t('title')}
          </ScaledText>
          <ActivityIndicator
            accessibilityLabel={t('loading')}
            color={colors.accent}
            size="large"
          />
        </ScrollView>
      </View>
    );
  }

  const role = membership.member.role;
  const isLead = role === 'lead';
  const bank = store.data.bank_account;

  return (
    <View style={styles.screen}>
      <ScrollView testID="account-scroll" contentContainerStyle={contentStyle}>
        <View style={styles.identity}>
          <View style={styles.storeAvatar}>
            <Text style={styles.storeInitial}>
              {initialOf(store.data.name)}
            </Text>
          </View>
          <View style={styles.grow}>
            <ScaledText variant="heading" accessibilityRole="header">
              {store.data.name}
            </ScaledText>
            <View style={styles.badge}>
              <Icon
                icon={isLead ? Crown : User}
                size={18}
                color={colors.onAccent}
              />
              <ScaledText variant="caption" style={styles.badgeText}>
                {roleLabel(role)}
              </ScaledText>
            </View>
          </View>
        </View>

        <ScaledText variant="caption" style={styles.acting}>
          {fill(t('acting'), { name: membership.member.display_name })}
        </ScaledText>

        <ScaledText variant="label" accessibilityRole="header">
          {t('group.store')}
        </ScaledText>
        {me.data.memberships.length > 1 ? (
          <StorePicker
            memberships={me.data.memberships}
            selectedId={membership.store.id}
            roleLabel={roleLabel}
            onSelect={chooseStore}
          />
        ) : null}

        <MemberRow
          members={activeMembers}
          failed={members.isError}
          roleLabel={roleLabel}
          countLabel={fill(t('members.count'), {
            n: activeMembers?.length ?? 0,
          })}
          errorLabel={t('members.error')}
          inviteLabel={isLead ? t('invite.open') : null}
          onInvite={openInvite}
        />
        {isLead ? (
          <MemberActions members={activeMembers} roleLabel={roleLabel} />
        ) : null}

        <PressableScale
          accessibilityRole="button"
          accessibilityLabel={t('bank.row')}
          accessibilityState={{ disabled: !isLead }}
          disabled={!isLead}
          pressedScale={0.98}
          onPress={openBank}
          style={[styles.row, styles.rowRight16]}
        >
          <Icon icon={Landmark} color={colors.inkMuted} />
          <ScaledText
            variant="label"
            numberOfLines={1}
            style={[styles.grow, styles.num]}
          >
            {bankText(bank, t('bank.add'))}
          </ScaledText>
          {isLead ? <Icon icon={ChevronRight} color={colors.inkMuted} /> : null}
        </PressableScale>

        {isLead ? (
          <StockThresholdRow value={store.data.low_stock_threshold} />
        ) : null}
        <PressableScale
          accessibilityRole="button"
          accessibilityLabel="Hướng dẫn sử dụng"
          onPress={() => {
            useSettingsStore.getState().resetTutorial();
            router.replace('/');
          }}
          style={[styles.row, styles.rowRight16]}
        >
          <ScaledText variant="label" style={styles.grow}>
            Hướng dẫn sử dụng
          </ScaledText>
          <Icon icon={ChevronRight} color={colors.inkMuted} />
        </PressableScale>
        <ScaledText variant="label" accessibilityRole="header">
          {t('group.accessibility')}
        </ScaledText>
        <ElderRow />
        <SpeakRow />
        <TextSizeRow />
        <LanguageRow />
        <PressableScale
          accessibilityRole="button"
          accessibilityLabel={t('group.advanced')}
          accessibilityState={{ expanded: advanced }}
          onPress={() => setAdvanced(!advanced)}
          style={styles.groupToggle}
        >
          <ScaledText variant="label">{t('group.advanced')}</ScaledText>
          <View style={advanced ? styles.chevronExpanded : undefined}>
            <Icon icon={ChevronRight} color={colors.inkMuted} />
          </View>
        </PressableScale>
        {advanced ? (
          <>
            <PinRow hasPin={membership.member.has_pin} onPress={openSetPin} />
            {pinSaved ? (
              <ScaledText
                accessibilityRole="alert"
                variant="caption"
                style={styles.saved}
              >
                {t('pin.saved')}
              </ScaledText>
            ) : null}
            <DeviceSessions
              sessions={signedInSessions(sessions)}
              currentId={sessionId ?? null}
              busy={switcher.busy}
              error={switcher.target ? null : switcher.error}
              onSwitch={switcher.begin}
              onAdd={addPerson}
            />
            <VoiceSetupSection />
          </>
        ) : null}
        <SignOutRow />
      </ScrollView>

      {sheet === 'invite' ? <InviteSheet onClose={closeSheet} /> : null}
      {sheet === 'setPin' ? (
        <SetPinSheet onClose={closeSheet} onSaved={pinSavedDone} />
      ) : null}
      {sheet === 'bank' ? (
        <BankSheet initial={bank} onClose={closeSheet} />
      ) : null}
      {switcher.target ? (
        <SwitchPinSheet
          target={switcher.target}
          error={switcher.error}
          busy={switcher.busy}
          attempt={switcher.attempt}
          onSubmit={switcher.submitPin}
          onClose={switcher.cancel}
        />
      ) : null}
    </View>
  );
}

const styles = StyleSheet.create({
  screen: { flex: 1, backgroundColor: colors.surface },
  content: { paddingHorizontal: space[4], gap: space[4] },
  grow: { flex: 1, minWidth: 0 },
  chevronExpanded: { transform: [{ rotate: '90deg' }] },
  groupToggle: {
    minHeight: 56,
    flexDirection: 'row',
    alignItems: 'center',
    justifyContent: 'space-between',
  },
  identity: { flexDirection: 'row', alignItems: 'center', gap: space[4] },
  storeAvatar: {
    width: 72,
    height: 72,
    alignItems: 'center',
    justifyContent: 'center',
    borderRadius: radius.full,
    backgroundColor: colors.accentSoft,
  },
  storeInitial: {
    fontFamily: fontFamily.extrabold,
    fontSize: fontSize[28],
    lineHeight: 28,
    color: colors.accent,
  },
  badge: {
    alignSelf: 'flex-start',
    flexDirection: 'row',
    alignItems: 'center',
    gap: space[1],
    minHeight: 32,
    marginTop: 6,
    paddingHorizontal: space[3],
    borderRadius: radius.full,
    backgroundColor: colors.accent,
  },
  badgeText: { fontFamily: fontFamily.semibold, color: colors.onAccent },
  row: {
    flexDirection: 'row',
    alignItems: 'center',
    gap: space[3],
    minHeight: 72,
    paddingLeft: space[4],
    borderRadius: radius.lg,
    backgroundColor: colors.surfaceSoft,
  },
  rowRight16: { paddingRight: space[4] },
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
  num: { color: colors.ink, fontVariant: ['tabular-nums'] },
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
  error: { color: colors.danger },
  acting: { color: colors.inkMuted },
  saved: { color: colors.success },
  retry: {
    alignSelf: 'flex-start',
    minHeight: 56,
    paddingHorizontal: 24,
    alignItems: 'center',
    justifyContent: 'center',
    borderRadius: radius.full,
    backgroundColor: colors.ink,
  },
  retryText: { color: colors.onInk },
});
