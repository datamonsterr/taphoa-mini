export function liveCameraEnabled(param?: string): boolean {
  return process.env.EXPO_PUBLIC_LIVE_CAMERA === '1' || param === '1';
}

export type ClientFeedbackEvent = {
  type: 'swap' | 'remove_fp' | 'qty_change' | 'tap_add';
  scanId?: string;
  detectionId?: string;
  originalProductId?: string;
  selectedProductId?: string;
  quantity?: number;
  source: 'ui_list';
};
