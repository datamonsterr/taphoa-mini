import { Check } from '@/components/icons';
import { Linking, StyleSheet, View } from 'react-native';

import { Icon, Text } from '@/components/ui';
import { useT } from '@/lib/i18n';
import { colors, radius, space, typography } from '@/theme';

import { CatalogSearch } from './CatalogSearch';
import type { DraftProduct } from './draft';
import { FallbackPane } from './FallbackPane';
import { StatusPanel } from './StatusPanel';
import { voiceStrings } from './strings';
import type { Phase } from './voiceSalePhase';

export function VoiceSaleStatus({
  shown,
  transcript,
  available,
  addedToCart,
  searchQuery,
  soldMessage,
  retry,
  openCart,
  askAssistant,
  addToCart,
  putInCart,
  abandon,
}: {
  shown: Exclude<Phase, 'draft' | 'listening' | 'understanding'> | 'draft';
  transcript: string;
  available: boolean;
  addedToCart: number;
  searchQuery: string;
  soldMessage: string;
  retry: () => void;
  openCart: () => void;
  askAssistant: () => void;
  addToCart: (text: string) => void;
  putInCart: (product: DraftProduct) => void;
  abandon: () => void;
}) {
  const t = useT(voiceStrings);
  switch (shown) {
    case 'noSpeech':
      return (
        <StatusPanel
          testID="voice-no-speech"
          title={t('noSpeech')}
          actions={[
            {
              label: t('retry'),
              onPress: retry,
              testID: 'voice-retry',
              primary: true,
            },
          ]}
          closeLabel={t('close')}
          onClose={abandon}
        />
      );
    case 'quota':
      return (
        <StatusPanel
          testID="voice-quota"
          title={t('quota')}
          hint={t('quotaHint')}
          actions={[
            {
              label: t('openCart'),
              onPress: openCart,
              testID: 'voice-open-cart',
              primary: true,
            },
          ]}
          closeLabel={t('close')}
          onClose={abandon}
        />
      );
    case 'fallback':
      return (
        <FallbackPane
          reason={available ? 'server' : 'device'}
          onAddToCart={addToCart}
          onOpenCart={openCart}
          onClose={abandon}
        />
      );
    case 'chat':
      return (
        <StatusPanel
          testID="voice-chat-intent"
          title={t('chatTitle')}
          hint={t('chatHint')}
          actions={[
            {
              label: t('askAssistant'),
              onPress: askAssistant,
              testID: 'voice-ask-assistant',
              primary: true,
            },
          ]}
          closeLabel={t('close')}
          onClose={abandon}
        >
          <Text style={styles.quote}>{`“${transcript}”`}</Text>
        </StatusPanel>
      );
    case 'permission':
      return (
        <StatusPanel
          testID="voice-permission"
          title={t('permissionTitle')}
          hint={t('permissionHint')}
          actions={[
            {
              label: t('openSettings'),
              onPress: () => void Linking.openSettings(),
              testID: 'voice-open-settings',
              primary: true,
            },
          ]}
          closeLabel={t('close')}
          onClose={abandon}
        />
      );
    case 'search':
      return (
        <StatusPanel
          testID="voice-search-pane"
          title={t('search')}
          actions={[
            {
              label: t('openCart'),
              onPress: openCart,
              testID: 'voice-open-cart',
              primary: addedToCart > 0,
            },
          ]}
          closeLabel={t('close')}
          onClose={abandon}
        >
          <CatalogSearch
            initialQuery={searchQuery}
            onPick={putInCart}
            notice={
              addedToCart > 0
                ? `${t('addedToCart')} (${addedToCart})`
                : undefined
            }
          />
        </StatusPanel>
      );
    case 'done':
      return (
        <View testID="voice-done" style={styles.done}>
          <View style={styles.disc}>
            <Icon icon={Check} size={64} color={colors.onInk} />
          </View>
          <Text
            accessibilityRole="alert"
            accessibilityLiveRegion="polite"
            style={styles.sold}
          >
            {soldMessage}
          </Text>
        </View>
      );
    default:
      return (
        <StatusPanel
          testID="voice-error"
          title={t('genericError')}
          actions={[
            {
              label: t('retry'),
              onPress: retry,
              testID: 'voice-retry',
              primary: true,
            },
          ]}
          closeLabel={t('close')}
          onClose={abandon}
        />
      );
  }
}

const styles = StyleSheet.create({
  quote: { ...typography.heading, textAlign: 'center', color: colors.ink },
  done: {
    flex: 1,
    alignItems: 'center',
    justifyContent: 'center',
    gap: space[4],
  },
  disc: {
    width: 128,
    height: 128,
    alignItems: 'center',
    justifyContent: 'center',
    borderRadius: radius.full,
    backgroundColor: colors.success,
  },
  sold: { ...typography.heading, textAlign: 'center', color: colors.success },
});
