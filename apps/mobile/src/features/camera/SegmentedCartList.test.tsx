import {
  fireEvent,
  render,
  screen,
  waitFor,
  within,
} from '@testing-library/react-native';
import type { ComponentProps } from 'react';
import { FlatList } from 'react-native';
import { GestureHandlerRootView } from 'react-native-gesture-handler';
import {
  fireGestureHandler,
  getByGestureTestId,
} from 'react-native-gesture-handler/jest-utils';

import { SegmentedCartList, type SegmentedCartItem } from './SegmentedCartList';
import {
  cameraSegmentPresentation,
  colorsForDetections,
} from './cameraSegmentation';
import type { Detection } from '@/lib/api/types';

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

type ListProps = ComponentProps<typeof SegmentedCartList>;

const options = { wrapper: GestureHandlerRootView };
afterEach(() => jest.restoreAllMocks());

async function setup(
  items: SegmentedCartItem[] = [item],
  props: Partial<ListProps> = {},
) {
  const edits = {
    onSwap: jest.fn(),
    onSetQty: jest.fn(),
    onRemove: jest.fn(),
    onRequestSwap: jest.fn(),
    onFeedbackEdit: jest.fn(),
  };
  const element = (overrides: Partial<ListProps>) => (
    <SegmentedCartList
      items={items}
      {...edits}
      listening
      {...props}
      {...overrides}
    />
  );
  const result = await render(element({}), options);
  return {
    ...edits,
    rerender: (overrides: Partial<ListProps>) =>
      result.rerender(element(overrides)),
  };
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
  await fireEvent.press(
    screen.getByRole('button', { name: 'Đổi sang Trà, 15.000đ' }),
  );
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

test('links numbered cart and pending rows and puts uncertain rows first in stable order', async () => {
  const uncertain = {
    ...item,
    productId: 'review',
    detectionId: 'review',
    name: 'Cà phê',
  };
  const last = {
    ...item,
    productId: 'water',
    detectionId: 'water',
    name: 'Nước',
  };
  const detections = [item, uncertain, last].map((line): Detection => ({
    id: line.detectionId,
    bbox: [0, 0, 1, 1],
    score: 1,
    match: line === uncertain ? 'ambiguous' : 'matched',
    candidates: [],
  }));
  const [firstColor, reviewColor] = colorsForDetections(detections);
  const pending = { id: 'missed', scanId: 'scan', alternatives: [tea] };
  await setup([item, uncertain, last], {
    presentation: cameraSegmentPresentation(
      { detections },
      [item, uncertain, last],
      [pending],
    ),
    pending: [pending],
    onHighlight: jest.fn(),
    onConfirm: jest.fn(),
  });

  const rows = screen.getAllByRole('button', {
    name: /^Chọn (ảnh Trà|Cà phê|Coca|Nước)/,
  });
  expect(rows.map((row) => row.props.accessibilityLabel)).toEqual([
    'Chọn ảnh Trà, cần kiểm tra',
    'Chọn Cà phê, cần kiểm tra',
    'Chọn Coca',
    'Chọn Nước',
  ]);
  const [pendingRow, reviewRow, matchedRow] = rows;
  expect(within(pendingRow!).getByText('4')).toBeVisible();
  expect(within(reviewRow!).getByText('2', { exact: true })).toBeVisible();
  expect(within(matchedRow!).getByText('1')).toBeVisible();
  expect(within(pendingRow!).getByText('Kiểm tra')).toBeVisible();
  expect(within(reviewRow!).getByText('Kiểm tra')).toBeVisible();
  expect(screen.getByTestId('segment-stripe-missed')).toHaveStyle({
    borderStyle: 'dashed',
  });
  expect(screen.getByTestId('segment-stripe-review')).toHaveStyle({
    borderColor: reviewColor,
    borderStyle: 'dashed',
  });
  expect(screen.getByTestId('segment-stripe-finding')).toHaveStyle({
    backgroundColor: firstColor,
    borderStyle: 'solid',
  });
  expect(
    screen.getByRole('button', { name: 'Đổi sang Trà, 15.000đ' }),
  ).toBeVisible();
  const primary = screen.getByRole('button', { name: 'Thêm Trà, 15.000đ' });
  expect(within(primary).getByTestId('line-photo').props.source).toEqual([
    expect.objectContaining({ uri: tea.imageUrl }),
  ]);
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

test('uses a fixed translucent viewport and scrolls to externally selected rows', async () => {
  const scroll = jest
    .spyOn(FlatList.prototype, 'scrollToIndex')
    .mockImplementation(() => {});
  const onHighlight = jest.fn();
  const second = {
    ...item,
    key: 'camera-row-2',
    productId: 'soda',
    name: 'Soda',
  };
  const { rerender } = await setup([item, second], {
    highlightedId: 'camera-row-2',
    onHighlight,
  });

  expect(screen.getByTestId('segmented-cart-list')).toHaveStyle({
    height: 220,
    backgroundColor: '#ffffffdc',
  });
  expect(
    screen.getByRole('button', { name: 'Chọn Soda', selected: true }),
  ).toBeOnTheScreen();
  expect(scroll).toHaveBeenLastCalledWith({
    index: 1,
    viewPosition: 0.5,
    animated: true,
  });
  expect(onHighlight).not.toHaveBeenCalled();

  await fireEvent.press(screen.getByRole('button', { name: 'Chọn Coca' }));
  expect(onHighlight).toHaveBeenCalledWith('cola:base');

  await rerender({ highlightedId: 'cola:base' });
  expect(
    screen.getByRole('button', { name: 'Chọn Coca', selected: true }),
  ).toBeOnTheScreen();
  expect(scroll).toHaveBeenLastCalledWith({
    index: 0,
    viewPosition: 0.5,
    animated: true,
  });

  scroll.mockClear();
  await rerender({ highlightedId: 'missing' });
  expect(
    screen.getByRole('button', { name: 'Chọn Coca', selected: false }),
  ).toBeOnTheScreen();
  expect(scroll).not.toHaveBeenCalled();
});

test('scrolls to an estimated offset and retries when the highlighted row is not measured', async () => {
  const scroll = jest
    .spyOn(FlatList.prototype, 'scrollToIndex')
    .mockImplementation(() => {});
  scroll.mockImplementationOnce(function (this: FlatList<unknown>, { index }) {
    this.props.onScrollToIndexFailed?.({
      index,
      averageItemLength: 60,
      highestMeasuredFrameIndex: 0,
    });
  });
  const offset = jest
    .spyOn(FlatList.prototype, 'scrollToOffset')
    .mockImplementation(() => {});
  await setup([item, { ...item, productId: 'second' }], {
    highlightedId: 'second:base',
  });

  expect(offset).toHaveBeenCalledWith({ offset: 60, animated: false });
  await waitFor(() => expect(scroll).toHaveBeenCalledTimes(2));
  expect(scroll).toHaveBeenLastCalledWith({
    index: 1,
    viewPosition: 0.5,
    animated: true,
  });
});

test('adds the suggested product directly and still offers alternative products', async () => {
  const juice = { id: 'juice', name: 'Nước ép', price: 20000 };
  const detection = {
    id: 'pending',
    scanId: 'scan',
    alternatives: [tea, juice],
  };
  const onConfirm = jest.fn();
  const onHighlight = jest.fn();
  await setup([], {
    pending: [detection],
    onConfirm,
    highlightedId: detection.id,
    onHighlight,
  });

  expect(screen.queryByText('Đang chờ sản phẩm…')).not.toBeOnTheScreen();
  expect(screen.getByText('Chọn sản phẩm để thêm')).toBeOnTheScreen();
  const row = screen.getByRole('button', {
    name: 'Chọn ảnh Trà, cần kiểm tra',
    selected: true,
  });
  await fireEvent.press(row);
  expect(onHighlight).toHaveBeenCalledWith(detection.id);

  await fireEvent.press(
    screen.getByRole('button', { name: 'Thêm Trà, 15.000đ' }),
  );
  await fireEvent.press(
    screen.getByRole('button', { name: 'Thêm Nước ép, 20.000đ' }),
  );
  expect(onConfirm.mock.calls).toEqual([
    [detection, tea],
    [detection, juice],
  ]);
});

test('requests the catalog for a pending detection with no product choices', async () => {
  const detection = { id: 'unknown', scanId: 'scan', alternatives: [] };
  const onRequestProduct = jest.fn();
  const onConfirm = jest.fn();
  await setup([], { pending: [detection], onRequestProduct, onConfirm });

  await fireEvent.press(screen.getByRole('button', { name: 'Chọn sản phẩm' }));
  expect(onRequestProduct).toHaveBeenCalledWith(detection);
  expect(onConfirm).not.toHaveBeenCalled();
});

test('reports a quantity wheel drag through the existing cart and feedback callbacks', async () => {
  const { onSetQty, onFeedbackEdit } = await setup();
  fireGestureHandler(getByGestureTestId('quantity-wheel:cola:base'), [
    { translationY: -12 },
    { translationY: -43 },
  ]);
  expect(onSetQty).toHaveBeenCalledWith(item, 4);
  expect(onFeedbackEdit).toHaveBeenCalledWith({
    type: 'qty_change',
    source: 'ui_list',
    scanId: 'scan',
    detectionId: 'finding',
    originalProductId: 'cola',
    quantity: 4,
  });
});

test('swap shortlist chips show thumbnail, name and price, plus a catalog search chip', async () => {
  const { onRequestSwap } = await setup();
  await fireEvent.press(screen.getByRole('button', { name: 'Đổi Coca' }));
  const chip = screen.getByTestId('swap-chip:cola:base:tea');
  expect(chip).toBeOnTheScreen();
  expect(screen.getByText('15.000đ')).toBeOnTheScreen();
  expect(screen.getAllByTestId('line-photo').length).toBeGreaterThan(1);
  await fireEvent.press(
    screen.getByRole('button', { name: 'Tìm sản phẩm khác' }),
  );
  expect(onRequestSwap).toHaveBeenCalledWith(item);
});

test('a pending row shows up to five thumbnail chips and a one-tap dismiss', async () => {
  const many = ['a', 'b', 'c', 'd', 'e', 'f'].map((id) => ({
    id,
    name: `SP ${id}`,
    price: 1000,
    imageUrl: `https://example.test/${id}.jpg`,
  }));
  const detection = { id: 'p', scanId: 'scan', alternatives: many };
  const onDismiss = jest.fn();
  const onConfirm = jest.fn();
  await setup([], { pending: [detection], onConfirm, onDismiss });
  expect(screen.queryByTestId('pending-chip:p:f')).toBeNull();
  await fireEvent.press(screen.getByTestId('pending-chip:p:e'));
  expect(onConfirm).toHaveBeenCalledWith(detection, many[4]);
  await fireEvent.press(screen.getByRole('button', { name: 'Bỏ qua SP a' }));
  expect(onDismiss).toHaveBeenCalledWith(detection);
});
