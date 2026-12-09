import type { useCameraPermissions } from 'expo-camera';
import { Image } from 'expo-image';
import { useState, type ComponentProps } from 'react';
import { Linking, View } from 'react-native';
import { GestureDetector, usePanGesture } from 'react-native-gesture-handler';

import { shouldOpenInventory } from '@/components/camera/SwipeHandle';
import { PostHogMaskView } from '@/components/ui/ReplayMask';
import { useT } from '@/lib/i18n';

import { CameraSegmentationOverlay } from './CameraSegmentationOverlay';
import { styles } from './cameraStyles';
import { LivePreview } from './LivePreview';
import { PermissionPrompt } from './PermissionPrompt';
import { strings } from './strings';
import type { useLiveCameraScene } from './useLiveCameraScene';
import type { useOneTripCapture } from './useOneTripCapture';
import { VideoEnrollOverlay } from './videoEnroll/VideoEnrollOverlay';

type CameraPermission = ReturnType<typeof useCameraPermissions>;
type CameraScene = Pick<
  ReturnType<typeof useLiveCameraScene>,
  | 'latest'
  | 'highlightedId'
  | 'missed'
  | 'missedProduct'
  | 'presentation'
  | 'getDetectionProduct'
  | 'onCameraTap'
  | 'dismissDetection'
>;
type VideoCapture = ReturnType<typeof useOneTripCapture>;

export function LiveCameraFinder({
  focused,
  permission,
  requestPermission,
  photoUri,
  barcodeSwap,
  preview,
  enrolling,
  stillScanning,
  searching,
  inventorySwipeEnabled,
  openInventory,
  scene,
  video,
  onVideoTap,
  topInset,
}: {
  focused: boolean;
  permission: CameraPermission[0];
  requestPermission: CameraPermission[1];
  photoUri?: string;
  barcodeSwap: boolean;
  preview: ComponentProps<typeof LivePreview>;
  enrolling: boolean;
  stillScanning: boolean;
  searching: boolean;
  inventorySwipeEnabled: boolean;
  openInventory: () => void;
  scene: CameraScene;
  video: VideoCapture['video'];
  onVideoTap: VideoCapture['onVideoTap'];
  topInset: number;
}) {
  const t = useT(strings);
  const unnamed = t('unnamed');
  const {
    latest,
    highlightedId,
    missed,
    missedProduct,
    presentation,
    getDetectionProduct,
    onCameraTap,
    dismissDetection,
  } = scene;
  const [viewSize, setViewSize] = useState({ width: 0, height: 0 });

  const inventorySwipe = usePanGesture({
    testID: 'live-camera-inventory-pan',
    enabled: inventorySwipeEnabled,
    runOnJS: true,
    activeOffsetY: -8,
    failOffsetX: [-25, 25],
    onDeactivate: ({ canceled, translationY, velocityY }) => {
      if (!canceled && shouldOpenInventory(translationY, velocityY))
        openInventory();
    },
  });

  return (
    <GestureDetector gesture={inventorySwipe} touchAction="none">
      <View
        testID="live-camera-finder"
        style={styles.liveFinder}
        accessible={inventorySwipeEnabled && !latest}
        accessibilityLabel={inventorySwipeEnabled ? 'Khung máy ảnh' : undefined}
        accessibilityHint={
          inventorySwipeEnabled ? 'Vuốt lên để mở cửa hàng' : undefined
        }
        accessibilityActions={
          inventorySwipeEnabled
            ? [{ name: 'activate', label: 'Mở cửa hàng' }]
            : undefined
        }
        onAccessibilityAction={({ nativeEvent }) => {
          if (nativeEvent.actionName === 'activate') openInventory();
        }}
        onLayout={({
          nativeEvent: {
            layout: { width, height },
          },
        }) => setViewSize({ width, height })}
      >
        {focused && photoUri && !barcodeSwap ? (
          <PostHogMaskView style={styles.livePhoto}>
            <Image
              testID="live-camera-photo"
              source={{ uri: photoUri }}
              contentFit="cover"
              cachePolicy="none"
              style={styles.livePhoto}
            />
          </PostHogMaskView>
        ) : focused && permission?.granted ? (
          <LivePreview {...preview} />
        ) : null}
        {permission && !permission.granted ? (
          <PermissionPrompt
            title={t('permissionTitle')}
            actionLabel={t(
              permission.canAskAgain ? 'permissionAsk' : 'permissionSettings',
            )}
            onPress={() =>
              void (permission.canAskAgain
                ? requestPermission()
                : Linking.openSettings())
            }
          />
        ) : null}
        {focused && permission?.granted && latest && !enrolling ? (
          <CameraSegmentationOverlay
            scan={{ ...latest.scan, detections: latest.visible }}
            imageSize={latest.imageSize}
            viewSize={viewSize}
            topInset={topInset}
            selectedDetectionId={highlightedId}
            presentation={presentation}
            segmentation={missed?.segmentation ?? undefined}
            segmentationDetectionId={missed?.id}
            segmentationSelected={!!missed && highlightedId === missed.id}
            segmentationLabel={missedProduct?.name}
            segmentationPrice={missedProduct?.price}
            disabled={stillScanning || searching}
            getLabel={(detection) =>
              getDetectionProduct(detection.id)?.name ??
              detection.candidates[0]?.name ??
              unnamed
            }
            getPrice={(detection) => getDetectionProduct(detection.id)?.price}
            onTap={onCameraTap}
            onDoubleTap={dismissDetection}
            onDismiss={dismissDetection}
          />
        ) : null}
        {video ? (
          <VideoEnrollOverlay
            state={video.state}
            frameSize={video.frameSize}
            previewSize={viewSize}
            topInset={topInset + 52}
            onTap={onVideoTap}
          />
        ) : null}
      </View>
    </GestureDetector>
  );
}
