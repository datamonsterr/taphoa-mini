import AsyncStorage from '@react-native-async-storage/async-storage';
import { create } from 'zustand';
import { createJSONStorage, persist } from 'zustand/middleware';

export type Language = 'vi' | 'en';

type SettingsState = {
  elderMode: boolean;
  /**
   * Elder mode was answered on this device (onboarding, or the account switch): the question is
   * asked once. A new install starts unanswered; the choice is preselected ON in onboarding.
   */
  elderAsked: boolean;
  /** Read the total (and the change) aloud on the pay sheet. */
  speakTotal: boolean;
  fontScale: number;
  language: Language;
  tutorialCompleted: boolean;
  setElderMode: (on: boolean) => void;
  setSpeakTotal: (on: boolean) => void;
  setFontScale: (scale: number) => void;
  setLanguage: (language: Language) => void;
  setTutorialCompleted: (done: boolean) => void;
  resetTutorial: () => void;
};

export const initialSettings = {
  elderMode: false,
  elderAsked: false,
  speakTotal: false,
  fontScale: 1,
  language: 'vi' as Language,
  tutorialCompleted: false,
};

export const SETTINGS_STORAGE_KEY = 'taphoa-settings';

/** Settings survive app restarts; only the choices are stored, not the setters. */
export const useSettingsStore = create<SettingsState>()(
  persist(
    (set) => ({
      ...initialSettings,
      /** Turning elder mode on also turns the spoken total on; the seller can switch it off after. */
      setElderMode: (elderMode) =>
        set(
          elderMode
            ? { elderMode, elderAsked: true, speakTotal: true }
            : { elderMode, elderAsked: true },
        ),
      setSpeakTotal: (speakTotal) => set({ speakTotal }),
      setFontScale: (fontScale) => set({ fontScale }),
      setLanguage: (language) => set({ language }),
      setTutorialCompleted: (tutorialCompleted) => set({ tutorialCompleted }),
      resetTutorial: () => set({ tutorialCompleted: false }),
    }),
    {
      name: SETTINGS_STORAGE_KEY,
      version: 3,
      migrate: (persisted, version) => {
        const state = (persisted ?? {}) as Partial<typeof initialSettings>;
        // v1 had no speakTotal: elder-mode users get it on, like a fresh switch.
        const v2 =
          version < 2
            ? { ...state, speakTotal: state.elderMode === true }
            : state;
        // v3 added elderAsked: an install that already stored settings keeps its elder mode
        // as is and is not asked again.
        return version < 3 ? { ...v2, elderAsked: true } : v2;
      },
      storage: createJSONStorage(() => AsyncStorage),
      partialize: ({
        elderMode,
        elderAsked,
        speakTotal,
        fontScale,
        language,
        tutorialCompleted,
      }) => ({
        elderMode,
        elderAsked,
        speakTotal,
        fontScale,
        language,
        tutorialCompleted,
      }),
    },
  ),
);
