import { useMutation, useQuery, useQueryClient } from '@tanstack/react-query';

import { keys } from '../keys';
import {
  createExpense,
  deleteExpense,
  updateExpense,
  createSale,
  listExpenses,
  listSales,
} from '../ledger';
import { listManualLines, resolveManualLine } from '../review';
import type {
  CreateExpenseRequest,
  ManualLineStatus,
  Page,
  ResolveManualLineInput,
  Sale,
} from '../types';
import { invalidate, REPORT_STALE_TIME_MS, SALES_PAGE_SIZE } from './shared';

export const useSales = (params: Parameters<typeof listSales>[0] = {}) =>
  useQuery({
    queryKey: keys.sales.list(params),
    queryFn: () => listSales(params),
  });

/** Every sale of a range: pages are followed until the server has no `next_cursor`. */
export const useAllSales = (
  params: Omit<Parameters<typeof listSales>[0], 'cursor' | 'limit'> = {},
  enabled = true,
) =>
  useQuery({
    queryKey: keys.sales.every(params),
    staleTime: REPORT_STALE_TIME_MS,
    enabled,
    queryFn: async () => {
      const items: Sale[] = [];
      let cursor: string | null = null;
      do {
        const page: Page<Sale> = await listSales({
          ...params,
          limit: SALES_PAGE_SIZE,
          cursor,
        });
        items.push(...page.items);
        cursor = page.next_cursor;
      } while (cursor);
      return items;
    },
  });

export const useExpenses = (params: Parameters<typeof listExpenses>[0] = {}) =>
  useQuery({
    queryKey: keys.expenses.list(params),
    queryFn: () => listExpenses(params),
  });

export const useManualLines = (
  status: ManualLineStatus = 'open',
  enabled = true,
) =>
  useQuery({
    queryKey: keys.manualLines.list(status),
    queryFn: () => listManualLines({ status }),
    enabled,
  });

/** A sale changes the reports, the stock shown on products and the margin alerts. */
export function useCreateSale() {
  const qc = useQueryClient();
  return useMutation({
    mutationFn: createSale,
    onSuccess: () =>
      invalidate(
        qc,
        keys.sales.all(),
        keys.customers.all(),
        keys.debtEntries.all(),
        keys.debtSummary(),
        keys.stock.all(),
        [...keys.all, 'stock-movements'],
        keys.manualLines.all(),
        keys.reports.all(),
        keys.products.all(),
        keys.alerts.all(),
      ),
  });
}

/** An expense changes the reports; purchase lines also move cost, stock and alerts. */
export function useCreateExpense() {
  const qc = useQueryClient();
  return useMutation({
    mutationFn: (body: CreateExpenseRequest) => createExpense(body),
    onSuccess: (_expense, body) =>
      invalidate(
        qc,
        keys.expenses.all(),
        keys.reports.all(),
        ...(body.purchase_lines?.length
          ? [keys.products.all(), keys.alerts.all()]
          : []),
      ),
  });
}

/** Editing or deleting an expense moves the reports; the list and its detail refetch. */
export function useUpdateExpense() {
  const qc = useQueryClient();
  return useMutation({
    mutationFn: (
      input: { id: string } & Parameters<typeof updateExpense>[1],
    ) => {
      const { id, ...patch } = input;
      return updateExpense(id, patch);
    },
    onSuccess: () => invalidate(qc, keys.expenses.all(), keys.reports.all()),
  });
}

export function useDeleteExpense() {
  const qc = useQueryClient();
  return useMutation({
    mutationFn: (id: string) => deleteExpense(id),
    onSuccess: () => invalidate(qc, keys.expenses.all(), keys.reports.all()),
  });
}

/** Link, enrol or dismiss a hand-priced sale line. */
export function useResolveManualLine() {
  const qc = useQueryClient();
  return useMutation({
    mutationFn: (input: { lineId: string } & ResolveManualLineInput) =>
      resolveManualLine(input.lineId, {
        action: input.action,
        ...(input.product_id ? { product_id: input.product_id } : {}),
      }),
    onSuccess: () =>
      invalidate(
        qc,
        keys.manualLines.all(),
        keys.reports.all(),
        keys.products.all(),
      ),
  });
}
