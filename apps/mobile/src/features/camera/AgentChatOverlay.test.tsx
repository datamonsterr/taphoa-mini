import { fireEvent, render, screen } from '@testing-library/react-native';

import { AgentChatOverlay } from './AgentChatOverlay';

test('renders a reply without count controls and clears it when dismissed', async () => {
  const onSelectCount = jest.fn();
  const { rerender } = await render(
    <AgentChatOverlay
      message={{ kind: 'reply', text: 'Trà giá 5.000₫.', autoDismiss: true }}
      onSelectCount={onSelectCount}
    />,
  );
  expect(screen.getByText('Trà giá 5.000₫.')).toBeOnTheScreen();
  expect(screen.queryByRole('button')).toBeNull();
  await rerender(
    <AgentChatOverlay message={null} onSelectCount={onSelectCount} />,
  );
  expect(screen.queryByText('Trà giá 5.000₫.')).toBeNull();
});

test('offers Vietnamese quick count actions and indicates voice input', async () => {
  const onSelectCount = jest.fn();
  await render(
    <AgentChatOverlay
      message={{
        kind: 'ask_count',
        text: 'Có mấy sản phẩm?',
        autoDismiss: false,
      }}
      onSelectCount={onSelectCount}
    />,
  );
  expect(screen.getByText('Có mấy sản phẩm?')).toBeOnTheScreen();
  expect(screen.getByText('Hoặc nói số món qua mic.')).toBeOnTheScreen();
  expect(screen.getAllByRole('button')).toHaveLength(5);
  expect(screen.getByText('5+')).toBeOnTheScreen();
  await fireEvent.press(screen.getByRole('button', { name: '2 món' }));
  await fireEvent.press(screen.getByRole('button', { name: '5 món trở lên' }));
  expect(onSelectCount.mock.calls).toEqual([[2], [5]]);
});
