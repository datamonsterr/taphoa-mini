import { create } from 'zustand';

import type { CaptureMode } from '@/components/camera';

type ModeState = {
  mode: CaptureMode;
  setMode: (mode: CaptureMode) => void;
};

/** Capture mode survives navigation. */
export const useCaptureModeStore = create<ModeState>()((set) => ({
  mode: 'many',
  setMode: (mode) => set({ mode }),
}));

export const selectMode = (s: ModeState) => s.mode;
