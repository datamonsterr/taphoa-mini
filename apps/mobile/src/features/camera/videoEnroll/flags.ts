import { oneTripEnabled } from '../oneTrip';

/** Build-time gate. Mount the overlay on the available native camera path. */
export function isVideoEnrollEnabled(): boolean {
  return (
    process.env.EXPO_PUBLIC_VIDEO_ENROLL === '1' &&
    process.env.EXPO_PUBLIC_NATIVE_CAMERA === '1' &&
    oneTripEnabled(undefined)
  );
}
