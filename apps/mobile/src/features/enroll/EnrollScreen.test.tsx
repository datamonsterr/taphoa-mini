import { act, fireEvent, screen, waitFor } from '@testing-library/react-native';
import { listProducts } from '@/lib/api';
import * as imagesApi from '@/lib/api/images';
import {
  fetchProductPrefill,
  setPrefillProvider,
  type ProductPrefill,
} from '@/lib/api/prefill';
import * as productsApi from '@/lib/api/products';
import { resetMockDb } from '@/test/mock/db';
import {
  catalogPrefill,
  mockFetchProductPrefill,
  mockPrefillProvider,
  noCatalogMatch,
} from '@/test/mock/prefill';
import { renderWithProviders } from '@/test/render';
import { EnrollScreen } from './EnrollScreen';
import * as localPhoto from './localPhoto';

const mockRouter = { back: jest.fn(), push: jest.fn(), replace: jest.fn() };
let mockParams: Record<string, string> = {};
jest.mock('expo-router', () => ({
  useRouter: () => mockRouter,
  useLocalSearchParams: () => mockParams,
}));

const PHOTO = 'file:///captured.jpg';
const BARCODE = '4006381333931';
const save = () =>
  screen.getByRole('button', { name: 'Lưu vào kho và thêm vào giỏ' });
const nameInput = () => screen.getByLabelText('Tên (không bắt buộc)');
const priceInput = () => screen.getByLabelText('Giá bán');
const realUpload = imagesApi.uploadImage;
function stubUploadAsBlob() {
  return jest
    .spyOn(imagesApi, 'uploadImage')
    .mockImplementation((_file, purpose) =>
      realUpload(new Blob(['x'], { type: 'image/jpeg' }), purpose),
    );
}

beforeEach(() => {
  jest.restoreAllMocks();
  stubUploadAsBlob();
  jest.clearAllMocks();
  mockParams = { photoUri: PHOTO };
  resetMockDb();
});

afterEach(() => {
  setPrefillProvider(null);
  mockFetchProductPrefill.mockReset();
});

it('uses the system number pad and hides gallery editing controls', async () => {
  await renderWithProviders(<EnrollScreen />);
  expect(screen.getByLabelText('Giá bán').props.keyboardType).toBe(
    'number-pad',
  );
  expect(screen.queryByLabelText(/\d+ trên \d+ ảnh/)).toBeNull();
  expect(screen.queryByLabelText('Thêm ảnh góc khác')).toBeNull();
  expect(screen.getByLabelText('Quét mã vạch')).toBeOnTheScreen();
  expect(screen.queryByLabelText(/Mã vạch/)).toBeNull();
  expect(save()).toBeDisabled();
});

it('creates the product from the captured photo and returns to camera', async () => {
  const create = jest.spyOn(productsApi, 'createProduct');
  await renderWithProviders(<EnrollScreen />);
  await fireEvent.changeText(screen.getByLabelText('Giá bán'), '15000');
  await fireEvent.changeText(
    screen.getByLabelText('Tên (không bắt buộc)'),
    'Sữa',
  );
  await fireEvent.press(save());
  await waitFor(() => expect(mockRouter.back).toHaveBeenCalled());
  expect(create.mock.calls[0]![0]).toMatchObject({ name: 'Sữa', price: 15000 });
  const products = await listProducts();
  expect(products.items).toContainEqual(
    expect.objectContaining({ name: 'Sữa', price: 15000 }),
  );
});

it('shows a scanned barcode chip without a text field and saves it', async () => {
  mockParams = { photoUri: PHOTO, barcode: '4006381333931' };
  const create = jest.spyOn(productsApi, 'createProduct');
  await renderWithProviders(<EnrollScreen />);
  expect(screen.getByText('4006381333931')).toBeOnTheScreen();
  expect(screen.queryByLabelText(/Mã vạch/)).toBeNull();
  await fireEvent.changeText(screen.getByLabelText('Giá bán'), '1000');
  await fireEvent.press(save());
  await waitFor(() => expect(mockRouter.back).toHaveBeenCalled());
  expect(create.mock.calls[0]![0]).toMatchObject({ barcode: '4006381333931' });
});

it('keeps save disabled when no photo is available', async () => {
  mockParams = {};
  await renderWithProviders(<EnrollScreen />);
  await fireEvent.changeText(screen.getByLabelText('Giá bán'), '5000');
  expect(save()).toBeDisabled();
});

it('prefills by barcode and submits the catalog name, image and price with one tap', async () => {
  mockParams = { barcode: BARCODE };
  const upload = stubUploadAsBlob();
  const localize = jest
    .spyOn(localPhoto, 'toLocalPhoto')
    .mockResolvedValue('file:///catalog-milk.jpg');
  mockFetchProductPrefill.mockResolvedValue(catalogPrefill);
  setPrefillProvider(mockPrefillProvider);

  await renderWithProviders(<EnrollScreen />);

  expect(await screen.findByText('Giá gợi ý · 18.000đ')).toBeOnTheScreen();
  expect(mockFetchProductPrefill).toHaveBeenCalledWith(
    { barcode: BARCODE },
    expect.anything(),
  );
  expect(nameInput()).toHaveProp('value', catalogPrefill.name);
  expect(priceInput()).toHaveProp('value', '18000');
  expect(screen.getByLabelText('Ảnh sản phẩm gợi ý')).toBeOnTheScreen();
  expect(save()).toBeEnabled();

  await fireEvent.press(save());
  await waitFor(() => expect(mockRouter.back).toHaveBeenCalledTimes(1));
  expect(localize).toHaveBeenCalledWith(catalogPrefill.image_url);
  expect(upload).toHaveBeenCalledTimes(1);
  expect(upload).toHaveBeenCalledWith(
    expect.objectContaining({ uri: 'file:///catalog-milk.jpg' }),
    'enrollment',
  );
  expect((await listProducts()).items).toContainEqual(
    expect.objectContaining({
      barcode: BARCODE,
      name: catalogPrefill.name,
      price: 18_000,
      images: [expect.objectContaining({ image_id: expect.any(String) })],
    }),
  );
});

it('looks up a captured image id and preserves both a typed name and a cleared price', async () => {
  mockParams = { photoUri: PHOTO, imageId: 'captured-image-id' };
  let resolve!: (value: ProductPrefill) => void;
  mockFetchProductPrefill.mockReturnValue(
    new Promise((done) => {
      resolve = done;
    }),
  );
  setPrefillProvider(mockPrefillProvider);

  await renderWithProviders(<EnrollScreen />);
  expect(mockFetchProductPrefill).toHaveBeenCalledWith(
    { image_id: 'captured-image-id' },
    expect.anything(),
  );
  await fireEvent.changeText(nameInput(), 'Tên của tôi');
  await fireEvent.changeText(priceInput(), '23000');
  await fireEvent.changeText(priceInput(), '');
  await act(async () => resolve(catalogPrefill));

  expect(await screen.findByLabelText('Ảnh sản phẩm gợi ý')).toBeOnTheScreen();
  expect(nameInput()).toHaveProp('value', 'Tên của tôi');
  expect(priceInput()).toHaveProp('value', '');
  expect(screen.queryByText(/Giá gợi ý/)).toBeNull();
  expect(save()).toBeDisabled();
});

it.each([
  [0, '0', '0đ'],
  [1_000_000_000, '1000000000', '1.000.000.000đ'],
])('shows the exact non-null catalog price %d', async (price, digits, hint) => {
  mockParams = { photoUri: PHOTO, barcode: BARCODE };
  mockFetchProductPrefill.mockResolvedValue({
    ...catalogPrefill,
    suggested_price: price,
  });
  setPrefillProvider(mockPrefillProvider);

  await renderWithProviders(<EnrollScreen />);

  expect(await screen.findByText(`Giá gợi ý · ${hint}`)).toBeOnTheScreen();
  expect(priceInput()).toHaveProp('value', digits);
  if (price === 0) expect(save()).toBeDisabled();
});

it('looks up a newly scanned barcode and applies only non-null fields', async () => {
  mockFetchProductPrefill.mockResolvedValue({
    ...catalogPrefill,
    image_url: null,
    suggested_price: null,
  });
  setPrefillProvider(mockPrefillProvider);

  await renderWithProviders(<EnrollScreen />);
  expect(mockFetchProductPrefill).not.toHaveBeenCalled();
  await fireEvent.press(screen.getByLabelText('Quét mã vạch'));
  await fireEvent(screen.getByTestId('camera-view'), 'barcodeScanned', {
    data: BARCODE,
  });

  await waitFor(() =>
    expect(nameInput()).toHaveProp('value', catalogPrefill.name),
  );
  expect(mockFetchProductPrefill).toHaveBeenCalledWith(
    { barcode: BARCODE },
    expect.anything(),
  );
  expect(screen.queryByLabelText('Ảnh sản phẩm gợi ý')).toBeNull();
  expect(priceInput()).toHaveProp('value', '');
});

it('ignores an old barcode result after switching to an image-only lookup', async () => {
  mockParams = {
    photoUri: PHOTO,
    barcode: BARCODE,
    imageId: 'captured-image-id',
  };
  let resolveOld!: (value: ProductPrefill) => void;
  mockFetchProductPrefill
    .mockReturnValueOnce(
      new Promise((resolve) => {
        resolveOld = resolve;
      }),
    )
    .mockResolvedValueOnce({ ...catalogPrefill, name: 'Theo ảnh' });
  setPrefillProvider(mockPrefillProvider);

  await renderWithProviders(<EnrollScreen />);
  expect(mockFetchProductPrefill).toHaveBeenNthCalledWith(
    1,
    {
      barcode: BARCODE,
      image_id: 'captured-image-id',
    },
    expect.anything(),
  );
  const signal = mockFetchProductPrefill.mock.calls[0]?.[1];
  await fireEvent.press(screen.getByLabelText('Xóa mã vạch'));

  await waitFor(() => expect(nameInput()).toHaveProp('value', 'Theo ảnh'));
  expect(signal?.aborted).toBe(true);
  await act(async () => resolveOld(catalogPrefill));
  expect(nameInput()).toHaveProp('value', 'Theo ảnh');
});

it.each([
  ['null', () => Promise.resolve(null)],
  ['no match', () => Promise.resolve(noCatalogMatch)],
  ['provider error', () => Promise.reject(new Error('Unavailable'))],
] as const)(
  'keeps manual enrollment unchanged after %s',
  async (_case, response) => {
    mockParams = { photoUri: PHOTO, barcode: BARCODE };
    const upload = stubUploadAsBlob();
    mockFetchProductPrefill.mockImplementation(response);
    setPrefillProvider(mockPrefillProvider);

    await renderWithProviders(<EnrollScreen />);

    expect(mockFetchProductPrefill).toHaveBeenCalledTimes(1);
    expect(nameInput()).toHaveProp('value', '');
    expect(priceInput()).toHaveProp('value', '');
    expect(screen.queryByText(/Giá gợi ý/)).toBeNull();
    expect(save()).toBeDisabled();
    await fireEvent.changeText(nameInput(), 'Hàng tự nhập');
    await fireEvent.changeText(priceInput(), '14000');
    await fireEvent.press(save());
    await waitFor(() => expect(mockRouter.back).toHaveBeenCalledTimes(1));
    expect(upload).toHaveBeenCalledWith(
      expect.objectContaining({ uri: PHOTO }),
      'enrollment',
    );
    expect((await listProducts()).items).toContainEqual(
      expect.objectContaining({ name: 'Hàng tự nhập', price: 14_000 }),
    );
  },
);

it('defaults to no prefill without fetching over the network', async () => {
  const fetch = jest.spyOn(globalThis, 'fetch');
  await expect(fetchProductPrefill({ barcode: BARCODE })).resolves.toBeNull();
  expect(fetch).not.toHaveBeenCalled();
});
