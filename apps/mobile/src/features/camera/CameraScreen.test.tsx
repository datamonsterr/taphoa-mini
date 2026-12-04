import { act, fireEvent, screen, waitFor } from '@testing-library/react-native';
import { Linking } from 'react-native';

import { ApiError } from '@/lib/api/errors';
import * as images from '@/lib/api/images';
import * as receipts from '@/lib/api/receipts';
import { getMockDb, resetMockDb } from '@/test/mock';
import { renderWithProviders } from '@/test/render';

import { CameraScreen } from './CameraScreen';
import { uploadPartsAsBlobs } from './testing';

let mockParams: Record<string, string>;
let mockPermission: { granted: boolean; canAskAgain: boolean };
const mockPush = jest.fn();
const mockRequest = jest.fn();

jest.mock('expo-router', () => ({
  useRouter: () => ({ push: mockPush }),
  useLocalSearchParams: () => mockParams,
  useIsFocused: () => true,
}));

jest.mock('expo-camera', () => {
  const React = jest.requireActual<typeof import('react')>('react');
  return {
    CameraView: React.forwardRef(function Camera(
      { onCameraReady }: { onCameraReady: () => void },
      ref: React.Ref<unknown>,
    ) {
      React.useImperativeHandle(ref, () => ({
        takePictureAsync: () =>
          Promise.resolve({
            uri: 'file:///receipt.jpg',
            width: 1080,
            height: 1440,
          }),
      }));
      React.useEffect(onCameraReady, [onCameraReady]);
      return null;
    }),
    useCameraPermissions: () => [mockPermission, mockRequest],
  };
});

beforeEach(() => {
  resetMockDb();
  mockParams = { entry: 'receipt' };
  mockPermission = { granted: true, canAskAgain: true };
  mockPush.mockClear();
  mockRequest.mockClear();
  uploadPartsAsBlobs();
});

afterEach(() => jest.restoreAllMocks());

const shutter = () =>
  screen.getByRole('button', { name: 'Chụp và đọc hóa đơn' });

it.each(['entry', 'mode'])(
  'captures and opens a receipt from %s=receipt',
  async (param) => {
    mockParams = { [param]: 'receipt' };
    const scan = jest.spyOn(images, 'createScan');
    const upload = jest.spyOn(images, 'uploadImage');
    await renderWithProviders(<CameraScreen />);
    expect(screen.getByTestId('receipt-camera-screen')).toBeOnTheScreen();
    await waitFor(() => expect(shutter()).toBeEnabled());
    await fireEvent.press(shutter());
    await waitFor(() => expect(mockPush).toHaveBeenCalledTimes(1));
    expect(upload).toHaveBeenCalledWith(
      { uri: 'file:///receipt.jpg', name: 'receipt.jpg', type: 'image/jpeg' },
      'other',
    );
    expect(scan).not.toHaveBeenCalled();
    expect(mockPush).toHaveBeenCalledWith({
      pathname: '/receipts',
      params: { receiptId: getMockDb().receipts[0]!.id },
    });
  },
);

it('blocks another capture while the receipt is being read and retries after no text', async () => {
  let fail!: (error: unknown) => void;
  const create = jest.spyOn(receipts, 'createReceipt').mockImplementationOnce(
    () =>
      new Promise((_, reject) => {
        fail = reject;
      }),
  );
  await renderWithProviders(<CameraScreen />);
  await waitFor(() => expect(shutter()).toBeEnabled());
  await fireEvent.press(shutter());
  await waitFor(() => expect(create).toHaveBeenCalledTimes(1));
  expect(screen.getByText('Đang đọc hóa đơn…')).toBeOnTheScreen();
  const busyShutter = screen.getByRole('button', {
    name: 'Chụp và đọc hóa đơn',
    includeHiddenElements: true,
  });
  expect(busyShutter).toBeDisabled();
  await fireEvent.press(busyShutter);
  expect(create).toHaveBeenCalledTimes(1);
  await act(() =>
    fail(new ApiError(422, { code: 'no_text', error: 'no text' })),
  );
  expect(
    await screen.findByText('Không đọc được chữ trên hóa đơn'),
  ).toBeOnTheScreen();
  await fireEvent.press(shutter());
  await waitFor(() => expect(mockPush).toHaveBeenCalledTimes(1));
  expect(create).toHaveBeenCalledTimes(2);
  expect(create.mock.calls[1]![0]).not.toEqual(create.mock.calls[0]![0]);
});

it.each([true, false])(
  'offers camera permission when canAskAgain=%s',
  async (canAskAgain) => {
    mockPermission = { granted: false, canAskAgain };
    const open = jest
      .spyOn(Linking, 'openSettings')
      .mockResolvedValue(undefined);
    await renderWithProviders(<CameraScreen />);
    expect(
      screen.getByText('Cho phép máy ảnh để đọc hóa đơn'),
    ).toBeOnTheScreen();
    expect(shutter()).toBeDisabled();
    await fireEvent.press(
      screen.getByRole('button', {
        name: canAskAgain ? 'Cho phép máy ảnh' : 'Mở cài đặt',
      }),
    );
    expect(canAskAgain ? mockRequest : open).toHaveBeenCalledTimes(1);
  },
);
