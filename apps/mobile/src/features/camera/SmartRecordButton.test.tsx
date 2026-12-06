import { fireEvent, render, screen } from '@testing-library/react-native';
import * as Haptics from 'expo-haptics';

import { SmartRecordButton } from './SmartRecordButton';

function handlers() {
  return {
    onToggleLive: jest.fn(),
    onHoldStart: jest.fn(),
    onHoldEnd: jest.fn(),
  };
}

test('a single tap toggles live mode and the active label describes stopping', async () => {
  const props = handlers();
  const { rerender } = await render(
    <SmartRecordButton liveActive={false} {...props} />,
  );
  const ready = screen.getByRole('button', { name: 'Bắt đầu quét trực tiếp' });
  expect(ready.props.accessibilityHint).toMatch(/Giữ/);
  await fireEvent.press(ready);
  expect(props.onToggleLive).toHaveBeenCalledTimes(1);
  expect(Haptics.impactAsync).toHaveBeenCalled();
  expect(props.onHoldStart).not.toHaveBeenCalled();
  await rerender(<SmartRecordButton liveActive {...props} />);
  expect(
    screen.getByRole('button', { name: 'Dừng quét trực tiếp' }),
  ).toBeOnTheScreen();
});

test('a hold starts and ends voice or enrollment and suppresses the release tap', async () => {
  const props = handlers();
  await render(<SmartRecordButton liveActive={false} {...props} />);
  const button = screen.getByRole('button', { name: 'Bắt đầu quét trực tiếp' });
  await fireEvent(button, 'pressIn');
  await fireEvent(button, 'longPress');
  expect(props.onHoldStart).toHaveBeenCalledTimes(1);
  expect(screen.getByTestId('smart-record-holding')).toBeOnTheScreen();
  await fireEvent(button, 'pressOut');
  await fireEvent.press(button);
  expect(props.onHoldEnd).toHaveBeenCalledTimes(1);
  expect(props.onToggleLive).not.toHaveBeenCalled();
  await fireEvent(button, 'pressIn');
  await fireEvent.press(button);
  expect(props.onToggleLive).toHaveBeenCalledTimes(1);
});

test.each([{ disabled: true }, { busy: true }])(
  'does not accept taps or holds while %j',
  async (state) => {
    const props = handlers();
    await render(
      <SmartRecordButton liveActive={false} {...props} {...state} />,
    );
    const button = screen.getByRole('button', {
      name: 'Bắt đầu quét trực tiếp',
    });
    expect(button).toBeDisabled();
    expect(button.props.accessibilityState.busy).toBe(state.busy === true);
    await fireEvent.press(button);
    await fireEvent(button, 'longPress');
    expect(props.onToggleLive).not.toHaveBeenCalled();
    expect(props.onHoldStart).not.toHaveBeenCalled();
  },
);
