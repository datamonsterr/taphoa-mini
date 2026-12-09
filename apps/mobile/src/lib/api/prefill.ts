export type ProductPrefill = {
  global_product_id: string | null;
  name: string | null;
  brand: string | null;
  size: string | null;
  image_url: string | null;
  suggested_price: number | null;
  confidence: number;
  basis: 'online_median' | 'store_markup' | 'category_markup' | 'none';
};

export interface PrefillProvider {
  fetchProductPrefill(
    input: { barcode?: string; image_id?: string },
    signal?: AbortSignal,
  ): Promise<ProductPrefill | null>;
}

// GET /v1/products/prefill requires a barcode or image_id. Keep the default offline
// until the endpoint is available.
const defaultProvider: PrefillProvider = {
  fetchProductPrefill: async () => null,
};
let provider = defaultProvider;

export function setPrefillProvider(next: PrefillProvider | null): void {
  provider = next ?? defaultProvider;
}

export async function fetchProductPrefill(
  input: Parameters<PrefillProvider['fetchProductPrefill']>[0],
  signal?: AbortSignal,
): Promise<ProductPrefill | null> {
  return provider.fetchProductPrefill(input, signal);
}
