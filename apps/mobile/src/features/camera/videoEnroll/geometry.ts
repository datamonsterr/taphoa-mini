export type Box = { x: number; y: number; width: number; height: number };
export type Point = { x: number; y: number };

export type DetectedObject = { trackingId: number | null; box: Box };

export function boxCenter(box: Box): Point {
  'worklet';
  return { x: box.x + box.width / 2, y: box.y + box.height / 2 };
}

export function intersectionOverUnion(a: Box, b: Box): number {
  'worklet';
  const overlap =
    Math.max(0, Math.min(a.x + a.width, b.x + b.width) - Math.max(a.x, b.x)) *
    Math.max(0, Math.min(a.y + a.height, b.y + b.height) - Math.max(a.y, b.y));
  const union = a.width * a.height + b.width * b.height - overlap;
  return union > 0 ? Math.min(1, overlap / union) : 0;
}

/** A hit on overlapping boxes goes to the nearest centre. */
export function selectBoxAtPoint<T extends DetectedObject>(
  objects: readonly T[],
  point: Point,
): T | null {
  let selected: T | null = null;
  let nearest = Infinity;
  for (const object of objects) {
    const { box } = object;
    if (
      point.x < box.x ||
      point.x > box.x + box.width ||
      point.y < box.y ||
      point.y > box.y + box.height
    )
      continue;
    const center = boxCenter(box);
    const distance = (point.x - center.x) ** 2 + (point.y - center.y) ** 2;
    if (distance < nearest) {
      nearest = distance;
      selected = object;
    }
  }
  return selected;
}

/** Inputs are already in upright on-screen coordinates, including any preview crop. */
export function isScreenBox({ x, y, width, height }: Box): boolean {
  return (
    x >= 0 &&
    y >= 0 &&
    width > 0 &&
    height > 0 &&
    x + width <= 1 + Number.EPSILON &&
    y + height <= 1 + Number.EPSILON
  );
}
