import type { QueryClient } from '@tanstack/react-query';
import { useRef } from 'react';

import { newUuid } from '@/lib/uuid';

export const SALES_PAGE_SIZE = 200;
export const REPORT_STALE_TIME_MS = 5 * 60_000;

export const invalidate = (
  qc: QueryClient,
  ...queryKeys: (readonly unknown[])[]
) =>
  Promise.all(queryKeys.map((queryKey) => qc.invalidateQueries({ queryKey })));

/** Optional key lets callers retain an operation identity across an explicit retry. */
export type Idempotent<T> = T & { idempotencyKey?: string };

/** React Query retries with the same variables object after a lost response. */
export function useOperationKey() {
  const operationKeys = useRef(new WeakMap<object, string>());
  return <T extends object>(input: T & { idempotencyKey?: string }) => {
    if (input.idempotencyKey) return input.idempotencyKey;
    let key = operationKeys.current.get(input);
    if (!key) {
      key = newUuid();
      operationKeys.current.set(input, key);
    }
    return key;
  };
}
