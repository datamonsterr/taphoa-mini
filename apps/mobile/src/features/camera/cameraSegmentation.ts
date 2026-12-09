import { segmentPoints } from '@/lib/api/images';
import type {
  Detection,
  Scan,
  SegmentPointsRequest,
  SegmentPointsResponse,
} from '@/lib/api/types';
import { fitImage, type Fit, type Rect, type Size } from '@/lib/bbox';
import type { CartLine } from '@/stores/cart';

import { detectionColors, scanDetectionColors } from '@/theme';

type Point = { x: number; y: number };
type ScanImage = Pick<Scan['image'], 'id' | 'width' | 'height'>;

function detectionIdentity(detection: Detection): string {
  return detection.match === 'matched'
    ? detection.candidates[0]?.product_id || detection.id
    : detection.id;
}

/** Stable high-contrast color for every instance of a product (or unmatched detection). */
export function colorForDetection(detection: Detection): string {
  const identity = detectionIdentity(detection);
  let hash = 0;
  for (let index = 0; index < identity.length; index += 1)
    hash = (Math.imul(hash, 31) + identity.charCodeAt(index)) | 0;
  return detectionColors[(hash >>> 0) % detectionColors.length]!;
}

/** Assign stable, collision-free colors to distinct identities within one scan (up to 12). */
export function colorsForDetections(detections: Detection[]): string[] {
  const colorsByIdentity = new Map<string, string>();
  return detections.map((detection) => {
    const identity = detectionIdentity(detection);
    let color = colorsByIdentity.get(identity);
    if (!color) {
      color =
        scanDetectionColors[
          colorsByIdentity.size % scanDetectionColors.length
        ]!;
      colorsByIdentity.set(identity, color);
    }
    return color;
  });
}

export type CameraSegmentPresentation = {
  color: string;
  index: number;
  uncertain: boolean;
};

export function cameraSegmentPresentation(
  scan: Pick<Scan, 'detections'> | undefined,
  items: readonly Pick<CartLine, 'detectionId'>[] = [],
  pending: readonly { id: string }[] = [],
  resolvedIds?: ReadonlySet<string>,
): ReadonlyMap<string, CameraSegmentPresentation> {
  const detections = scan?.detections ?? [];
  const colors = colorsForDetections(detections);
  const pendingIds = new Set(pending.map(({ id }) => id));
  const presentation = new Map(
    detections.map(({ id, match }, index) => [
      id,
      {
        color: colors[index]!,
        index: index + 1,
        uncertain:
          !resolvedIds?.has(id) && (match !== 'matched' || pendingIds.has(id)),
      },
    ]),
  );
  let nextColor = new Set(colors).size;
  for (const id of [
    ...items.map(({ detectionId }) => detectionId),
    ...pendingIds,
  ]) {
    if (id === undefined || presentation.has(id)) continue;
    presentation.set(id, {
      color: scanDetectionColors[nextColor++ % scanDetectionColors.length]!,
      index: presentation.size + 1,
      uncertain: !resolvedIds?.has(id) && pendingIds.has(id),
    });
  }
  return presentation;
}

export type CameraSegmentationPoint = {
  /** Original, unmirrored scan image coordinates (origin at the top left). */
  pixel: Point;
  normalized: Point;
};

export type CameraPointSegmentation = SegmentPointsResponse & {
  imageId: string;
  point: Point;
};

function hasImageSize(size?: Partial<Size>): size is Size {
  return (
    size?.width !== undefined &&
    size.height !== undefined &&
    Number.isSafeInteger(size.width) &&
    size.width > 0 &&
    Number.isSafeInteger(size.height) &&
    size.height > 0
  );
}

/** Use server dimensions as a pair or fall back to the photo used for this scan. */
export function cameraScanImageSize(
  image: ScanImage,
  photoSize?: Size,
): Size | null {
  if (hasImageSize(image)) return { width: image.width, height: image.height };
  return hasImageSize(photoSize) ? photoSize : null;
}

function isInsideImage({ x, y }: Point, { width, height }: Size) {
  return x >= 0 && y >= 0 && x < width && y < height;
}

/** Share the centered image transform between the boxes, mask, and taps. */
export function cameraSegmentationGeometry(
  image: Size,
  view: Size,
  fit: Fit,
  mirrored = false,
) {
  const imageRect = fitImage(image, view, fit);
  if (!imageRect) return null;
  const { x: left, y: top, scale } = imageRect;

  return {
    imageRect,
    pointAt({ x, y }: Point): CameraSegmentationPoint | null {
      if (!isInsideImage({ x, y }, view)) return null;
      const imageX = (x - left) / scale;
      const imageY = (y - top) / scale;
      if (!isInsideImage({ x: imageX, y: imageY }, image)) return null;
      // Reflect continuous image coordinates; the far edge still belongs to the last pixel.
      const pixel = {
        x: mirrored
          ? Math.min(
              image.width - Number.EPSILON * image.width,
              image.width - imageX,
            )
          : imageX,
        y: imageY,
      };
      return {
        pixel,
        normalized: { x: pixel.x / image.width, y: pixel.y / image.height },
      };
    },
    boxAt(bbox: readonly number[]): Rect | null {
      const box = imageBox(bbox);
      if (!box) return null;
      const x = Math.max(0, box.x);
      const y = Math.max(0, box.y);
      const width = Math.min(image.width, box.x + box.width) - x;
      const height = Math.min(image.height, box.y + box.height) - y;
      if (width <= 0 || height <= 0) return null;
      const rect = {
        x: left + (mirrored ? image.width - x - width : x) * scale,
        y: top + y * scale,
        width: width * scale,
        height: height * scale,
      };
      return rect.x < view.width &&
        rect.y < view.height &&
        rect.x + rect.width > 0 &&
        rect.y + rect.height > 0
        ? rect
        : null;
    },
  };
}

function imageBox(bbox: readonly number[]): Rect | null {
  if (!Array.isArray(bbox) || bbox.length !== 4) return null;
  const [x, y, width, height] = bbox;
  return [x, y, width, height, x + width, y + height].every(Number.isFinite) &&
    width > 0 &&
    height > 0
    ? { x, y, width, height }
    : null;
}

function containsPoint(box: Rect, point: Point) {
  return isInsideImage({ x: point.x - box.x, y: point.y - box.y }, box);
}

export function cameraBoxContains(bbox: readonly number[], point: Point) {
  const box = imageBox(bbox);
  return !!box && containsPoint(box, point);
}

/** Prefer the smallest containing detection when scan boxes overlap. */
export function cameraDetectionAt(
  detections: readonly Detection[],
  point: Point,
) {
  let hit: Detection | null = null;
  let hitArea = Infinity;
  for (const detection of detections) {
    const box = imageBox(detection.bbox);
    if (!box) continue;
    const area = box.width * box.height;
    if (area < hitArea && containsPoint(box, point)) {
      hit = detection;
      hitArea = area;
    }
  }
  return hit;
}

export function buildCameraSegmentPointsRequest(
  image: ScanImage,
  pixel: Point,
  photoSize?: Size,
): SegmentPointsRequest | null {
  const size = cameraScanImageSize(image, photoSize);
  if (!image.id.trim() || !size || !isInsideImage(pixel, size)) return null;
  return {
    image_id: image.id,
    points: [{ x: Math.floor(pixel.x), y: Math.floor(pixel.y), label: 1 }],
  };
}

export async function requestCameraSegmentation(
  image: ScanImage,
  pixel: Point,
  signal?: AbortSignal,
  photoSize?: Size,
): Promise<CameraPointSegmentation | null> {
  const body = buildCameraSegmentPointsRequest(image, pixel, photoSize);
  if (!body) return null;
  signal?.throwIfAborted();
  const result = await segmentPoints(body, signal);
  signal?.throwIfAborted();
  const { x, y } = body.points[0];
  return { ...result, imageId: body.image_id, point: { x, y } };
}
