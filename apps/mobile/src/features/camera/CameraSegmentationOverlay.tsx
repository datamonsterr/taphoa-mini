import { PostHogMaskView } from '@/components/ui/ReplayMask';
import type { Detection, Scan } from '@/lib/api/types';
import type { Fit, Rect, Size } from '@/lib/bbox';
import { useT } from '@/lib/i18n';
import { camera, colors, space, typography } from '@/theme';
import { Image } from 'expo-image';
import {
  Platform,
  Pressable,
  StyleSheet,
  Text,
  View,
  type GestureResponderEvent,
} from 'react-native';

import {
  cameraBoxContains,
  cameraDetectionAt,
  cameraScanImageSize,
  cameraSegmentationGeometry,
  type CameraPointSegmentation,
  type CameraSegmentationPoint,
} from './cameraSegmentation';
import { strings } from './strings';

export type CameraSegmentationTap = {
  detection: Detection | null;
  point: CameraSegmentationPoint;
  /** The point is within the returned SAM result's bounds. */
  segmentation: boolean;
};

export type CameraSegmentationOverlayProps = {
  scan: Pick<Scan, 'image' | 'detections'>;
  viewSize: Size;
  /** Dimensions of the captured scan photo, used if the server omits them. */
  imageSize?: Size;
  fit?: Fit;
  /** Set when the preview is horizontally mirrored relative to the scan image. */
  mirrored?: boolean;
  selectedDetectionId?: string;
  segmentation?: CameraPointSegmentation;
  segmentationSelected?: boolean;
  segmentationLabel?: string;
  disabled?: boolean;
  getLabel?: (detection: Detection) => string;
  onTap: (tap: CameraSegmentationTap) => void;
};

const position = ({ x, y, width, height }: Rect) => ({
  left: x,
  top: y,
  width,
  height,
});

function pressLocation(event?: GestureResponderEvent) {
  if (!event?.nativeEvent) return null;
  if (Platform.OS !== 'web') {
    const { locationX: x, locationY: y, target } = event.nativeEvent;
    // A zeroed activation without a native target has no touch location.
    if (target === 0 && x === 0 && y === 0) return null;
    return Number.isFinite(x) && Number.isFinite(y) ? { x, y } : null;
  }
  const { clientX, clientY, detail } =
    event.nativeEvent as unknown as MouseEvent;
  const target = event.currentTarget as unknown as HTMLElement;
  const bounds = target?.getBoundingClientRect?.();
  return bounds &&
    detail !== 0 &&
    Number.isFinite(clientX) &&
    Number.isFinite(clientY)
    ? { x: clientX - bounds.left, y: clientY - bounds.top }
    : null;
}

/** Mount over a centered view of the scan image, using the same fit and mirroring. */
export function CameraSegmentationOverlay({
  scan,
  viewSize,
  imageSize,
  fit = 'cover',
  mirrored = false,
  selectedDetectionId,
  segmentation,
  segmentationSelected,
  segmentationLabel,
  disabled = false,
  getLabel,
  onTap,
}: CameraSegmentationOverlayProps) {
  const t = useT(strings);
  const unnamed = t('unnamed');
  const image = cameraScanImageSize(scan.image, imageSize);
  const geometry =
    image && cameraSegmentationGeometry(image, viewSize, fit, mirrored);
  if (!image || !geometry) return null;

  const current =
    segmentation?.imageId === scan.image.id ? segmentation : undefined;
  const samRect = current ? geometry.boxAt(current.bbox) : null;
  const mask = samRect && current?.mask;
  const selected = scan.detections.find(({ id }) => id === selectedDetectionId);
  const labelFor = (detection: Detection) =>
    getLabel?.(detection) ||
    (detection.match === 'matched' && detection.candidates[0]?.name) ||
    unnamed;
  const emitTap = (point: CameraSegmentationPoint, target?: Detection) => {
    const detection =
      target ??
      (selected && cameraBoxContains(selected.bbox, point.pixel)
        ? selected
        : cameraDetectionAt(scan.detections, point.pixel));
    onTap({
      point,
      detection,
      segmentation: !!current && cameraBoxContains(current.bbox, point.pixel),
    });
  };
  const targets: { testID: string; rect: Rect; detection?: Detection }[] =
    scan.detections.flatMap((detection) => {
      const rect = geometry.boxAt(detection.bbox);
      return rect
        ? [{ testID: `camera-segmentation-${detection.id}`, rect, detection }]
        : [];
    });
  if (samRect)
    targets.push({ testID: 'camera-segmentation-sam', rect: samRect });

  return (
    <View pointerEvents="box-none" style={styles.layer}>
      {disabled ? null : (
        <Pressable
          testID="camera-segmentation-overlay"
          accessible={false}
          focusable={false}
          style={StyleSheet.absoluteFill}
          onPress={(event) => {
            const location = pressLocation(event);
            const point = location && geometry.pointAt(location);
            if (point) emitTap(point);
          }}
        />
      )}
      {mask?.png_base64 &&
      mask.width === image.width &&
      mask.height === image.height ? (
        <PostHogMaskView pointerEvents="none" style={StyleSheet.absoluteFill}>
          <Image
            testID="camera-segmentation-sam-mask"
            source={{ uri: `data:image/png;base64,${mask.png_base64}` }}
            contentFit="fill"
            cachePolicy="none"
            tintColor={colors.accent}
            style={[
              styles.mask,
              position(geometry.imageRect),
              mirrored && styles.mirror,
            ]}
          />
        </PostHogMaskView>
      ) : null}
      {targets.map(({ testID, rect, detection }) => {
        const highlighted = detection
          ? detection === selected
          : (segmentationSelected ?? !selected);
        const label = detection
          ? labelFor(detection)
          : segmentationLabel || unnamed;
        const left = Math.max(0, rect.x);
        const top = Math.max(0, rect.y);
        return (
          <Pressable
            key={testID}
            testID={testID}
            pointerEvents={disabled ? 'none' : 'auto'}
            accessible={!disabled}
            disabled={disabled}
            accessibilityRole="button"
            accessibilityLabel={label}
            accessibilityState={{ selected: highlighted }}
            style={[
              styles.target,
              position(rect),
              highlighted && styles.highlightOrder,
            ]}
            onPress={(event) => {
              const location = pressLocation(event);
              if (location) {
                const point = geometry.pointAt({
                  x: rect.x + location.x,
                  y: rect.y + location.y,
                });
                if (point) emitTap(point);
                return;
              }
              // Keyboard and screen-reader activation selects the center of the visible box.
              const point = geometry.pointAt({
                x: (left + Math.min(viewSize.width, rect.x + rect.width)) / 2,
                y: (top + Math.min(viewSize.height, rect.y + rect.height)) / 2,
              });
              if (point) emitTap(point, detection);
            }}
          >
            <View
              pointerEvents="none"
              testID={
                highlighted
                  ? detection
                    ? 'camera-segmentation-highlight'
                    : 'camera-segmentation-sam-highlight'
                  : undefined
              }
              style={[
                StyleSheet.absoluteFill,
                styles.border,
                highlighted && styles.highlight,
              ]}
            />
            {highlighted ? (
              <Text
                pointerEvents="none"
                numberOfLines={1}
                style={[
                  styles.label,
                  {
                    left: left - rect.x,
                    top: top - rect.y,
                    maxWidth: viewSize.width - left,
                  },
                ]}
              >
                {label}
              </Text>
            ) : null}
          </Pressable>
        );
      })}
    </View>
  );
}

const styles = StyleSheet.create({
  layer: { ...StyleSheet.absoluteFill, overflow: 'hidden' },
  target: { position: 'absolute' },
  highlightOrder: { zIndex: 1 },
  border: {
    borderWidth: StyleSheet.hairlineWidth,
    borderColor: camera.badgeOffLine,
    borderRadius: space[1],
  },
  highlight: { borderWidth: 2, borderColor: colors.accent },
  label: {
    ...typography.label,
    position: 'absolute',
    backgroundColor: colors.accent,
    color: colors.onAccent,
    borderBottomRightRadius: space[1],
    paddingHorizontal: space[2],
    paddingVertical: space[1],
  },
  mask: { position: 'absolute', opacity: 0.35 },
  mirror: { transform: [{ scaleX: -1 }] },
});
