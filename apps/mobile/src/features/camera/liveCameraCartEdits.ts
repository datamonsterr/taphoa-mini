import { cartLineKey, useCartStore, type CartLine } from '@/stores/cart';

import type { DraftProduct } from '../voice/draft';

/** Swaps a row's product; returns the exact inverse, or undefined when nothing changed. */
export function swapProduct(item: CartLine, product: DraftProduct) {
  const { lines } = useCartStore.getState();
  const index = lines.findIndex(
    (line) => cartLineKey(line) === cartLineKey(item),
  );
  const current = lines[index];
  if (!current || current.productId === product.id) return;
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
  const changedKey = cartLineKey(changed);
  const existing = lines.find((line) => cartLineKey(line) === changedKey);
  useCartStore.setState({
    lines: lines.flatMap((line) =>
      line === current
        ? [{ ...changed, qty: changed.qty + (existing?.qty ?? 0) }]
        : line === existing
          ? []
          : [line],
    ),
  });
  return () => {
    useCartStore.setState((state) => ({
      lines: state.lines.flatMap((line) => {
        if (cartLineKey(line) !== changedKey) return [line];
        const qty = line.qty - current.qty;
        return qty > 0 ? [{ ...(existing ?? line), qty }] : [];
      }),
    }));
    restoreLine(current, index, current.qty);
  };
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
