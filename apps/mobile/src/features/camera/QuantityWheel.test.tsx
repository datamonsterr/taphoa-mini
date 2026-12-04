import { act, fireEvent, render, screen } from '@testing-library/react-native';
import { useState } from 'react';
import { GestureHandlerRootView, State } from 'react-native-gesture-handler';
import {
  fireGestureHandler,
  getByGestureTestId,
} from 'react-native-gesture-handler/jest-utils';

import { QuantityWheel } from './QuantityWheel';

async function setup(quantity: number) {
  const onChange = jest.fn();
  function Example() {
    const [value, setValue] = useState(quantity);
    return (
      <QuantityWheel
        name="Coca"
        quantity={value}
        onChange={(next) => {
          setValue(next);
          onChange(next);
        }}
        testID="quantity-wheel"
      />
    );
  }
  await render(<Example />, { wrapper: GestureHandlerRootView });
  return onChange;
}

test('offers accessible buttons and prevents decrements at one', async () => {
  const onChange = await setup(1);
  const decrease = screen.getByRole('button', { name: 'Giảm Coca' });
  const increase = screen.getByRole('button', { name: 'Tăng Coca' });
  expect(decrease).toBeDisabled();
  await fireEvent.press(decrease);
  expect(onChange).not.toHaveBeenCalled();

  await fireEvent.press(increase);
  expect(onChange).toHaveBeenLastCalledWith(2);
  expect(decrease).toBeEnabled();
  await fireEvent.press(decrease);
  expect(onChange).toHaveBeenLastCalledWith(1);
});

test('exposes the quantity and increment and decrement accessibility actions', async () => {
  const onChange = await setup(2);
  const value = screen.getByRole('adjustable', { name: 'Số lượng Coca' });
  expect(value).toHaveAccessibilityValue({ min: 1, now: 2, text: '2' });
  await fireEvent(value, 'accessibilityAction', {
    nativeEvent: { actionName: 'increment' },
  });
  expect(value).toHaveAccessibilityValue({ min: 1, now: 3, text: '3' });
  await fireEvent(value, 'accessibilityAction', {
    nativeEvent: { actionName: 'decrement' },
  });
  expect(onChange.mock.calls).toEqual([[3], [2]]);
});

test('drags up to increase, down to decrease, and stops at one', async () => {
  const onChange = await setup(2);
  const drag = (translationY: number) =>
    act(() => {
      fireGestureHandler(getByGestureTestId('quantity-wheel'), [
        { translationY: 12 * Math.sign(translationY) },
        { translationY },
      ]);
    });

  await drag(-41);
  expect(onChange).toHaveBeenLastCalledWith(4);
  await drag(21);
  expect(onChange).toHaveBeenLastCalledWith(3);
  await drag(100);
  expect(onChange).toHaveBeenLastCalledWith(1);
  await drag(100);
  expect(onChange).toHaveBeenCalledTimes(3);
});

test('ignores drags below the step threshold and canceled drags', async () => {
  const onChange = await setup(2);
  const gesture = getByGestureTestId('quantity-wheel');
  fireGestureHandler(gesture, [{ translationY: -12 }]);
  fireGestureHandler(gesture, [
    { state: State.BEGAN },
    { state: State.ACTIVE, translationY: -30 },
    { state: State.CANCELLED, translationY: -60 },
  ]);
  expect(onChange).not.toHaveBeenCalled();
});
