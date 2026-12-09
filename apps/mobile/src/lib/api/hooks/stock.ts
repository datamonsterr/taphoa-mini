import {
  useInfiniteQuery,
  useMutation,
  useQuery,
  useQueryClient,
} from '@tanstack/react-query';

import { keys } from '../keys';
import {
  createReceipt,
  listReceipts,
  getReceipt,
  confirmReceipt,
  discardReceipt,
  type ReceiptStatus,
} from '../receipts';
import {
  adjustStock,
  listStock,
  listStockMovements,
  type StockStatus,
} from '../stock';
import type { ReceiptCreate, ReceiptConfirm, StockAdjustment } from '../types';
import { invalidate, useOperationKey, type Idempotent } from './shared';

/** Cursor lists expose flattened items, like useProducts. */
export const useStock = (
  status: StockStatus = 'all',
  options?: { staleTime?: number },
) =>
  useInfiniteQuery({
    queryKey: keys.stock.list(status),
    staleTime: options?.staleTime,
    queryFn: ({ pageParam }) => listStock({ status, cursor: pageParam }),
    initialPageParam: null as string | null,
    getNextPageParam: (last) => last.next_cursor,
    select: (data) => data.pages.flatMap((page) => page.items),
  });

export const useStockMovements = (productId: string | undefined) =>
  useInfiniteQuery({
    queryKey: keys.stockMovements(productId ?? ''),
    queryFn: ({ pageParam }) =>
      listStockMovements(productId!, { cursor: pageParam }),
    enabled: Boolean(productId),
    initialPageParam: null as string | null,
    getNextPageParam: (last) => last.next_cursor,
    select: (data) => data.pages.flatMap((page) => page.items),
  });

export const useReceipts = (status?: ReceiptStatus) =>
  useInfiniteQuery({
    queryKey: keys.receipts.list(status),
    queryFn: ({ pageParam }) => listReceipts({ status, cursor: pageParam }),
    initialPageParam: null as string | null,
    getNextPageParam: (last) => last.next_cursor,
    select: (data) => data.pages.flatMap((page) => page.items),
  });

export const useReceipt = (id: string | undefined) =>
  useQuery({
    queryKey: keys.receipts.detail(id ?? ''),
    queryFn: () => getReceipt(id!),
    enabled: Boolean(id),
  });

export function useAdjustStock(productId: string) {
  const qc = useQueryClient();
  const operationKey = useOperationKey();
  return useMutation({
    mutationFn: (input: Idempotent<StockAdjustment>) => {
      const { idempotencyKey: _key, ...body } = input;
      return adjustStock(productId, body, operationKey(input));
    },
    onSuccess: () =>
      invalidate(
        qc,
        keys.stock.all(),
        keys.products.all(),
        keys.stockMovements(productId),
      ),
  });
}

export function useCreateReceipt() {
  const qc = useQueryClient();
  const operationKey = useOperationKey();
  return useMutation({
    mutationFn: (input: Idempotent<ReceiptCreate>) => {
      const { idempotencyKey: _key, ...body } = input;
      return createReceipt(body, operationKey(input));
    },
    onSuccess: () => invalidate(qc, keys.receipts.all()),
  });
}

export function useConfirmReceipt(id: string) {
  const qc = useQueryClient();
  const operationKey = useOperationKey();
  return useMutation({
    // Offline the request must fail, not wait: a paused confirm leaves only a spinner.
    networkMode: 'always',
    mutationFn: (input: Idempotent<ReceiptConfirm>) => {
      const { idempotencyKey: _key, ...body } = input;
      return confirmReceipt(id, body, operationKey(input));
    },
    onSuccess: () =>
      invalidate(
        qc,
        keys.receipts.all(),
        keys.stock.all(),
        keys.products.all(),
        keys.expenses.all(),
        keys.reports.all(),
        keys.alerts.all(),
        [...keys.all, 'stock-movements'],
      ),
  });
}

export function useDiscardReceipt(id: string) {
  const qc = useQueryClient();
  return useMutation({
    networkMode: 'always',
    mutationFn: () => discardReceipt(id),
    onSuccess: () => invalidate(qc, keys.receipts.all()),
  });
}
