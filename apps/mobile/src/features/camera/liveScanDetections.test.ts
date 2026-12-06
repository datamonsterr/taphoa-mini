import { resolveLiveDetections } from './liveScanDetections';
import { candidate, detection, scan } from './testing';

test('does not bill an already counted product again after an interim count hides its box', () => {
  const cola = detection('cola', {
    candidates: [candidate('cola', 1000, 0.8)],
  });
  const tea = detection('tea', { candidates: [candidate('tea', 2000, 0.95)] });
  const scene = {
    scan: scan([cola, tea]),
    imageSize: { width: 1080, height: 1440 },
    visible: [cola, tea],
    previous: new Map([['cola', 1]]),
    added: new Map(),
    products: new Map(),
  };
  const selected = resolveLiveDetections(scene, [tea], true, 'Unknown');
  expect(selected.cart.map(({ productId }) => productId)).toEqual(['tea']);
  expect(selected.scene.visible).toEqual([tea]);

  const rescanned = resolveLiveDetections(
    {
      ...scene,
      scan: scan([cola]),
      previous: selected.counts,
    },
    [cola],
    true,
    'Unknown',
  );
  expect(rescanned.cart).toEqual([]);
});
