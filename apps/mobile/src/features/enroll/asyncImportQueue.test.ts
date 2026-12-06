import { useAsyncImportStore, enqueueProductImport } from './asyncImportQueue';
import * as images from '@/lib/api/images';
import * as products from '@/lib/api/products';
import * as downsize from '@/lib/api/downsize';

jest.mock('@/lib/api/images', () => ({ uploadImage: jest.fn() }));
jest.mock('@/lib/api/products', () => ({ addProductImage: jest.fn() }));
jest.mock('@/lib/api/downsize', () => ({
  downsizeForUpload: jest.fn(async (uri) => ({ uri, width: 800, height: 600 })),
}));

beforeEach(() => {
  jest.clearAllMocks();
  useAsyncImportStore.setState({ jobs: {} });
});

test('filters duplicate frames and caps the queued batch at eight; enqueue resolves before upload', async () => {
  let finish!: () => void;
  jest.mocked(images.uploadImage).mockReturnValue(
    new Promise((resolve) => {
      finish = () => resolve({ id: 'image-id' } as never);
    }),
  );
  jest.mocked(products.addProductImage).mockResolvedValue({} as never);
  await expect(
    enqueueProductImport(
      'p',
      Array.from({ length: 10 }, (_, i) => ({
        uri: `file://${i < 2 ? 0 : i}`,
        width: 1600,
        height: 1200,
      })),
    ),
  ).resolves.toBeUndefined();
  expect(useAsyncImportStore.getState().jobs.p).toMatchObject({
    status: 'uploading',
    totalCount: 8,
  });
  expect(downsize.downsizeForUpload).toHaveBeenCalledWith(
    'file://0',
    1600,
    1200,
  );
  finish();
});

test('retries transient failures and exposes completion state', async () => {
  jest.useFakeTimers();
  jest
    .mocked(images.uploadImage)
    .mockRejectedValueOnce(new Error('network'))
    .mockResolvedValue({ id: 'image-id' } as never);
  jest.mocked(products.addProductImage).mockResolvedValue({} as never);
  await enqueueProductImport('retry', [
    { uri: 'file://a', width: 800, height: 600 },
  ]);
  await jest.runAllTimersAsync();
  expect(images.uploadImage).toHaveBeenCalledTimes(2);
  expect(useAsyncImportStore.getState().jobs.retry).toMatchObject({
    status: 'done',
    uploadedCount: 1,
  });
  jest.useRealTimers();
});
