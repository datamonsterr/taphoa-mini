import {
  fireEvent,
  render,
  screen,
  within,
} from '@testing-library/react-native';
import { Platform, processColor } from 'react-native';

import {
  CameraSegmentationOverlay,
  type CameraSegmentationOverlayProps,
} from './CameraSegmentationOverlay';
import type { CameraPointSegmentation } from './cameraSegmentation';
import { colorForDetection, colorsForDetections } from './cameraSegmentation';

const viewSize = { width: 300, height: 400 };
const imageSize = { width: 1200, height: 800 };
const scan: CameraSegmentationOverlayProps['scan'] = {
  image: {
    id: 'scan-image',
    object_key: 'scan.jpg',
    content_type: 'image/jpeg',
    byte_size: 1,
    url: 'https://test.invalid/scan.jpg',
    url_expires_at: '',
  },
  detections: [
    {
      id: 'juice',
      bbox: [350, 120, 200, 320],
      score: 0.9,
      match: 'matched',
      crop_url: 'https://test.invalid/crop.jpg',
      candidates: [
        {
          name: 'Orange juice',
          product_id: 'juice',
          similarity: 0.95,
          price: 12000,
        },
      ],
    },
  ],
};

const segmentation: CameraPointSegmentation = {
  imageId: scan.image.id,
  point: { x: 685, y: 95 },
  bbox: [650, 70, 200, 250],
  score: 0.95,
  area: 40000,
  mask: { ...imageSize, png_base64: 'bWFzaw==' },
  cutout_image_id: 'cutout',
  timings: { encode: 1, decode: 2, total: 3 },
};

function overlay(props: Partial<CameraSegmentationOverlayProps> = {}) {
  return (
    <CameraSegmentationOverlay
      scan={scan}
      viewSize={viewSize}
      imageSize={imageSize}
      onTap={jest.fn()}
      {...props}
    />
  );
}

const target = () => screen.getByTestId('camera-segmentation-overlay');
const pressAt = (x: number, y: number, element = target()) =>
  fireEvent.press(element, { nativeEvent: { locationX: x, locationY: y } });

test('highlights and labels a detection, using captured dimensions for older scan responses', async () => {
  const onTap = jest.fn();
  await render(overlay({ selectedDetectionId: 'juice', onTap }));
  expect(screen.getByTestId('camera-segmentation-highlight')).toHaveStyle({
    borderWidth: 2,
  });
  expect(screen.getByText('1 · Orange juice · 12.000đ')).toBeVisible();
  const detection = screen.getByTestId('camera-segmentation-juice');
  expect(detection).toHaveStyle({ left: 25, top: 60, width: 100, height: 160 });

  await pressAt(30, 100);
  await pressAt(5, 40, detection);
  expect(onTap).toHaveBeenCalledTimes(2);
  expect(onTap).toHaveBeenLastCalledWith({
    detection: scan.detections[0],
    segmentation: false,
    point: { pixel: { x: 360, y: 200 }, normalized: { x: 0.3, y: 0.25 } },
  });

  await fireEvent.press(
    screen.getByRole('button', {
      name: '1 · Orange juice · 12.000đ',
      selected: true,
    }),
  );
  expect(onTap).toHaveBeenLastCalledWith(
    expect.objectContaining({ detection: scan.detections[0] }),
  );
});

test('shows colored labels, fills and outlines for selected and unselected segments', async () => {
  const juice = scan.detections[0]!;
  const tea = {
    ...juice,
    id: 'tea',
    bbox: [600, 140, 150, 240],
    match: 'ambiguous' as const,
    candidates: [
      { name: 'Trà', product_id: 'tea', similarity: 0.8, price: 15000 },
    ],
  };
  const detections = [juice, tea];
  const [juiceColor, teaColor] = colorsForDetections(detections);
  await render(
    overlay({ scan: { ...scan, detections }, selectedDetectionId: 'juice' }),
  );

  const solidName = '1 · Orange juice · 12.000đ';
  const dashedName = '? 2 · Trà · 15.000đ';
  const solid = screen.getByRole('button', { name: solidName, selected: true });
  const dashed = screen.getByRole('button', {
    name: dashedName,
    selected: false,
  });
  expect(within(solid).getByText(solidName)).toHaveStyle({
    backgroundColor: juiceColor,
  });
  expect(within(dashed).getByText(dashedName)).toHaveStyle({
    backgroundColor: teaColor,
  });
  expect(screen.getByTestId('camera-segmentation-highlight')).toHaveStyle({
    borderColor: juiceColor,
    borderWidth: 2,
    borderStyle: 'solid',
  });
  expect(
    within(dashed).getByTestId('camera-segmentation-outline-tea'),
  ).toHaveStyle({
    borderColor: teaColor,
    borderWidth: 1,
    borderStyle: 'dashed',
  });
  expect(screen.getByTestId('camera-segmentation-mask-juice')).toHaveStyle({
    backgroundColor: juiceColor,
  });
  expect(screen.getByTestId('camera-segmentation-mask-tea')).toHaveStyle({
    backgroundColor: teaColor,
  });
});

test('renders each detection mask with its deterministic tint and reduced opacity', async () => {
  const masked = {
    ...scan.detections[0]!,
    mask: { ...imageSize, png_base64: 'aW1hZ2U=' },
  };
  await render(overlay({ scan: { ...scan, detections: [masked] } }));
  const mask = screen.getByTestId('camera-segmentation-mask-juice');
  expect(mask.props.source[0].uri).toBe('data:image/png;base64,aW1hZ2U=');
  expect(mask).toHaveStyle({ opacity: 0.35 });
  expect(mask.props.tintColor).toBe(processColor(colorForDetection(masked)));
});

test('uses distinct mask colors for colliding product hashes within one scan', async () => {
  const detections = ['a', 'i', 'a'].map((productId, index) => ({
    ...scan.detections[0]!,
    id: `item-${index}`,
    mask: { ...imageSize, png_base64: 'aW1hZ2U=' },
    candidates: [
      { ...scan.detections[0]!.candidates[0]!, product_id: productId },
    ],
  }));
  await render(overlay({ scan: { ...scan, detections } }));
  const colors = detections.map(
    (detection) =>
      screen.getByTestId(`camera-segmentation-mask-${detection.id}`).props
        .tintColor,
  );
  expect(colors[0]).not.toBe(colors[1]);
  expect(colors[0]).toBe(colors[2]);
});

test('calls onDoubleTap for two quick taps on the same identified detection', async () => {
  jest.useFakeTimers();
  try {
    const onTap = jest.fn();
    const onDoubleTap = jest.fn();
    await render(overlay({ onTap, onDoubleTap }));
    const detection = screen.getByTestId('camera-segmentation-juice');
    await fireEvent.press(detection, {
      nativeEvent: { locationX: 10, locationY: 10 },
    });
    await fireEvent.press(detection, {
      nativeEvent: { locationX: 10, locationY: 10 },
    });
    expect(onDoubleTap).toHaveBeenCalledWith(scan.detections[0]);
    expect(onTap).toHaveBeenCalledTimes(1);
  } finally {
    jest.useRealTimers();
  }
});

test('renders the SAM alpha mask in image space and reports a tap on the result', async () => {
  const onTap = jest.fn();
  await render(overlay({ segmentation, onTap }));
  expect(screen.getByTestId('camera-segmentation-sam-mask')).toHaveStyle({
    left: -150,
    top: 0,
    width: 600,
    height: 400,
  });
  expect(screen.getByTestId('camera-segmentation-sam')).toHaveStyle({
    left: 175,
    top: 35,
    width: 100,
    height: 125,
  });
  expect(screen.getByTestId('camera-segmentation-sam-highlight')).toBeVisible();

  await pressAt(200, 105);
  expect(onTap).toHaveBeenLastCalledWith({
    detection: null,
    segmentation: true,
    point: {
      pixel: { x: 700, y: 210 },
      normalized: { x: 700 / 1200, y: 210 / 800 },
    },
  });
  await fireEvent.press(screen.getByTestId('camera-segmentation-sam'));
  expect(onTap).toHaveBeenLastCalledWith(
    expect.objectContaining({ detection: null, segmentation: true }),
  );
});

test('keeps the SAM mask while selecting an overlapping original detection', async () => {
  const juice = scan.detections[0];
  const smaller = { ...juice, id: 'small', bbox: [410, 160, 70, 80] };
  const onTap = jest.fn();
  const props = {
    scan: { ...scan, detections: [smaller, juice] },
    segmentation: {
      ...segmentation,
      bbox: [400, 150, 150, 240],
      point: { x: 450, y: 200 },
    },
    segmentationLabel: 'Picked drink',
    onTap,
  };
  const { rerender } = await render(
    overlay({ ...props, selectedDetectionId: juice.id }),
  );
  expect(screen.getByTestId('camera-segmentation-highlight')).toBeVisible();
  expect(screen.getByTestId('camera-segmentation-sam-mask')).toBeVisible();
  expect(screen.queryByTestId('camera-segmentation-sam-highlight')).toBeNull();
  await pressAt(75, 100);
  expect(onTap).toHaveBeenLastCalledWith(
    expect.objectContaining({ detection: juice, segmentation: true }),
  );
  await fireEvent.press(screen.getByTestId('camera-segmentation-small'));
  expect(onTap).toHaveBeenLastCalledWith(
    expect.objectContaining({ detection: smaller, segmentation: true }),
  );

  await rerender(overlay({ ...props, segmentationSelected: true }));
  expect(
    screen.getByRole('button', { name: 'Picked drink', selected: true }),
  ).toBeVisible();
  expect(screen.getByText('Picked drink')).toBeVisible();
  expect(screen.queryByTestId('camera-segmentation-highlight')).toBeNull();
});

test('ignores stale results, the contain letterbox, and touches while disabled', async () => {
  const onTap = jest.fn();
  const props = {
    onTap,
    fit: 'contain' as const,
    segmentation: { ...segmentation, imageId: 'previous-image' },
  };
  const { rerender } = await render(overlay(props));
  expect(screen.queryByTestId('camera-segmentation-sam')).toBeNull();
  expect(screen.queryByTestId('camera-segmentation-sam-mask')).toBeNull();
  await pressAt(100, 95);
  expect(onTap).not.toHaveBeenCalled();

  await pressAt(190, 130);
  expect(onTap).toHaveBeenLastCalledWith(
    expect.objectContaining({ detection: null, segmentation: false }),
  );
  await rerender(overlay({ ...props, disabled: true }));
  expect(screen.queryByTestId('camera-segmentation-overlay')).toBeNull();
  await fireEvent.press(screen.getByTestId('camera-segmentation-juice'));
  expect(onTap).toHaveBeenCalledTimes(1);
});

test('resolves browser click coordinates relative to the press target', async () => {
  const platform = jest.replaceProperty(Platform, 'OS', 'web');
  try {
    const onTap = jest.fn();
    await render(overlay({ onTap }));
    await fireEvent.press(target(), {
      nativeEvent: { clientX: 50, clientY: 130, detail: 1 },
      currentTarget: { getBoundingClientRect: () => ({ left: 20, top: 30 }) },
    });
    expect(onTap).toHaveBeenLastCalledWith(
      expect.objectContaining({ detection: scan.detections[0] }),
    );
  } finally {
    platform.restore();
  }
});

test('the highlighted box has a one-tap dismiss button', async () => {
  const onDismiss = jest.fn();
  await render(
    overlay({
      selectedDetectionId: 'juice',
      onDismiss,
      getLabel: () => 'Nước cam',
    }),
  );
  await fireEvent.press(screen.getByRole('button', { name: 'Bỏ Nước cam' }));
  expect(onDismiss).toHaveBeenCalledWith(scan.detections[0]);
});

test('no dismiss button on an unselected box', async () => {
  await render(overlay({ onDismiss: jest.fn() }));
  expect(screen.queryByTestId('camera-segmentation-dismiss-juice')).toBeNull();
});

test('clamps the dismiss button and highlighted label below topInset for top-edge detections', async () => {
  await render(
    overlay({
      scan: {
        ...scan,
        detections: [{ ...scan.detections[0]!, bbox: [0, 0, 1200, 800] }],
      },
      selectedDetectionId: 'juice',
      topInset: 24,
      onDismiss: jest.fn(),
    }),
  );
  expect(screen.getByTestId('camera-segmentation-dismiss-juice')).toHaveStyle({
    top: 24,
  });
  expect(screen.getByText('1 · Orange juice · 12.000đ')).toHaveStyle({
    top: 24,
  });
});
