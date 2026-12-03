import { fireEvent, render, screen } from '@testing-library/react-native';

import { SegmentedCartList, type SegmentedCartItem } from './SegmentedCartList';
import { liveCameraEnabled } from './liveMode';

const tea = {
  id: 'tea',
  name: 'Trà',
  price: 15000,
  imageUrl: 'https://example.test/tea.jpg',
};
const item = {
  productId: 'cola',
  name: 'Coca',
  qty: 2,
  price: 12000,
  imageUrl: 'https://example.test/cola.jpg',
  cropUri: 'https://example.test/crop.jpg',
  detectionId: 'finding',
  scanId: 'scan',
  manual: false,
  alternatives: [tea],
};

async function setup(items: SegmentedCartItem[] = [item]) {
  const edits = {
    onSwap: jest.fn(),
    onSetQty: jest.fn(),
    onRemove: jest.fn(),
    onRequestSwap: jest.fn(),
    onFeedbackEdit: jest.fn(),
  };
  await render(<SegmentedCartList items={items} {...edits} listening />);
  return edits;
}

test('shows the segmented crop, product, quantity and line price', async () => {
  await setup();
  expect(screen.getByTestId('line-photo').props.source).toEqual([
    expect.objectContaining({ uri: item.cropUri }),
  ]);
  expect(screen.getByText('Coca')).toBeOnTheScreen();
  expect(screen.getByText('2')).toBeOnTheScreen();
  expect(screen.getByText('24.000đ')).toBeOnTheScreen();
});

test.each([
  { scanId: undefined, detectionId: undefined },
  { scanId: 'scan', detectionId: undefined },
  { scanId: undefined, detectionId: 'finding' },
])(
  'removes items without full scan context without emitting remove_fp',
  async (context) => {
    const manual = { ...item, ...context, manual: true };
    const { onRemove, onFeedbackEdit } = await setup([manual]);
    await fireEvent.press(screen.getByRole('button', { name: 'Xóa Coca' }));
    expect(onRemove).toHaveBeenCalledWith(manual);
    expect(onFeedbackEdit).not.toHaveBeenCalled();
  },
);

test('opens inline alternatives and emits scan context when an alternative is chosen', async () => {
  const { onSwap, onFeedbackEdit, onRequestSwap } = await setup();
  await fireEvent.press(screen.getByRole('button', { name: 'Đổi Coca' }));
  await fireEvent.press(screen.getByRole('button', { name: 'Trà' }));
  expect(onRequestSwap).not.toHaveBeenCalled();
  expect(onSwap).toHaveBeenCalledWith(item, tea);
  expect(onFeedbackEdit).toHaveBeenCalledWith({
    type: 'swap',
    source: 'ui_list',
    scanId: 'scan',
    detectionId: 'finding',
    originalProductId: 'cola',
    selectedProductId: 'tea',
  });
});

test('asks for catalog swap when the detection has no alternatives', async () => {
  const unambiguous = { ...item, alternatives: [] };
  const { onRequestSwap } = await setup([unambiguous]);
  await fireEvent.press(screen.getByRole('button', { name: 'Đổi Coca' }));
  expect(onRequestSwap).toHaveBeenCalledWith(unambiguous);
});

test('quantity and delete actions call the cart and emit feedback', async () => {
  const { onSetQty, onRemove, onFeedbackEdit } = await setup();
  await fireEvent.press(screen.getByRole('button', { name: 'Giảm Coca' }));
  await fireEvent.press(screen.getByRole('button', { name: 'Tăng Coca' }));
  await fireEvent.press(screen.getByRole('button', { name: 'Xóa Coca' }));
  expect(onSetQty.mock.calls).toEqual([
    [item, 1],
    [item, 3],
  ]);
  expect(onRemove).toHaveBeenCalledWith(item);
  expect(
    onFeedbackEdit.mock.calls.map(([event]) => [event.type, event.quantity]),
  ).toEqual([
    ['qty_change', 1],
    ['qty_change', 3],
    ['remove_fp', undefined],
  ]);
});

test('shows a compact listening state before the first product', async () => {
  await setup([]);
  expect(screen.getByText('Đang chờ sản phẩm…')).toBeOnTheScreen();
});

test('enables live mode through the build flag or explicit route parameter', () => {
  const env = process.env.EXPO_PUBLIC_LIVE_CAMERA;
  try {
    delete process.env.EXPO_PUBLIC_LIVE_CAMERA;
    expect(liveCameraEnabled()).toBe(false);
    expect(liveCameraEnabled('1')).toBe(true);
    process.env.EXPO_PUBLIC_LIVE_CAMERA = '1';
    expect(liveCameraEnabled('0')).toBe(true);
  } finally {
    if (env === undefined) delete process.env.EXPO_PUBLIC_LIVE_CAMERA;
    else process.env.EXPO_PUBLIC_LIVE_CAMERA = env;
  }
});
