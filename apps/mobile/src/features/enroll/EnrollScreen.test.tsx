import { fireEvent, screen, waitFor } from '@testing-library/react-native';
import { listProducts } from '@/lib/api';
import * as imagesApi from '@/lib/api/images';
import * as productsApi from '@/lib/api/products';
import { resetMockDb } from '@/test/mock/db';
import { renderWithProviders } from '@/test/render';
import { EnrollScreen } from './EnrollScreen';

const mockRouter = { back: jest.fn(), push: jest.fn(), replace: jest.fn() };
let mockParams: Record<string, string> = {};
jest.mock('expo-router', () => ({
  useRouter: () => mockRouter,
  useLocalSearchParams: () => mockParams,
}));

const PHOTO = 'file:///captured.jpg';
const save = () =>
  screen.getByRole('button', { name: 'Lưu vào kho và thêm vào giỏ' });
function stubUploadAsBlob() {
  const real = imagesApi.uploadImage;
  jest
    .spyOn(imagesApi, 'uploadImage')
    .mockImplementation((_file, purpose) =>
      real(new Blob(['x'], { type: 'image/jpeg' }), purpose),
    );
}

beforeEach(() => {
  jest.restoreAllMocks();
  stubUploadAsBlob();
  jest.clearAllMocks();
  mockParams = { photoUri: PHOTO };
  resetMockDb();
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
