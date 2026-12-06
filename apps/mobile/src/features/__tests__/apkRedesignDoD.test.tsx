import {
  initialQuickEnroll,
  quickEnrollReducer,
  selectCanAdd,
  selectReferences,
} from '../camera/quickEnroll';

describe('APK redesign DoD', () => {
  it('DoD 2: enables inline enrollment after three accepted reference views', () => {
    const state = {
      active: true,
      shots: Array.from({ length: 3 }, (_, index) => ({
        id: `shot-${index}`,
        uri: `file:///shot-${index}.jpg`,
        width: 1080,
        height: 1440,
        imageId: `image-${index}`,
        cutoutImageId: `cutout-${index}`,
        bbox: [0, 0, 1, 1] as [number, number, number, number],
        points: [],
        status: 'accepted' as const,
      })),
    };
    expect(selectCanAdd(state)).toBe(true);
    expect(selectReferences(state)).toHaveLength(3);
    expect(initialQuickEnroll.shots).toHaveLength(0);
    expect(quickEnrollReducer(state, { type: 'discard' }).shots).toHaveLength(
      0,
    );
  });
});
