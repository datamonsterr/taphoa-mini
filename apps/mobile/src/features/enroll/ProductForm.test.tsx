import { fireEvent, screen } from '@testing-library/react-native';

import { renderWithProviders } from '@/test/render';
import { ProductForm } from './ProductForm';

const form = (onSave = jest.fn()) => (
  <ProductForm
    photos={[{ id: 'one', uri: 'file:///one.jpg' }]}
    onSave={onSave}
    saving={false}
    onClose={jest.fn()}
  />
);

it('uses the system number pad and removes photo editing controls', async () => {
  const onSave = jest.fn();
  await renderWithProviders(form(onSave));
  const price = screen.getByLabelText('Giá bán');
  expect(price.props.keyboardType).toBe('number-pad');
  expect(screen.queryByRole('button', { name: '1' })).toBeNull();
  expect(screen.queryByLabelText(/\d+ trên \d+ ảnh/)).toBeNull();
  expect(screen.queryByLabelText('Thêm ảnh góc khác')).toBeNull();
  await fireEvent.changeText(price, '15000');
  await fireEvent.press(screen.getByLabelText('Lưu vào kho và thêm vào giỏ'));
  expect(onSave).toHaveBeenCalledWith({ name: '', price: 15000 });
});

it('renders barcode scanning without a barcode text input', async () => {
  await renderWithProviders(form());
  expect(screen.getByLabelText('Quét mã vạch')).toBeOnTheScreen();
  expect(screen.queryByLabelText(/Mã vạch/)).toBeNull();
});
