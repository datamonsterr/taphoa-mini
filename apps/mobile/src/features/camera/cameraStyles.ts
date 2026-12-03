import { StyleSheet } from 'react-native';

import { camera, colors, radius, size, space, typography } from '@/theme';

export const BOARD_VIEWFINDER = 358;
export const STRIP_SLOT = 80;
/** Everything on the board except the viewfinder, so small phones can shrink the square. */
/** Gap between the mode toggle and the viewfinder on the board (76 -> 136). */
export const FINDER_GAP = 60;
export const FIXED_HEIGHT =
  20 + 56 + FINDER_GAP + 8 + STRIP_SLOT + 8 + 64 + 16 + 56 + 32;

export const styles = StyleSheet.create({
  liveFinder: {
    flex: 58,
    position: 'relative',
    overflow: 'hidden',
    backgroundColor: camera.viewfinderBg,
  },
  liveDetectionLayer: { ...StyleSheet.absoluteFill },
  liveBox: {
    position: 'absolute',
    borderWidth: 2,
    borderRadius: radius.sm,
    borderColor: colors.cameraRing,
    backgroundColor: camera.accentTint,
  },
  liveStatus: {
    position: 'absolute',
    alignSelf: 'center',
    bottom: space[3],
    maxWidth: '90%',
    backgroundColor: camera.chipDark,
    borderRadius: radius.sm,
    paddingHorizontal: space[3],
    paddingVertical: space[2],
    gap: space[1],
  },
  liveStatusText: { ...typography.caption, color: colors.cameraInk },
  liveProgressTrack: {
    height: 2,
    borderRadius: radius.full,
    overflow: 'hidden',
    backgroundColor: camera.glass,
  },
  liveProgressBar: { height: '100%', backgroundColor: colors.cameraRing },
  liveDock: {
    flex: 28,
    minHeight: 0,
    backgroundColor: colors.surface,
    paddingHorizontal: space[3],
    paddingVertical: space[2],
  },
  liveSearchHeader: {
    flexDirection: 'row',
    justifyContent: 'space-between',
    alignItems: 'center',
    gap: space[2],
  },
  liveSearchTitle: { ...typography.label, color: colors.ink, flex: 1 },
  liveCancel: {
    minHeight: 44,
    justifyContent: 'center',
    paddingHorizontal: space[2],
  },
  liveCancelText: { ...typography.label, color: colors.accent },
  liveControls: {
    minHeight: size.shutter,
    justifyContent: 'center',
    alignItems: 'center',
    paddingVertical: space[2],
  },
  livePaySlot: {
    position: 'absolute',
    left: '63%',
    right: space[2],
  },
  livePay: {
    alignSelf: 'flex-end',
    minHeight: size.tapMin,
    justifyContent: 'center',
    alignItems: 'center',
    paddingHorizontal: space[2],
    paddingVertical: space[1],
    borderRadius: radius.sm,
    backgroundColor: colors.accent,
  },
  livePayDisabled: { backgroundColor: camera.glass },
  livePayTitle: { ...typography.label, color: colors.onAccent },
  livePayTotal: { ...typography.caption, color: colors.onAccent },
  receiptBusy: {
    flex: 1,
    backgroundColor: colors.scrim,
    alignItems: 'center',
    justifyContent: 'center',
    gap: space[4],
  },
  hidden: { display: 'none' },
  screen: { flex: 1, backgroundColor: colors.cameraBg },
  modeRow: { alignItems: 'center' },
  codeModeButton: {
    position: 'absolute',
    right: space[4],
    minHeight: 48,
    justifyContent: 'center',
    paddingHorizontal: space[2],
  },
  codeModeText: { color: camera.white },
  finderRow: { alignItems: 'center', marginTop: FINDER_GAP },
  stripSlot: {
    height: STRIP_SLOT,
    marginTop: space[2],
    justifyContent: 'center',
  },
  indexChip: {
    color: colors.accent,
    backgroundColor: camera.glass,
    alignSelf: 'center',
    paddingHorizontal: space[3],
    paddingVertical: space[1],
    borderRadius: 999,
  },
  quickHint: { color: colors.accent, textAlign: 'center' },
  controls: {
    flexDirection: 'row',
    alignItems: 'center',
    justifyContent: 'space-around',
    marginTop: space[2],
  },
  arrow: {
    position: 'absolute',
    left: 0,
    right: 0,
    top: -38,
    alignItems: 'center',
  },
  spacer: { flex: 1, minHeight: 16 },
  bottomRow: {
    height: size.tapMin,
    flexDirection: 'row',
    alignItems: 'center',
    justifyContent: 'space-between',
    paddingHorizontal: space[4],
  },
  handle: {
    position: 'absolute',
    left: 0,
    right: 0,
    alignItems: 'center',
  },
  busy: {
    ...StyleSheet.absoluteFill,
    alignItems: 'center',
    justifyContent: 'center',
    backgroundColor: camera.pillDark,
  },
});
