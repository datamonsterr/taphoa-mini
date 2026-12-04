import { selectMode, useCaptureModeStore } from './modeStore';

describe('useCaptureModeStore', () => {
  afterEach(() => useCaptureModeStore.setState({ mode: 'many' }));

  it('starts in many-item mode and switches', () => {
    expect(selectMode(useCaptureModeStore.getInitialState())).toBe('many');
    useCaptureModeStore.getState().setMode('one');
    expect(selectMode(useCaptureModeStore.getState())).toBe('one');
  });
});
