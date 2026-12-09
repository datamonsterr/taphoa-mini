import { setApiTransport } from '@/lib/api/client';
import type { Detection, SegmentPointsResponse } from '@/lib/api/types';

import {
  buildCameraSegmentPointsRequest,
  colorForDetection,
  colorsForDetections,
  cameraDetectionAt,
  cameraScanImageSize,
  cameraSegmentationGeometry,
  cameraSegmentPresentation,
  requestCameraSegmentation,
} from './cameraSegmentation';

test('assigns stable palette colors by product identity', () => {
  const first: Detection = {
    id: 'a',
    bbox: [0, 0, 1, 1],
    score: 1,
    match: 'matched',
    candidates: [{ product_id: 'p1', name: 'One', similarity: 1, price: 1 }],
  };
  const same: Detection = { ...first, id: 'b' };
  const other: Detection = {
    ...first,
    candidates: [{ ...first.candidates[0]!, product_id: 'p2' }],
  };
  expect(colorForDetection(first)).toBe(colorForDetection(same));
  expect(colorForDetection(first)).not.toBe(colorForDetection(other));
});

test('assigns distinct per-scan colors to colliding product hashes', () => {
  const detection = (id: string, productId: string): Detection => ({
    id,
    bbox: [0, 0, 1, 1],
    score: 1,
    match: 'matched',
    candidates: [
      { product_id: productId, name: productId, similarity: 1, price: 1 },
    ],
  });
  const [a, i, repeatedA] = colorsForDetections([
    detection('a1', 'a'),
    detection('i', 'i'),
    detection('a2', 'a'),
  ]);
  expect(a).not.toBe(i);
  expect(a).toBe(repeatedA);
});

const image = { id: 'scan-image', width: 1200, height: 800 };
const view = { width: 300, height: 400 };

test('links detections and cart rows without renumbering for pending-first display', () => {
  const scan = {
    detections: (['matched', 'ambiguous', 'unknown', 'matched'] as const).map(
      (match, index): Detection => ({
        id: `detection-${index}`,
        bbox: [0, 0, 1, 1],
        score: 1,
        match,
        candidates: [],
      }),
    ),
  };
  const cart = [{ detectionId: 'detection-2' }, { detectionId: 'detection-0' }];
  const pending = [{ id: 'detection-3' }, { id: 'point-prompt' }];
  const presentation = cameraSegmentPresentation(scan, cart, pending);
  const colors = colorsForDetections(scan.detections);

  expect(scan.detections.map(({ id }) => presentation.get(id))).toEqual([
    { color: colors[0], index: 1, uncertain: false },
    { color: colors[1], index: 2, uncertain: true },
    { color: colors[2], index: 3, uncertain: true },
    { color: colors[3], index: 4, uncertain: true },
  ]);
  expect(presentation.get('point-prompt')).toEqual({
    color: expect.any(String),
    index: 5,
    uncertain: true,
  });
  expect(colors).not.toContain(presentation.get('point-prompt')?.color);
  expect(
    cameraSegmentPresentation(
      scan,
      [...cart, { detectionId: 'point-prompt' }],
      [],
    ).get('point-prompt'),
  ).toEqual({
    ...presentation.get('point-prompt'),
    uncertain: false,
  });
});

test('seller resolution clears uncertainty without changing a detection’s color or index', () => {
  const scan = {
    detections: ['resolved', 'in-review'].map((id): Detection => ({
      id,
      bbox: [0, 0, 1, 1],
      score: 1,
      match: 'ambiguous',
      candidates: [],
    })),
  };
  const cart = [{ detectionId: 'resolved' }];
  const pending = [{ id: 'in-review' }];
  const before = cameraSegmentPresentation(scan, cart, pending);
  const after = cameraSegmentPresentation(
    scan,
    cart,
    pending,
    new Set(['resolved']),
  );

  expect(before.get('resolved')?.uncertain).toBe(true);
  expect(after.get('resolved')).toEqual({
    ...before.get('resolved'),
    uncertain: false,
  });
  expect(after.get('in-review')).toEqual(before.get('in-review'));
});

test('projects cover bounds and inverts a tap through the centered crop', () => {
  const geometry = cameraSegmentationGeometry(image, view, 'cover')!;
  expect(geometry.imageRect).toMatchObject({
    x: -150,
    y: 0,
    width: 600,
    height: 400,
  });
  expect(geometry.boxAt([250, 100, 200, 240])).toEqual({
    x: -25,
    y: 50,
    width: 100,
    height: 120,
  });
  expect(geometry.pointAt({ x: 30, y: 100 })).toEqual({
    pixel: { x: 360, y: 200 },
    normalized: { x: 0.3, y: 0.25 },
  });
  expect(geometry.boxAt([0, 100, 200, 100])).toBeNull();
});

test('projects mirrored boxes and retains unmirrored pixel and normalized coordinates', () => {
  const geometry = cameraSegmentationGeometry(image, view, 'cover', true)!;
  expect(geometry.boxAt([350, 100, 200, 240])).toEqual({
    x: 175,
    y: 50,
    width: 100,
    height: 120,
  });
  expect(geometry.pointAt({ x: 210, y: 100 })).toEqual({
    pixel: { x: 480, y: 200 },
    normalized: { x: 0.4, y: 0.25 },
  });
  const wholeImage = cameraSegmentationGeometry(image, image, 'contain', true)!;
  const left = wholeImage.pointAt({ x: 0, y: 0 })!;
  expect(buildCameraSegmentPointsRequest(image, left.pixel)?.points[0].x).toBe(
    1199,
  );
});

test('ignores contain letterboxing, unsafe coordinates, and invalid layouts', () => {
  const geometry = cameraSegmentationGeometry(image, view, 'contain')!;
  expect(geometry.imageRect).toMatchObject({
    x: 0,
    y: 100,
    width: 300,
    height: 200,
  });
  expect(geometry.pointAt({ x: 150, y: 200 })?.pixel).toEqual({
    x: 600,
    y: 400,
  });
  expect(geometry.pointAt({ x: 150, y: 99 })).toBeNull();
  expect(geometry.pointAt({ x: 150, y: 300 })).toBeNull();
  expect(geometry.pointAt({ x: -1, y: 200 })).toBeNull();
  expect(geometry.pointAt({ x: 300, y: 200 })).toBeNull();
  expect(geometry.pointAt({ x: NaN, y: 200 })).toBeNull();
  expect(geometry.boxAt([1200, 100, 200, 100])).toBeNull();
  expect(geometry.boxAt([10, 20, Infinity, 5])).toBeNull();
  expect(
    cameraSegmentationGeometry(image, { ...view, width: 0 }, 'cover'),
  ).toBeNull();
  expect(
    cameraSegmentationGeometry(image, { ...view, height: Infinity }, 'cover'),
  ).toBeNull();
});

test('chooses the smallest overlapping detection and preserves its crop metadata', () => {
  const large: Detection = {
    id: 'large',
    bbox: [10, 10, 800, 600],
    score: 1,
    match: 'unknown',
    candidates: [],
  };
  const small = {
    ...large,
    id: 'small',
    bbox: [200, 100, 200, 200],
    crop_url: 'crop.jpg',
  };
  const malformed = { ...small, id: 'malformed', bbox: [200, 100, 200] };
  expect(cameraDetectionAt([large, malformed, small], { x: 300, y: 125 })).toBe(
    small,
  );
  expect(cameraDetectionAt([large, small], { x: 400, y: 125 })).toBe(large);
  expect(cameraDetectionAt([large, small], { x: 5, y: 125 })).toBeNull();
});

test('uses captured dimensions only when the scan fails to provide a valid pair', () => {
  const photo = { width: 600, height: 480 };
  expect(cameraScanImageSize(image, photo)).toEqual({
    width: 1200,
    height: 800,
  });
  expect(cameraScanImageSize({ id: 'image', width: 1100 }, photo)).toEqual(
    photo,
  );
  expect(cameraScanImageSize({ id: 'image' }, photo)).toEqual(photo);
  expect(
    cameraScanImageSize({ id: 'image', width: 0, height: 800 }),
  ).toBeNull();
  expect(
    buildCameraSegmentPointsRequest(
      { id: 'image' },
      { x: 599.9, y: 479.9 },
      photo,
    ),
  ).toEqual({
    image_id: 'image',
    points: [{ x: 599, y: 479, label: 1 }],
  });
  expect(
    buildCameraSegmentPointsRequest(image, { x: 900, y: 720 }, photo),
  ).not.toBeNull();
});

test('rejects missing image metadata or coordinates outside the original photo', () => {
  for (const point of [
    { x: 1200, y: 20 },
    { x: 250, y: 800 },
    { x: -0.1, y: 0 },
    { x: 0, y: Infinity },
  ]) {
    expect(buildCameraSegmentPointsRequest(image, point)).toBeNull();
  }
  expect(
    buildCameraSegmentPointsRequest({ id: ' ' }, { x: 10, y: 20 }, image),
  ).toBeNull();
  expect(
    buildCameraSegmentPointsRequest({ id: 'image' }, { x: 10, y: 20 }),
  ).toBeNull();
});

const response: SegmentPointsResponse = {
  bbox: [200, 100, 300, 240],
  score: 0.91,
  area: 64000,
  mask: { width: 1200, height: 800, png_base64: 'mask' },
  cutout_image_id: 'cutout',
  timings: { encode: 12, decode: 3, total: 19 },
};

const json = (body: unknown, status = 200) =>
  new Response(JSON.stringify(body), {
    status,
    headers: { 'content-type': 'application/json' },
  });

test('posts one foreground pixel on the scan image and returns all SAM metadata', async () => {
  const requests: { path: string; method: string; body: unknown }[] = [];
  setApiTransport(async (input) => {
    const request = input as Request;
    requests.push({
      path: new URL(request.url).pathname,
      method: request.method,
      body: await request.json(),
    });
    return json(response);
  });

  await expect(
    requestCameraSegmentation(
      { id: image.id },
      { x: 360.8, y: 200.3 },
      undefined,
      image,
    ),
  ).resolves.toEqual({
    ...response,
    imageId: 'scan-image',
    point: { x: 360, y: 200 },
  });
  expect(requests).toEqual([
    {
      path: '/v1/segment/points',
      method: 'POST',
      body: { image_id: 'scan-image', points: [{ x: 360, y: 200, label: 1 }] },
    },
  ]);
});

test('makes no request for invalid or already-cancelled taps, and preserves HTTP 403', async () => {
  const transport = jest.fn(async () => json({ error: 'forbidden' }, 403));
  setApiTransport(transport);
  const point = { x: 20, y: 30 };
  const controller = new AbortController();
  controller.abort();

  await expect(
    requestCameraSegmentation(image, { x: -1, y: 30 }),
  ).resolves.toBeNull();
  await expect(
    requestCameraSegmentation(image, point, controller.signal),
  ).rejects.toMatchObject({ name: 'AbortError' });
  expect(transport).not.toHaveBeenCalled();
  await expect(requestCameraSegmentation(image, point)).rejects.toMatchObject({
    status: 403,
  });
  expect(transport).toHaveBeenCalledTimes(1);
});

test('discards a late response after the screen cancels a SAM request', async () => {
  const controller = new AbortController();
  setApiTransport(async () => {
    controller.abort();
    return json(response);
  });
  await expect(
    requestCameraSegmentation(image, { x: 20, y: 30 }, controller.signal),
  ).rejects.toMatchObject({ name: 'AbortError' });
});
