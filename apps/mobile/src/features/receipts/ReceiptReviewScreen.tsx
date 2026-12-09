import { router } from 'expo-router';
import { ArrowLeft, MessageCircleText, Plus } from '@/components/icons';
import { onlineManager } from '@tanstack/react-query';
import { useRef, useState } from 'react';
import {
  ActivityIndicator,
  Alert,
  Platform,
  ScrollView,
  StyleSheet,
  View,
} from 'react-native';
import { useSafeAreaInsets } from 'react-native-safe-area-context';

import { CircleButton, Icon, PressableScale, Text } from '@/components/ui';
import { useAssistantEnabled } from '@/features/assistant/flags';
import { assistantHref } from '@/features/assistant/route';
import { formatDayMonth } from '@/features/digest/utils';
import {
  useConfirmReceipt,
  useDiscardReceipt,
  isApiError,
  useReceipt,
  type Receipt,
  type ReceiptConfirm,
} from '@/lib/api';
import { formatVnd } from '@/lib/format';
import { fill, useT } from '@/lib/i18n';
import { businessDate } from '@/lib/date';
import { colors, radius, space, typography } from '@/theme';
import { ReceiptPhotoModal, ReceiptPhotoStrip } from './ReceiptPhoto';
import { ProductPicker } from './ProductPicker';
import { receiptLineStatus } from './ReceiptLineStatus';
import { Action, ReceiptActionBar } from './ReceiptActionBar';
import { ReceiptLineRow } from './ReceiptLineRow';
import {
  lineTotal,
  validReceiptLine,
  type EditableLine,
} from './receiptReviewLine';
import { ReceiptSummaryLine } from './ReceiptSummaryLine';
import { useReceiptNotice } from './ReceiptToast';
import { strings } from './strings';

export { Action } from './ReceiptActionBar';

const back = () => {
  if (router.canGoBack()) router.back();
  else router.replace('/receipts');
};

/** A request that failed while the phone is offline says so instead of "try again". */
const failureKind = (): 'save' | 'offline' =>
  onlineManager.isOnline() ? 'save' : 'offline';

export function ReceiptReviewScreen({ id }: { id: string }) {
  const t = useT(strings);
  const insets = useSafeAreaInsets();
  const receipt = useReceipt(id);
  return (
    <View
      style={[
        styles.screen,
        { paddingTop: insets.top, paddingBottom: insets.bottom },
      ]}
    >
      {receipt.data ? (
        <Review
          key={receipt.data.id + receipt.data.status}
          receipt={receipt.data}
        />
      ) : (
        <>
          <View style={styles.header}>
            <CircleButton
              icon={ArrowLeft}
              accessibilityLabel={t('back')}
              onPress={back}
            />
            <Text accessibilityRole="header" style={typography.heading}>
              {t('review')}
            </Text>
          </View>
          {receipt.isPending ? (
            <ActivityIndicator accessibilityLabel={t('loading')} />
          ) : (
            <View style={styles.content}>
              {isApiError(receipt.error) && receipt.error.status === 404 ? (
                <>
                  <Text accessibilityRole="alert">{t('notFound')}</Text>
                  <Action
                    label={t('toReceipts')}
                    onPress={() => router.replace('/receipts')}
                  />
                </>
              ) : (
                <>
                  <Text accessibilityRole="alert">{t('error')}</Text>
                  <Action
                    label={t('retry')}
                    onPress={() => void receipt.refetch()}
                  />
                </>
              )}
            </View>
          )}
        </>
      )}
    </View>
  );
}

function Review({ receipt }: { receipt: Receipt }) {
  const t = useT(strings);
  const [lines, setLines] = useState<EditableLine[]>(() =>
    receipt.lines.map((line) => ({
      key: line.id,
      line,
      name: line.product_name,
      quantity: Math.max(1, line.quantity),
      unitPrice: (line.cost ?? 0) / Math.max(1, line.quantity),
      productId: line.product_id,
    })),
  );
  const [paidWith, setPaidWith] =
    useState<ReceiptConfirm['paid_with']>('cash_box');
  const [picker, setPicker] = useState<string | null>(null);
  const [editingPrice, setEditingPrice] = useState<string | null>(null);
  const [photo, setPhoto] = useState(false);
  const [error, setError] = useState<'save' | 'offline' | null>(null);
  const confirm = useConfirmReceipt(receipt.id);
  const discard = useDiscardReceipt(receipt.id);
  const busyRef = useRef(false);
  const newLineNumber = useRef(0);
  // An unchanged retry replays exactly the same confirmation after a lost response.
  const request = useRef<ReceiptConfirm | null>(null);
  const readonly = receipt.status !== 'draft';
  const busy = confirm.isPending || discard.isPending;
  const total = readonly
    ? receipt.total
    : lines.reduce((sum, line) => sum + lineTotal(line), 0);
  const count = lines.reduce((sum, line) => sum + line.quantity, 0);
  const fixes = lines.filter(
    (line) => receiptLineStatus(line.productId, line.unitPrice) !== 'matched',
  ).length;
  const missing = lines.filter((line) => !line.productId);
  const canConfirm =
    lines.length > 0 &&
    lines.length <= 100 &&
    lines.every(validReceiptLine) &&
    Number.isSafeInteger(total) &&
    total > 0 &&
    !busy;
  const change = (key: string, patch: Partial<EditableLine>) =>
    setLines((current) =>
      current.map((line) => (line.key === key ? { ...line, ...patch } : line)),
    );
  const save = async () => {
    if (!canConfirm || busyRef.current) return;
    setError(null);
    // Offline the request would only wait: say so at once and keep the draft as it is.
    if (!onlineManager.isOnline()) {
      setError('offline');
      return;
    }
    busyRef.current = true;
    const body: ReceiptConfirm = {
      lines: lines.map((line) => ({
        ...(line.line ? { line_id: line.line.id } : {}),
        product_id: line.productId!,
        quantity: line.quantity,
        cost: lineTotal(line),
      })),
      paid_with: paidWith,
    };
    if (JSON.stringify(request.current) !== JSON.stringify(body))
      request.current = body;
    try {
      const saved = await confirm.mutateAsync(request.current!);
      useReceiptNotice.setState({ count: saved.lines.length });
      router.replace({ pathname: '/inventory', params: { segment: 'stock' } });
    } catch {
      setError(failureKind());
    } finally {
      busyRef.current = false;
    }
  };
  const discardConfirmed = async () => {
    if (busyRef.current) return;
    busyRef.current = true;
    setError(null);
    try {
      await discard.mutateAsync();
      router.replace('/receipts');
    } catch {
      setError(failureKind());
    } finally {
      busyRef.current = false;
    }
  };
  const discardDraft = () => {
    if (Platform.OS === 'web') {
      if (window.confirm(t('discardPrompt'))) void discardConfirmed();
    } else {
      Alert.alert(t('discardPrompt'), t('discardMessage'), [
        { text: t('cancel'), style: 'cancel' },
        {
          text: t('discard'),
          style: 'destructive',
          onPress: () => void discardConfirmed(),
        },
      ]);
    }
  };
  const assistant = useAssistantEnabled() && !readonly;
  const chosenLine = lines.find((line) => line.key === picker);
  const priceLine = lines.find((line) => line.key === editingPrice);
  return (
    <>
      <View style={styles.header}>
        <CircleButton
          icon={ArrowLeft}
          accessibilityLabel={t('back')}
          disabled={busy}
          onPress={() => {
            if (editingPrice) setEditingPrice(null);
            else back();
          }}
        />
        <View style={styles.grow}>
          <Text accessibilityRole="header" style={typography.heading}>
            {t(readonly ? 'title' : 'review')}
          </Text>
          <Text accessibilityLiveRegion="polite" style={styles.meta}>
            {readonly
              ? [
                  receipt.supplier,
                  formatDayMonth(businessDate(receipt.created_at)),
                  t(receipt.status).toLocaleLowerCase(),
                ]
                  .filter(Boolean)
                  .join(' · ')
              : [
                  receipt.supplier,
                  fill(t('fixCount'), { count: lines.length, fixes }),
                ]
                  .filter(Boolean)
                  .join(' · ')}
          </Text>
        </View>
        {assistant ? (
          <CircleButton
            icon={MessageCircleText}
            accessibilityLabel={t(
              readonly ? 'assistantSummary' : 'assistantEdit',
            )}
            disabled={busy}
            onPress={() =>
              router.push(
                assistantHref({
                  entry: 'receipt',
                  screen: 'receipt',
                  receiptId: receipt.id,
                }),
              )
            }
          />
        ) : null}
      </View>
      <ScrollView
        contentContainerStyle={styles.content}
        keyboardShouldPersistTaps="handled"
      >
        <ReceiptPhotoStrip
          receipt={receipt}
          readonly={readonly}
          onOpen={() => setPhoto(true)}
        />
        {lines.map((line, index) =>
          readonly ? (
            <ReceiptSummaryLine
              key={line.key}
              line={line}
              total={lineTotal(line)}
              readonly={readonly}
              disabled={busy}
              first={index === 0}
              onPick={() => setPicker(line.key)}
            />
          ) : (
            <ReceiptLineRow
              key={line.key}
              line={line}
              disabled={busy}
              editingPrice={editingPrice === line.key}
              onPick={() => setPicker(line.key)}
              onDrop={() => {
                setLines((current) =>
                  current.filter((l) => l.key !== line.key),
                );
                if (editingPrice === line.key) setEditingPrice(null);
              }}
              onQuantityChange={(quantity) => change(line.key, { quantity })}
              onEditPrice={() => setEditingPrice(line.key)}
            />
          ),
        )}
        {!readonly ? (
          <PressableScale
            accessibilityRole="button"
            accessibilityLabel={t('addLine')}
            accessibilityState={{ disabled: busy || lines.length >= 100 }}
            disabled={busy || lines.length >= 100}
            style={styles.addLine}
            onPress={() => {
              const number = ++newLineNumber.current;
              setLines((current) => [
                ...current,
                {
                  key: `new-${number}`,
                  name: fill(t('newLine'), { number }),
                  quantity: 1,
                  unitPrice: 0,
                  productId: null,
                },
              ]);
            }}
          >
            <Icon icon={Plus} />
            <Text style={typography.label}>{t('addLine')}</Text>
          </PressableScale>
        ) : null}
        {!readonly && receipt.parser === 'fallback' ? (
          <Text accessibilityRole="alert" style={styles.notice}>
            {t('fallbackNotice')}
          </Text>
        ) : null}
        {!readonly && missing.length === 0 && total <= 0 ? (
          <Text accessibilityRole="alert" style={styles.error}>
            {t('zeroTotal')}
          </Text>
        ) : null}
        {missing.length > 0 && !readonly ? (
          <Text accessibilityRole="alert" style={styles.error}>
            {fill(t('missingProducts'), {
              lines: missing.map((line) => line.name).join(', '),
            })}
          </Text>
        ) : null}
        {readonly && receipt.expense_id ? (
          <Text
            accessibilityLabel={t('linkedExpense')}
            style={typography.heading}
          >
            {t('linkedExpense')}: {formatVnd(receipt.total)}
          </Text>
        ) : null}
      </ScrollView>
      <ReceiptActionBar
        readonly={readonly}
        priceLine={priceLine}
        count={count}
        total={total}
        error={error}
        busy={busy}
        canConfirm={canConfirm}
        paidWith={paidWith}
        onPriceChange={(lineKey, unitPrice) => change(lineKey, { unitPrice })}
        onPriceDone={() => setEditingPrice(null)}
        onPaymentChange={setPaidWith}
        onSave={() => void save()}
        onDiscard={discardDraft}
      />
      {chosenLine ? (
        <ProductPicker
          line={chosenLine.line ?? { candidates: [] }}
          onClose={() => setPicker(null)}
          onChoose={(productId) => {
            change(chosenLine.key, { productId });
            setPicker(null);
          }}
        />
      ) : null}
      <ReceiptPhotoModal
        uri={receipt.image_url}
        visible={photo}
        onClose={() => setPhoto(false)}
      />
    </>
  );
}

const styles = StyleSheet.create({
  screen: { flex: 1, backgroundColor: colors.surface },
  header: {
    flexDirection: 'row',
    alignItems: 'center',
    gap: space[3],
    padding: space[4],
  },
  content: {
    paddingHorizontal: space[4],
    paddingBottom: space[4],
    gap: space[2],
  },
  grow: { flex: 1, minWidth: 0 },
  meta: { ...typography.caption, color: colors.inkMuted },
  addLine: {
    minHeight: 56,
    alignSelf: 'flex-start',
    flexDirection: 'row',
    alignItems: 'center',
    gap: space[2],
    paddingHorizontal: space[4],
    borderRadius: radius.full,
    backgroundColor: colors.surfaceSoft,
  },
  error: { ...typography.caption, color: colors.danger },
  notice: { ...typography.caption, color: colors.warning },
});
