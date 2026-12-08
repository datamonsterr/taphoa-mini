import type { BBox } from '@/lib/bbox';

export type ClientFeedbackEvent = {
  type:
    | 'swap'
    | 'remove_fp'
    | 'qty_change'
    | 'tap_add'
    | 'add_missed'
    | 'voice_glm'
    | 'undo';
  scanId?: string;
  detectionId?: string;
  proposalId?: string;
  bbox?: [...BBox];
  originalProductId?: string;
  selectedProductId?: string;
  quantity?: number;
  source: 'ui_list' | 'camera_tap' | 'voice_glm';
};
