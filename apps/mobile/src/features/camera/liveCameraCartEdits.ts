import { cartLineKey, useCartStore, type CartLine } from '@/stores/cart';

import type { DraftProduct } from '../voice/draft';

export function swapProduct(item: CartLine, product: DraftProduct) {
  useCartStore.setState((state) => {
    const current = state.lines.find(
      (line) => cartLineKey(line) === cartLineKey(item),
    );
    if (!current || current.productId === product.id) return state;
    const changed: CartLine = {
      ...current,
      productId: product.id,
      name: product.name,
      price: product.price,
      imageUrl: product.imageUrl,
      unitId: undefined,
      unitName: undefined,
      manual: false,
    };
    const existing = state.lines.find(
      (line) => cartLineKey(line) === cartLineKey(changed),
    );
    return {
      lines: state.lines.flatMap((line) =>
        line === current
          ? [{ ...changed, qty: changed.qty + (existing?.qty ?? 0) }]
          : line === existing
            ? []
            : [line],
      ),
    };
  });
}

export const setQuantity = (item: CartLine, qty: number) => {
  useCartStore.setState((state) => ({
    lines: state.lines.map((line) =>
      cartLineKey(line) === cartLineKey(item) ? { ...line, qty } : line,
    ),
  }));
};

/** Inverse of removing `qty` of `line`: bump a re-added line, else re-insert at its old slot. */
export const restoreLine = (line: CartLine, index: number, qty: number) =>
  useCartStore.setState((state) => {
    const key = cartLineKey(line);
    if (state.lines.some((item) => cartLineKey(item) === key)) {
      return {
        lines: state.lines.map((item) =>
          cartLineKey(item) === key ? { ...item, qty: item.qty + qty } : item,
        ),
      };
    }
    const lines = [...state.lines];
    lines.splice(Math.min(index, lines.length), 0, { ...line, qty });
    return { lines };
  });
