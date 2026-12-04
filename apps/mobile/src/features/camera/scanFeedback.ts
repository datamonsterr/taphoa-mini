import { capture as track } from '@/lib/analytics';

/** A scan with no answer after this long gives up, so the seller is never stuck on the spinner. */
export const SCAN_TIMEOUT_MS = 20_000;
export const SCAN_SLOW_MESSAGE = 'Mạng chậm, chưa nhận diện được. Thử lại.';
export const SCAN_OFFLINE_MESSAGE =
  'Không có mạng. Kiểm tra kết nối rồi thử lại.';
export const SCAN_FAILED_MESSAGE = 'Chưa nhận diện được';

/**
 * Gate C3 (identify p95 ≤ 8 s): shutter press to result or error, logged as `scan.tap_to_result`
 * (logcat / browser console) and the `scan_tap_to_result` product event. A timed-out scan counts
 * as not ok.
 */
export function logScanTiming(
  started: number,
  ok: boolean,
  detectionCount: number,
) {
  const props = {
    duration_ms: Math.round(performance.now() - started),
    ok,
    detection_count: detectionCount,
  };
  console.info('scan.tap_to_result', props);
  track('scan_tap_to_result', props);
}
