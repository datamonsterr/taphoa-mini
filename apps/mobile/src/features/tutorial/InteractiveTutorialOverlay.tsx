import { useState } from 'react';
import { Pressable, StyleSheet, View } from 'react-native';
import { ScaledText } from '@/components/ui';
import { camera, colors, tutorialColors } from '@/theme';
import { tutorialSteps } from './tutorialSteps';

type Props = {
  onStepChange: (step: number) => void;
  onComplete: () => void;
  onSampleVoice?: () => void;
  step?: number;
};

export function InteractiveTutorialOverlay({
  onStepChange,
  onComplete,
  onSampleVoice,
  step: controlledStep,
}: Props) {
  const [internalStep, setInternalStep] = useState(1);
  const step = controlledStep ?? internalStep;
  const current = tutorialSteps[step - 1];
  if (!current) return null;
  const next = () => {
    if (step === tutorialSteps.length) return onComplete();
    const following = step + 1;
    if (controlledStep === undefined) setInternalStep(following);
    onStepChange(following);
  };
  return (
    <View pointerEvents="box-none" style={styles.anchor}>
      <View style={styles.card}>
        <View style={styles.top}>
          <ScaledText variant="caption" style={styles.progress}>
            {step}/4
          </ScaledText>
          <Pressable
            accessibilityRole="button"
            accessibilityLabel="Bỏ qua"
            onPress={onComplete}
            hitSlop={8}
          >
            <ScaledText variant="caption">Bỏ qua</ScaledText>
          </Pressable>
        </View>
        <ScaledText variant="label">{current.title}</ScaledText>
        <ScaledText variant="caption">{current.body}</ScaledText>
        {step === 4 && onSampleVoice ? (
          <Pressable
            accessibilityRole="button"
            style={styles.sample}
            onPress={onSampleVoice}
          >
            <ScaledText variant="caption">
              “Hôm nay bán được bao nhiêu?”
            </ScaledText>
          </Pressable>
        ) : null}
        <View style={styles.bottom}>
          <View style={styles.dots}>
            {tutorialSteps.map((_, index) => (
              <View
                key={index}
                style={[styles.dot, index + 1 === step && styles.active]}
              />
            ))}
          </View>
          <Pressable
            accessibilityRole="button"
            accessibilityLabel={step === 4 ? 'Hoàn tất' : 'Tiếp'}
            onPress={next}
          >
            <ScaledText variant="label" style={styles.action}>
              {step === 4 ? 'Hoàn tất' : 'Tiếp'}
            </ScaledText>
          </Pressable>
        </View>
      </View>
    </View>
  );
}

const styles = StyleSheet.create({
  anchor: { position: 'absolute', top: 54, left: 16, right: 16, zIndex: 20 },
  card: {
    backgroundColor: colors.surface,
    borderRadius: 18,
    padding: 16,
    gap: 8,
    elevation: 8,
    shadowColor: camera.shadow,
    shadowOpacity: 0.18,
    shadowRadius: 12,
  },
  top: {
    flexDirection: 'row',
    justifyContent: 'space-between',
    alignItems: 'center',
  },
  progress: { fontWeight: '700' },
  bottom: {
    flexDirection: 'row',
    alignItems: 'center',
    justifyContent: 'space-between',
    marginTop: 4,
  },
  dots: { flexDirection: 'row', gap: 6 },
  dot: {
    width: 7,
    height: 7,
    borderRadius: 4,
    backgroundColor: tutorialColors.inactiveDot,
  },
  active: { width: 20, backgroundColor: tutorialColors.action },
  action: { color: tutorialColors.action, padding: 8 },
  sample: {
    alignSelf: 'flex-start',
    paddingVertical: 8,
    paddingHorizontal: 12,
    borderRadius: 16,
    backgroundColor: tutorialColors.actionSoft,
  },
});
