import type { ReceiptLine } from '@/lib/api';

export type EditableLine = {
  key: string;
  line?: ReceiptLine;
  name: string;
  quantity: number;
  unitPrice: number;
  productId: string | null;
};
// The API stores line amounts. Preserve their precision when deriving a unit price,
// and round the derived amount once to whole đồng for confirmation.
export const lineTotal = (line: EditableLine) =>
  Math.round(line.quantity * line.unitPrice);
export const validReceiptLine = (line: EditableLine) =>
  line.productId !== null &&
  Number.isInteger(line.quantity) &&
  line.quantity >= 1 &&
  line.quantity <= 2147483647 &&
  Number.isFinite(line.unitPrice) &&
  line.unitPrice >= 0 &&
  Number.isSafeInteger(lineTotal(line));
