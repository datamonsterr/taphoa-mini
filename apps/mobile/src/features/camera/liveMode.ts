export type ClientFeedbackEvent = {
  type: 'swap' | 'remove_fp' | 'qty_change' | 'tap_add';
  scanId?: string;
  detectionId?: string;
  originalProductId?: string;
  selectedProductId?: string;
  quantity?: number;
  source: 'ui_list';
};
