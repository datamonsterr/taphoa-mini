import type { PrefillProvider, ProductPrefill } from '@/lib/api/prefill';

export const catalogPrefill: ProductPrefill = {
  global_product_id: '7aeabfc5-4dd5-4e43-96a4-98abe6eeaae9',
  name: 'Sữa tươi',
  brand: 'Thương hiệu mẫu',
  size: '180 ml',
  image_url: 'https://example.com/catalog-milk.jpg?signature=test',
  suggested_price: 18_000,
  confidence: 0.93,
  basis: 'store_markup',
};

export const noCatalogMatch: ProductPrefill = {
  global_product_id: null,
  name: null,
  brand: null,
  size: null,
  image_url: null,
  suggested_price: null,
  confidence: 0,
  basis: 'none',
};

export const mockFetchProductPrefill = jest.fn<
  ReturnType<PrefillProvider['fetchProductPrefill']>,
  Parameters<PrefillProvider['fetchProductPrefill']>
>();

export const mockPrefillProvider: PrefillProvider = {
  fetchProductPrefill: mockFetchProductPrefill,
};
