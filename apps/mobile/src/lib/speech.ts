import * as Speech from 'expo-speech';

export function stopSpeech(): void {
  void Speech.stop();
}

/** Speak text in Vietnamese, replacing anything still playing. */
export function speakVietnamese(text: string): void {
  stopSpeech();
  Speech.speak(text, { language: 'vi-VN' });
}
