import {
  keepPreviousData,
  useInfiniteQuery,
  useMutation,
  useQuery,
  useQueryClient,
  type InfiniteData,
  type QueryClient,
} from '@tanstack/react-query';

import { getCatalog, localProducts } from '@/lib/offline/catalog';
import { useOnline } from '@/lib/online';

import { ApiError } from '../errors';
import { keys } from '../keys';
import { applyOptimisticPrice } from '../optimisticPrice';
import {
  canonicalBarcode,
  addProductImage,
  createProduct,
  getProduct,
  listCategories,
  listProducts,
  listPriceHistory,
  patchProduct,
  type ListProductsParams,
} from '../products';
import type { Product, ProductIndexStatus, ProductPatch, Page } from '../types';
import { invalidate } from './shared';

export const useCategories = () =>
  useQuery({ queryKey: keys.categories(), queryFn: listCategories });

const productsQuery = (params: Omit<ListProductsParams, 'cursor'>) => ({
  queryKey: keys.products.list(params),
  queryFn: ({ pageParam }: { pageParam: string | null }) =>
    listProducts({ ...params, cursor: pageParam }),
  initialPageParam: null as string | null,
  getNextPageParam: (last: { next_cursor: string | null }) => last.next_cursor,
});

/** Products matching `params` (e.g. `{ q }`), flattened across cursor pages. */
export function useProducts(params: Omit<ListProductsParams, 'cursor'> = {}) {
  const qc = useQueryClient();
  const online = useOnline();
  return useInfiniteQuery({
    ...productsQuery(params),
    // Typing a search keeps the previous grid on screen until the new page arrives. Offline, a
    // search nobody cached is answered from the catalog snapshot.
    placeholderData: (previous) =>
      (!online ? localProducts(qc, params) : null) ??
      keepPreviousData(previous),
    select: (data) => data.pages.flatMap((page) => page.items),
  });
}

/** Barcode lookup shares product list keys and mutation invalidation. Cached per session. */
export function useLookupBarcode() {
  const client = useQueryClient();
  const online = useOnline();
  return async (barcode: string) => {
    const code = canonicalBarcode(barcode);
    if (!online) {
      const entries = Object.values(getCatalog(client).products).flatMap(
        (product) =>
          [
            product.barcode,
            ...(product.units ?? []).map((unit) => unit.barcode),
          ]
            .filter(
              (value) => value != null && canonicalBarcode(value) === code,
            )
            .map(() => product),
      );
      if (entries.length > 1)
        throw new ApiError(409, {
          error: 'barcode already used',
          code: 'conflict',
        });
      const product = entries[0];
      return product && !product.archived ? product : null;
    }
    const data = await client.fetchInfiniteQuery({
      ...productsQuery({ barcode: code, limit: 1 }),
      staleTime: Infinity,
      gcTime: Infinity,
    });
    return data.pages[0]?.items[0] ?? null;
  };
}

export const useProduct = (id: string | undefined) =>
  useQuery({
    queryKey: keys.products.detail(id ?? ''),
    queryFn: () => getProduct(id!),
    enabled: Boolean(id),
    refetchInterval: (query) =>
      query.state.data?.index_status === 'pending' ? 2000 : false,
  });

export const usePriceHistory = (productId: string | undefined) =>
  useInfiniteQuery({
    queryKey: [...keys.products.all(), 'priceHistory', productId ?? ''],
    queryFn: ({ pageParam }) =>
      listPriceHistory(productId!, { cursor: pageParam }),
    enabled: Boolean(productId),
    initialPageParam: null as string | null,
    getNextPageParam: (last) => last.next_cursor,
    select: (data) => data.pages.flatMap((page) => page.items),
  });

export function useCreateProduct() {
  const qc = useQueryClient();
  return useMutation({
    mutationFn: createProduct,
    // `from_manual_line_id` resolves a flagged line, so the review list and reports move too.
    onSuccess: () =>
      invalidate(
        qc,
        keys.products.all(),
        keys.manualLines.all(),
        keys.reports.all(),
      ),
  });
}

/**
 * A price edit shows at once in the cached detail and lists. The rollback and the refetch live
 * here, not in the screen's `mutate` callbacks, so they still run after the screen unmounted.
 */
export function usePatchProduct() {
  const qc = useQueryClient();
  return useMutation({
    mutationFn: (input: { id: string; patch: ProductPatch }) =>
      patchProduct(input.id, input.patch),
    onMutate: async (input): Promise<{ rollback?: () => void }> =>
      input.patch.price === undefined
        ? {}
        : {
            rollback: await applyOptimisticPrice(
              qc,
              input.id,
              input.patch.price,
            ),
          },
    onError: (_error, _input, context) => context?.rollback?.(),
    onSettled: () =>
      invalidate(qc, keys.products.all(), keys.alerts.all(), keys.stock.all()),
  });
}

export function useAddProductImage() {
  const qc = useQueryClient();
  return useMutation({
    mutationFn: (input: {
      id: string;
      image_id: string;
      detection_id?: string;
    }) =>
      addProductImage(input.id, {
        image_id: input.image_id,
        detection_id: input.detection_id,
      }),
    onSuccess: () => invalidate(qc, keys.products.all()),
  });
}

type CachedProductData = Product | InfiniteData<Page<Product>> | Page<Product>;

const withIndexStatus =
  (id: string, indexStatus: ProductIndexStatus) =>
  (old: CachedProductData | undefined) => {
    if (!old) return old;
    if ('pages' in old) {
      return {
        ...old,
        pages: old.pages.map((page) => ({
          ...page,
          items: page.items.map((item) =>
            item.id === id ? { ...item, index_status: indexStatus } : item,
          ),
        })),
      };
    }
    if ('items' in old) {
      return {
        ...old,
        items: old.items.map((item) =>
          item.id === id ? { ...item, index_status: indexStatus } : item,
        ),
      };
    }
    if ('id' in old && old.id === id) {
      return { ...old, index_status: indexStatus };
    }
    return old;
  };

/**
 * Pure helper for the `product.indexed` outbox event.
 * Patches the cached product detail (keys.product(id)) and product lists' item index_status.
 */
export function applyProductIndexed(
  queryClient: QueryClient,
  data: {
    product_id: string;
    index_status: ProductIndexStatus;
    reference_count?: number;
  },
): void {
  queryClient.setQueriesData<CachedProductData>(
    { queryKey: keys.products.all() },
    withIndexStatus(data.product_id, data.index_status),
  );
}
