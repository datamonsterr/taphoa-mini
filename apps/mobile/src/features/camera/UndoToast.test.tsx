import { fireEvent, render, screen } from '@testing-library/react-native';

import { UndoToast } from './UndoToast';

test('shows the message and undoes on tap', async () => {
  const onUndo = jest.fn();
  await render(<UndoToast message="Đã xóa Coca" onUndo={onUndo} />);
  expect(screen.getByText('Đã xóa Coca')).toBeOnTheScreen();
  await fireEvent.press(screen.getByRole('button', { name: 'Hoàn tác' }));
  expect(onUndo).toHaveBeenCalled();
});
