import type { BBox } from '@/lib/bbox';

import type { StripItem } from './AlternativesStrip';

export type CaptureMode = 'one' | 'many';

export type Detection = {
  id: string;
  name: string;
  /** Top-1 match price in đồng. */
  price: number;
  /** `[x, y, width, height]` in image pixels. */
  bbox: BBox;
  /** Top-1 below the match threshold. */
  lowMatch?: boolean;
  /** Server verdict `ambiguous`: looks low (amber) until the seller picks a candidate. */
  ambiguous?: boolean;
  /** Top-1 first, then look-alikes. */
  alternatives?: readonly StripItem[];
};
