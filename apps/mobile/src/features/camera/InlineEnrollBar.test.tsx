import { fireEvent, screen } from '@testing-library/react-native';

import { renderWithProviders } from '@/test/render';
import { InlineEnrollBar } from './InlineEnrollBar';

it('uses system price input, scan button and inline save controls', async () => {
  const onSave = jest.fn();
  await renderWithProviders(
    <InlineEnrollBar onSave={onSave} onCancel={jest.fn()} onScan={jest.fn()} />,
  );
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
