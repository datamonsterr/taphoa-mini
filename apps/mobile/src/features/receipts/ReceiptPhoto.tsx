import { Image } from 'expo-image';
import { Modal, StyleSheet, View } from 'react-native';

import { ReceiptText, X, ZoomIn } from '@/components/icons';
import { CircleButton, Icon, PressableScale, Text } from '@/components/ui';
import type { Receipt } from '@/lib/api';
import { fill, useT } from '@/lib/i18n';
import { camera, colors, fontFamily, fontSize, radius, space } from '@/theme';

import { strings } from './strings';

export function ReceiptPhotoStrip({
  receipt,
  readonly,
  onOpen,
}: {
  receipt: Receipt;
  readonly: boolean;
  onOpen: () => void;
}) {
  const t = useT(strings);
  return (
    <PressableScale
      accessibilityRole="button"
      accessibilityLabel={t('photo')}
      onPress={onOpen}
      style={[styles.photoStrip, readonly && styles.summaryPhoto]}
    >
      {readonly ? (
        <Icon icon={ReceiptText} color={colors.cameraMuted} />
      ) : (
        <Image
          source={{ uri: receipt.image_url }}
          style={styles.thumbnail}
          contentFit="cover"
        />
      )}
      <Text
        numberOfLines={1}
        style={[styles.photoLabel, readonly && styles.photoLabelCentre]}
      >
        {!readonly && receipt.ocr_line_count != null
          ? fill(t('photoLines'), { count: receipt.ocr_line_count })
          : t('photo')}
      </Text>
      {readonly ? null : <Icon icon={ZoomIn} color={colors.cameraMuted} />}
    </PressableScale>
  );
}

export function ReceiptPhotoModal({
  uri,
  visible,
  onClose,
}: {
  uri: Receipt['image_url'];
  visible: boolean;
  onClose: () => void;
}) {
  const t = useT(strings);
  return (
    <Modal
      visible={visible}
      transparent
      animationType="fade"
      onRequestClose={onClose}
    >
      <View style={styles.photo}>
        <Image
          testID="receipt-full-photo"
          source={{ uri: uri }}
          contentFit="contain"
          style={styles.fullPhoto}
        />
        <CircleButton
          icon={X}
          accessibilityLabel={t('closePhoto')}
          onPress={onClose}
        />
      </View>
    </Modal>
  );
}

const styles = StyleSheet.create({
  thumbnail: {
    width: 32,
    height: 44,
    borderRadius: space[1],
    backgroundColor: colors.surfaceSoft,
  },
  photoStrip: {
    minHeight: 64,
    paddingHorizontal: space[4],
    borderRadius: radius.md,
    backgroundColor: camera.viewfinderBg,
    flexDirection: 'row',
    alignItems: 'center',
    gap: space[3],
  },
  summaryPhoto: { minHeight: 96, justifyContent: 'center' },
  photoLabel: {
    fontFamily: fontFamily.medium,
    fontSize: fontSize[15],
    lineHeight: 20,
    color: colors.cameraMuted,
    flex: 1,
  },
  photoLabelCentre: { flexGrow: 0, flexShrink: 0, flexBasis: 'auto' },
  photo: {
    flex: 1,
    padding: space[8],
    paddingTop: 64,
    paddingBottom: 64,
    alignItems: 'center',
    gap: space[4],
    backgroundColor: colors.cameraBg,
  },
  fullPhoto: { flex: 1, width: '100%' },
});
