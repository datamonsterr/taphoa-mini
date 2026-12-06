import { useEffect } from 'react';
import { Pressable, StyleSheet, View } from 'react-native';
import Svg, { Circle } from 'react-native-svg';

import { Text } from '@/components/ui';
import { mapBox, type Size } from '@/lib/bbox';
import { t, useT } from '@/lib/i18n';
import { speakVietnamese, stopSpeech } from '@/lib/speech';
import { useSettingsStore } from '@/stores/settings';
import { camera, colors, radius, size, space, typography } from '@/theme';

import { strings } from '../strings';
import { getVideoEnrollPrompt, type VideoEnrollState } from './capture';
import { isVideoEnrollEnabled } from './flags';
import { boxCenter, type Box, type Point } from './geometry';

export type VideoEnrollOverlayProps = {
  state: VideoEnrollState;
  previewSize: Size;
  topInset?: number;
  /** Upright camera frame size before the live preview crops it to cover the view. */
  frameSize?: Size;
  onTap: (point: Point) => void;
};

function CoverageRing({
  coverage,
  label,
  elder,
}: {
  coverage: number;
  label: string;
  elder: boolean;
}) {
  const diameter = elder ? size.tapXl : size.tapMin;
  const stroke = elder ? 6 : 4;
  const center = diameter / 2;
  const ringRadius = (diameter - stroke) / 2;
  const circumference = 2 * Math.PI * ringRadius;
  return (
    <View
      accessible
      accessibilityRole="progressbar"
      accessibilityLabel={label}
      accessibilityValue={{ min: 0, max: 100, now: Math.round(coverage * 100) }}
    >
      <Svg width={diameter} height={diameter} testID="video-enroll-ring">
        <Circle
          cx={center}
          cy={center}
          r={ringRadius}
          fill={camera.pillDark}
          stroke={colors.cameraMuted}
          strokeWidth={stroke}
        />
        {coverage > 0 && (
          <Circle
            cx={center}
            cy={center}
            r={ringRadius}
            fill="none"
            stroke={colors.cameraRing}
            strokeWidth={stroke}
            strokeDasharray={circumference}
            strokeDashoffset={circumference * (1 - coverage)}
            origin={`${center}, ${center}`}
            rotation={-90}
          />
        )}
      </Svg>
    </View>
  );
}

/** Place over the live preview. The parent owns the detector, captures and session. */
export function VideoEnrollOverlay(props: VideoEnrollOverlayProps) {
  const prompt = getVideoEnrollPrompt(props.state);
  if (!isVideoEnrollEnabled() || !prompt) return null;
  return <ActiveOverlay {...props} prompt={prompt} />;
}

function ActiveOverlay({
  state,
  previewSize,
  frameSize = previewSize,
  topInset = 0,
  onTap,
  prompt,
}: VideoEnrollOverlayProps & {
  prompt: NonNullable<ReturnType<typeof getVideoEnrollPrompt>>;
}) {
  const translate = useT(strings);
  const elder = useSettingsStore((settings) => settings.elderMode);
  const { width, height } = previewSize;
  const { lockedObject } = state;
  const toPreview = ({ x, y, width, height }: Box) =>
    mapBox(
      [
        x * frameSize.width,
        y * frameSize.height,
        width * frameSize.width,
        height * frameSize.height,
      ],
      frameSize,
      previewSize,
      'cover',
    );
  const lockedBox = lockedObject && toPreview(lockedObject.box);

  useEffect(() => speakVietnamese(t(strings, prompt, 'vi')), [prompt]);
  useEffect(() => stopSpeech, []);

  return (
    <View
      style={styles.overlay}
      pointerEvents="box-none"
      testID="video-enroll-overlay"
    >
      {width > 0 &&
        height > 0 &&
        state.detections.map(({ box, trackingId }, index) => {
          const visible = toPreview(box);
          if (!visible.width || !visible.height) return null;
          const target = elder ? size.tapXl : size.tapMin;
          const horizontal = Math.max(0, (target - visible.width) / 2);
          const vertical = Math.max(0, (target - visible.height) / 2);
          return (
            <Pressable
              key={trackingId ?? `untracked-${index}`}
              accessibilityRole="button"
              accessibilityLabel={translate('videoEnrollLock')}
              hitSlop={{
                top: vertical,
                bottom: vertical,
                left: horizontal,
                right: horizontal,
              }}
              onPress={({ nativeEvent }) => {
                const x = nativeEvent?.locationX;
                const y = nativeEvent?.locationY;
                const inside =
                  x > 0 && y > 0 && x <= visible.width && y <= visible.height;
                const scale = Math.max(
                  width / frameSize.width,
                  height / frameSize.height,
                );
                const drawnWidth = frameSize.width * scale;
                const drawnHeight = frameSize.height * scale;
                onTap(
                  inside
                    ? {
                        x:
                          (visible.x + x + (drawnWidth - width) / 2) /
                          drawnWidth,
                        y:
                          (visible.y + y + (drawnHeight - height) / 2) /
                          drawnHeight,
                      }
                    : boxCenter(box),
                );
              }}
              style={[
                styles.box,
                {
                  left: visible.x,
                  top: visible.y,
                  width: visible.width,
                  height: visible.height,
                },
              ]}
            />
          );
        })}
      {lockedBox && lockedBox.width > 0 && lockedBox.height > 0 && (
        <View
          pointerEvents="none"
          testID="video-enroll-locked"
          style={[
            styles.box,
            styles.locked,
            {
              left: lockedBox.x,
              top: lockedBox.y,
              width: lockedBox.width,
              height: lockedBox.height,
            },
          ]}
        />
      )}
      <View
        pointerEvents="none"
        style={[styles.status, { marginTop: topInset + space[4] }]}
      >
        <Text style={styles.prompt}>{translate(prompt)}</Text>
        {state.phase !== 'searching' && (
          <CoverageRing
            coverage={state.coverage}
            label={translate('videoEnrollCoverage')}
            elder={elder}
          />
        )}
      </View>
    </View>
  );
}

const styles = StyleSheet.create({
  overlay: { ...StyleSheet.absoluteFill, overflow: 'hidden' },
  box: {
    position: 'absolute',
    borderWidth: 2,
    borderRadius: radius.sm,
    borderColor: camera.cornerMark,
  },
  locked: { borderWidth: 4, borderColor: colors.cameraRing },
  status: { alignItems: 'center', margin: space[4], gap: space[2] },
  prompt: {
    ...typography.label,
    color: colors.cameraInk,
    backgroundColor: camera.chipDark,
    borderRadius: radius.sm,
    overflow: 'hidden',
    paddingHorizontal: space[3],
    paddingVertical: space[2],
    textAlign: 'center',
  },
});
