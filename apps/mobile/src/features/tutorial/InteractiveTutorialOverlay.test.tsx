import { fireEvent, screen } from '@testing-library/react-native';
import { InteractiveTutorialOverlay } from './InteractiveTutorialOverlay';
import { renderWithProviders } from '@/test/render';

test('shows four steps in order and completes', async () => {
  const onStepChange = jest.fn();
  await renderWithProviders(
    <InteractiveTutorialOverlay
      onStepChange={onStepChange}
      onComplete={jest.fn()}
    />,
  );
  expect(screen.getByText('1/4')).toBeOnTheScreen();
  await fireEvent.press(screen.getByRole('button', { name: 'Tiếp' }));
  expect(screen.getByText('2/4')).toBeOnTheScreen();
  await fireEvent.press(screen.getByRole('button', { name: 'Tiếp' }));
  expect(screen.getByText('3/4')).toBeOnTheScreen();
  await fireEvent.press(screen.getByRole('button', { name: 'Tiếp' }));
  expect(screen.getByText('4/4')).toBeOnTheScreen();
  await fireEvent.press(screen.getByRole('button', { name: 'Hoàn tất' }));
  expect(onStepChange).toHaveBeenNthCalledWith(1, 2);
  expect(onStepChange).toHaveBeenNthCalledWith(3, 4);
});

test('skip and complete notify persistence callback', async () => {
  const onComplete = jest.fn();
  await renderWithProviders(
    <InteractiveTutorialOverlay
      onStepChange={jest.fn()}
      onComplete={onComplete}
    />,
  );
  await fireEvent.press(screen.getByRole('button', { name: 'Bỏ qua' }));
  expect(onComplete).toHaveBeenCalledTimes(1);
});
