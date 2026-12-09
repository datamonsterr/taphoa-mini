import type { Dict } from './i18n';

export const stockLabels = {
  vi: {
    stock: 'Tồn kho',
    low: 'Sắp hết',
    out: 'Hết hàng',
    ok: 'Còn hàng',
  },
  en: {
    stock: 'Stock',
    low: 'Low stock',
    out: 'Out of stock',
    ok: 'In stock',
  },
} satisfies Dict;

export type StockBadgeStatus =
  Exclude<keyof typeof stockLabels.vi, 'stock'> | 'untracked';
