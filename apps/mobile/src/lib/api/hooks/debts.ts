import {
  keepPreviousData,
  useInfiniteQuery,
  useMutation,
  useQuery,
  useQueryClient,
  type QueryClient,
} from '@tanstack/react-query';

import {
  createCustomer,
  updateCustomer,
  getCustomer,
  listCustomers,
  listDebtEntries,
  createRepayment,
  createDebtAdjustment,
  getDebtSummary,
  type ListCustomersParams,
} from '../debts';
import { keys } from '../keys';
import type {
  CreateCustomerRequest,
  UpdateCustomerRequest,
  CreateRepaymentRequest,
  CreateDebtAdjustmentRequest,
} from '../types';
import { invalidate, useOperationKey } from './shared';

export const useCustomers = (
  params: Omit<ListCustomersParams, 'cursor'> = {},
) =>
  useInfiniteQuery({
    queryKey: keys.customers.list(params),
    queryFn: ({ pageParam }) =>
      listCustomers({ ...params, ...(pageParam ? { cursor: pageParam } : {}) }),
    initialPageParam: null as string | null,
    getNextPageParam: (last) => last.next_cursor,
    select: (data) => data.pages.flatMap((page) => page.items ?? []),
    // Typing in a search box must not blank the list between keystrokes.
    placeholderData: keepPreviousData,
  });
export const useCustomer = (id: string | undefined) =>
  useQuery({
    queryKey: keys.customers.detail(id ?? ''),
    queryFn: () => getCustomer(id!),
    enabled: Boolean(id),
  });
export const useDebtEntries = (id: string | undefined) =>
  useInfiniteQuery({
    queryKey: keys.debtEntries.list(id ?? ''),
    enabled: Boolean(id),
    queryFn: ({ pageParam }) =>
      listDebtEntries(id!, pageParam ? { cursor: pageParam } : {}),
    initialPageParam: null as string | null,
    getNextPageParam: (last) => last.next_cursor,
    select: (data) => data.pages.flatMap((page) => page.items ?? []),
  });
export const useDebtSummary = () =>
  useQuery({ queryKey: keys.debtSummary(), queryFn: getDebtSummary });
const invalidateDebts = (qc: QueryClient) =>
  invalidate(
    qc,
    keys.customers.all(),
    keys.debtEntries.all(),
    keys.debtSummary(),
    keys.reports.all(),
  );
export function useCreateCustomer() {
  const qc = useQueryClient();
  const operationKey = useOperationKey();
  return useMutation({
    mutationFn: (input: Omit<CreateCustomerRequest, 'id'> & { id?: string }) =>
      createCustomer({ ...input, id: input.id ?? operationKey(input) }),
    onSuccess: () => invalidateDebts(qc),
  });
}
export function useUpdateCustomer(id: string) {
  const qc = useQueryClient();
  return useMutation({
    mutationFn: (body: UpdateCustomerRequest) => updateCustomer(id, body),
    onSuccess: () => invalidateDebts(qc),
  });
}
export function useCreateRepayment(id: string) {
  const qc = useQueryClient();
  return useMutation({
    // Offline the request must fail (and the sheet say so), not wait in a paused state.
    networkMode: 'always',
    mutationFn: ({
      idempotencyKey,
      ...body
    }: CreateRepaymentRequest & { idempotencyKey: string }) =>
      createRepayment(id, body, idempotencyKey),
    onSuccess: () => invalidateDebts(qc),
  });
}
export function useCreateDebtAdjustment(id: string) {
  const qc = useQueryClient();
  return useMutation({
    mutationFn: ({
      idempotencyKey,
      ...body
    }: CreateDebtAdjustmentRequest & { idempotencyKey: string }) =>
      createDebtAdjustment(id, body, idempotencyKey),
    onSuccess: () => invalidateDebts(qc),
  });
}
