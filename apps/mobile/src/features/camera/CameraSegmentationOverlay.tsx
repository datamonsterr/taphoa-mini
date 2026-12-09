import { PostHogMaskView } from '@/components/ui/ReplayMask';
import type { Detection, Scan } from '@/lib/api/types';
import type { Fit, Rect, Size } from '@/lib/bbox';
import { formatVnd } from '@/lib/format';
import { fill, useT } from '@/lib/i18n';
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
import { useEffect, useRef } from 'react';

import {
  cameraBoxContains,
  cameraDetectionAt,
  cameraScanImageSize,
  cameraSegmentationGeometry,
  cameraSegmentPresentation,
  type CameraPointSegmentation,
  type CameraSegmentPresentation,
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
  /** Inset from the top of the overlay (e.g. status bar) to keep labels and dismiss clear. */
  topInset?: number;
  selectedDetectionId?: string;
  presentation?: ReadonlyMap<string, CameraSegmentPresentation>;
  segmentation?: CameraPointSegmentation;
  segmentationDetectionId?: string;
  segmentationSelected?: boolean;
  segmentationLabel?: string;
  segmentationPrice?: number;
  disabled?: boolean;
  getLabel?: (detection: Detection) => string;
  getPrice?: (detection: Detection) => number | undefined;
  onTap: (tap: CameraSegmentationTap) => void;
  onDoubleTap?: (detection: Detection) => void;
  /** One-tap × on the highlighted box. */
  onDismiss?: (detection: Detection) => void;
};

const position = ({ x, y, width, height }: Rect) => ({
  left: x,
  top: y,
  width,
  height,
});

function labelTextColor(color: string) {
  const channel = (start: number) => {
    const value = parseInt(color.slice(start, start + 2), 16) / 255;
    return value <= 0.04045 ? value / 12.92 : ((value + 0.055) / 1.055) ** 2.4;
  };
  const luminance =
    channel(1) * 0.2126 + channel(3) * 0.7152 + channel(5) * 0.0722;
  return luminance > 0.179 ? camera.shadow : colors.onInk;
}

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
  topInset = 0,
  selectedDetectionId,
  presentation = cameraSegmentPresentation(scan),
  segmentation,
  segmentationDetectionId,
  segmentationSelected,
  segmentationLabel,
  segmentationPrice,
  disabled = false,
  getLabel,
  getPrice,
  onTap,
  onDoubleTap,
  onDismiss,
}: CameraSegmentationOverlayProps) {
  const pendingTap = useRef<{
    id: string;
    timer: ReturnType<typeof setTimeout>;
  } | null>(null);
  useEffect(
    () => () => {
      if (pendingTap.current) clearTimeout(pendingTap.current.timer);
    },
    [],
  );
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
  const samStyle = segmentationDetectionId
    ? presentation.get(segmentationDetectionId)
    : undefined;
  const selected = scan.detections.find(({ id }) => id === selectedDetectionId);
  const labelFor = (detection: Detection) =>
    getLabel?.(detection) || detection.candidates[0]?.name || unnamed;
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
  const handleTap = (point: CameraSegmentationPoint, target?: Detection) => {
    const detection = target ?? cameraDetectionAt(scan.detections, point.pixel);
    if (!onDoubleTap || detection?.match !== 'matched') {
      onTap({
        point,
        detection,
        segmentation: !!current && cameraBoxContains(current.bbox, point.pixel),
      });
      return;
    }
    if (pendingTap.current?.id === detection.id) {
      clearTimeout(pendingTap.current.timer);
      pendingTap.current = null;
      onDoubleTap(detection);
      return;
    }
    if (pendingTap.current) {
      clearTimeout(pendingTap.current.timer);
    }
    onTap({
      point,
      detection,
      segmentation: !!current && cameraBoxContains(current.bbox, point.pixel),
    });
    const timer = setTimeout(() => {
      pendingTap.current = null;
    }, 300);
    pendingTap.current = { id: detection.id, timer };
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
            tintColor={samStyle?.color ?? colors.accent}
            style={[
              styles.mask,
              position(geometry.imageRect),
              mirrored && styles.mirror,
            ]}
          />
        </PostHogMaskView>
      ) : samRect ? (
        <View
          pointerEvents="none"
          style={[
            styles.fallbackMask,
            position(samRect),
            { backgroundColor: samStyle?.color ?? colors.accent },
          ]}
        />
      ) : null}
      {scan.detections.map((detection) => {
        const rect = geometry.boxAt(detection.bbox);
        if (!rect) return null;
        const color = presentation.get(detection.id)?.color ?? colors.accent;
        const detectionMask = detection.mask;
        return detectionMask?.png_base64 ? (
          <Image
            key={`mask-${detection.id}`}
            testID={`camera-segmentation-mask-${detection.id}`}
            source={{
              uri: `data:image/png;base64,${detectionMask.png_base64}`,
            }}
            contentFit="fill"
            cachePolicy="none"
            tintColor={color}
            style={[
              styles.mask,
              position(geometry.imageRect),
              mirrored && styles.mirror,
            ]}
          />
        ) : (
          <View
            key={`mask-${detection.id}`}
            testID={`camera-segmentation-mask-${detection.id}`}
            pointerEvents="none"
            style={[
              styles.fallbackMask,
              position(rect),
              { backgroundColor: color },
            ]}
          />
        );
      })}
      {targets.map(({ testID, rect, detection }) => {
        const segment = detection ? presentation.get(detection.id) : samStyle;
        const color = segment?.color ?? colors.accent;
        const highlighted = detection
          ? detection === selected
          : (segmentationSelected ?? !selected);
        const name = detection
          ? labelFor(detection)
          : segmentationLabel || unnamed;
        const price = detection
          ? (getPrice?.(detection) ?? detection.candidates[0]?.price)
          : segmentationPrice;
        const priceLabel =
          price === undefined ? t('noPrice') : formatVnd(price);
        const label = segment
          ? `${segment.uncertain ? '? ' : ''}${segment.index} · ${name} · ${priceLabel}`
          : name;
        const left = Math.max(0, rect.x);
        const top = Math.max(0, rect.y);
        const labelTop = Math.max(topInset, rect.y);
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
                if (point) handleTap(point);
                return;
              }
              // Keyboard and screen-reader activation selects the center of the visible box.
              const point = geometry.pointAt({
                x: (left + Math.min(viewSize.width, rect.x + rect.width)) / 2,
                y: (top + Math.min(viewSize.height, rect.y + rect.height)) / 2,
              });
              if (point) handleTap(point, detection);
            }}
          >
            <View
              pointerEvents="none"
              testID={
                highlighted
                  ? detection
                    ? 'camera-segmentation-highlight'
                    : 'camera-segmentation-sam-highlight'
                  : detection && `camera-segmentation-outline-${detection.id}`
              }
              style={[
                StyleSheet.absoluteFill,
                styles.border,
                {
                  borderColor: color,
                  borderWidth: highlighted ? 2 : 1,
                  borderStyle: segment?.uncertain ? 'dashed' : 'solid',
                },
              ]}
            />
            {segment || highlighted ? (
              <Text
                pointerEvents="none"
                numberOfLines={1}
                style={[
                  styles.label,
                  {
                    left: left - rect.x,
                    top: labelTop - rect.y,
                    maxWidth: viewSize.width - left,
                    backgroundColor: color,
                    color: labelTextColor(color),
                  },
                ]}
              >
                {label}
              </Text>
            ) : null}
          </Pressable>
        );
      })}
      {onDismiss && !disabled && selected
        ? (() => {
            const rect = geometry.boxAt(selected.bbox);
            if (!rect) return null;
            const label = labelFor(selected);
            return (
              <Pressable
                testID={`camera-segmentation-dismiss-${selected.id}`}
                accessibilityRole="button"
                accessibilityLabel={fill(t('dismissSegment'), { name: label })}
                hitSlop={space[1]}
                style={[
                  styles.dismiss,
                  {
                    left: Math.max(
                      0,
                      Math.min(rect.x + rect.width - 44, viewSize.width - 44),
                    ),
                    top: Math.min(
                      Math.max(topInset, rect.y),
                      Math.max(topInset, viewSize.height - 44),
                    ),
                  },
                ]}
                onPress={() => onDismiss(selected)}
              >
                <Text style={styles.dismissGlyph}>×</Text>
              </Pressable>
            );
          })()
        : null}
    </View>
  );
}

const styles = StyleSheet.create({
  layer: { ...StyleSheet.absoluteFill, overflow: 'hidden' },
  target: { position: 'absolute' },
  highlightOrder: { zIndex: 1 },
  border: {
    borderRadius: space[1],
  },
  label: {
    ...typography.caption,
    position: 'absolute',
    borderBottomRightRadius: space[1],
    paddingHorizontal: space[2],
  },
  dismiss: {
    position: 'absolute',
    zIndex: 2,
    width: 44,
    height: 44,
    alignItems: 'center',
    justifyContent: 'center',
  },
  dismissGlyph: {
    ...typography.label,
    width: 28,
    height: 28,
    lineHeight: 28,
    textAlign: 'center',
    overflow: 'hidden',
    borderRadius: 14,
    backgroundColor: colors.danger,
    color: colors.onAccent,
  },
  mask: { position: 'absolute', opacity: 0.35 },
  fallbackMask: { position: 'absolute', opacity: 0.35 },
  mirror: { transform: [{ scaleX: -1 }] },
});
