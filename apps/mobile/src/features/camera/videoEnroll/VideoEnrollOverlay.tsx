import { useEffect } from 'react';
import { Pressable, StyleSheet, View } from 'react-native';
import Svg, { Circle } from 'react-native-svg';

import { Text } from '@/components/ui';
import { t, useT } from '@/lib/i18n';
import { speakVietnamese, stopSpeech } from '@/lib/speech';
import { useSettingsStore } from '@/stores/settings';
import { camera, colors, radius, size, space, typography } from '@/theme';

import { strings } from '../strings';
import { getVideoEnrollPrompt, type VideoEnrollState } from './capture';
import { isVideoEnrollEnabled } from './flags';
import { boxCenter, type Point } from './geometry';

export type VideoEnrollOverlayProps = {
  state: VideoEnrollState;
  /** Size in dp of the same preview the detections were normalized against. */
  previewSize: { width: number; height: number };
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
  onTap,
  prompt,
}: VideoEnrollOverlayProps & {
  prompt: NonNullable<ReturnType<typeof getVideoEnrollPrompt>>;
}) {
  const translate = useT(strings);
  const elder = useSettingsStore((settings) => settings.elderMode);
  const { width, height } = previewSize;
  const { lockedObject } = state;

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
          const target = elder ? size.tapXl : size.tapMin;
          const horizontal = Math.max(0, (target - box.width * width) / 2);
          const vertical = Math.max(0, (target - box.height * height) / 2);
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
                  x > 0 &&
                  y > 0 &&
                  x <= box.width * width &&
                  y <= box.height * height;
                onTap(
                  inside
                    ? { x: box.x + x / width, y: box.y + y / height }
                    : boxCenter(box),
                );
              }}
              style={[
                styles.box,
                {
                  left: box.x * width,
                  top: box.y * height,
                  width: box.width * width,
                  height: box.height * height,
                },
              ]}
            />
          );
        })}
      {lockedObject && width > 0 && height > 0 && (
        <View
          pointerEvents="none"
          testID="video-enroll-locked"
          style={[
            styles.box,
            styles.locked,
            {
              left: lockedObject.box.x * width,
              top: lockedObject.box.y * height,
              width: lockedObject.box.width * width,
              height: lockedObject.box.height * height,
            },
          ]}
        />
      )}
      <View pointerEvents="none" style={styles.status}>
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
