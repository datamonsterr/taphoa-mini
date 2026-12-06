import { fireEvent, screen } from '@testing-library/react-native';

import { renderWithProviders } from '@/test/render';
import { InlineEnrollBar } from './InlineEnrollBar';

it('uses system price input, scan button and inline save controls', async () => {
  const onSave = jest.fn();
  await renderWithProviders(
    <InlineEnrollBar onSave={onSave} onCancel={jest.fn()} onScan={jest.fn()} />,
  );
  expect(screen.queryByTestId('sheet-panel')).toBeNull();
  expect(screen.queryByTestId('modal')).toBeNull();
  expect(screen.getByLabelText('Giá bán').props.keyboardType).toBe(
    'number-pad',
  );
  expect(screen.getByLabelText('Quét mã vạch')).toBeOnTheScreen();
  expect(screen.queryByLabelText(/Mã vạch/)).toBeNull();
  expect(screen.queryByText(/\/15/)).toBeNull();
  await fireEvent.changeText(screen.getByLabelText('Giá bán'), '15000');
  await fireEvent.press(screen.getByLabelText('Lưu sản phẩm'));
  expect(onSave).toHaveBeenCalledWith({ name: '', price: 15000 });
});

it('toggles camera scanning and saves or clears the scanned barcode chip', async () => {
  const onScan = jest.fn();
  const onClearBarcode = jest.fn();
  const onSave = jest.fn();
  await renderWithProviders(
    <InlineEnrollBar
      onSave={onSave}
      onCancel={jest.fn()}
      onScan={onScan}
      scannedBarcode="8934567890123"
      onClearBarcode={onClearBarcode}
    />,
  );
  await fireEvent.press(screen.getByLabelText('Quét mã vạch'));
  expect(onScan).toHaveBeenCalledTimes(1);
  expect(screen.getByText('8934567890123')).toBeOnTheScreen();
  await fireEvent.press(screen.getByLabelText('Xóa mã vạch'));
  expect(onClearBarcode).toHaveBeenCalledTimes(1);
  await fireEvent.changeText(screen.getByLabelText('Giá bán'), '12000');
  await fireEvent.press(screen.getByLabelText('Lưu sản phẩm'));
  expect(onSave).toHaveBeenCalledWith({
    name: '',
    price: 12000,
    barcode: '8934567890123',
  });
});
