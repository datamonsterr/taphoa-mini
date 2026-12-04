import { uploadPartsAsBlobs } from '@/features/camera/testing';
import * as images from '@/lib/api/images';
import * as ledger from '@/lib/api/ledger';
import type { Scan } from '@/lib/api/types';
import { formatVnd } from '@/lib/format';
import { useCartStore } from '@/stores/cart';
import { setMockScenario } from '@/test/mock';
import { fireEvent, renderApp, screen, waitFor } from '@/test/router';

const shoot = async () =>
  fireEvent.press(await screen.findByRole('button', { name: 'Chụp để quét' }));

beforeEach(uploadPartsAsBlobs);
afterEach(() => jest.restoreAllMocks());

it('scans several products, removes one from the dock and pays for the rest', async () => {
  setMockScenario('multi');
  const create = jest.spyOn(images, 'createScan');
  await renderApp('/');
  await shoot();
  await fireEvent.press(await screen.findByRole('button', { name: '3 món' }));
  await waitFor(() => expect(useCartStore.getState().lines).toHaveLength(3));
  const scan: Scan = await create.mock.results[0]!.value;
  expect(scan).toMatchObject({
    mode: 'multi',
    image: { width: 1080, height: 1440 },
  });
  const candidates = scan.detections.map((d) => d.candidates[0]!);
  await fireEvent.press(
    screen.getByRole('button', { name: `Xóa ${candidates[1]!.name}` }),
  );

  const kept = [candidates[0]!, candidates[2]!];
  expect(useCartStore.getState().lines.map((line) => line.productId)).toEqual(
    kept.map(({ product_id }) => product_id),
  );
  const total = kept.reduce((sum, { price }) => sum + price, 0);
  expect(screen.getByTestId('camera-view')).toBeOnTheScreen();
  await fireEvent.press(
    screen.getByRole('button', {
      name: `Thanh toán, 2 món, ${formatVnd(total)}`,
    }),
  );
  expect(screen).toHavePathname('/pay');
  expect(
    await screen.findByLabelText(`Mã VietQR ${formatVnd(total)}`),
  ).toBeOnTheScreen();
});

it.each([false, true])(
  'keeps scan labels in the sale when the match is corrected=%s',
  async (corrected) => {
    setMockScenario('match');
    const create = jest.spyOn(images, 'createScan');
    const createSale = jest.spyOn(ledger, 'createSale');
    await renderApp('/');
    await shoot();
    await waitFor(() => expect(useCartStore.getState().lines).toHaveLength(1));
    const scan = await create.mock.results[0]!.value;
    const detection = scan.detections[0]!;
    const [top, second] = detection.candidates;
    const selected = corrected ? second! : top!;

    if (corrected) {
      await fireEvent.press(
        screen.getByRole('button', { name: `Đổi ${top!.name}` }),
      );
      await fireEvent.press(
        screen.getByRole('button', { name: second!.name! }),
      );
    }
    await fireEvent.press(
      screen.getByRole('button', { name: /^Thanh toán, 1 món/ }),
    );
    await screen.findByLabelText(/^Mã VietQR/);
    await fireEvent.press(screen.getByRole('button', { name: 'Đã nhận tiền' }));
    await waitFor(() => expect(createSale).toHaveBeenCalledTimes(1));

    const body = createSale.mock.calls[0]![0];
    expect(body.scan_ids).toEqual([scan.id]);
    expect(body.lines).toMatchObject([
      {
        product_id: selected.product_id,
        source: 'multi_photo',
        detection_id: detection.id,
        suggested_product_id: top!.product_id,
      },
    ]);
  },
);

it('does not bill unknown products in a mixed scan', async () => {
  setMockScenario('multi');
  const real = images.createScan;
  jest.spyOn(images, 'createScan').mockImplementationOnce(async (input) => {
    const scan = await real(input);
    const [first, second, third] = scan.detections;
    return {
      ...scan,
      detections: [first!, second!, { ...third!, match: 'unknown' }],
    };
  });
  await renderApp('/');
  await shoot();
  await fireEvent.press(await screen.findByRole('button', { name: '2 món' }));
  await waitFor(() => expect(useCartStore.getState().lines).toHaveLength(2));
  expect(
    screen.getByRole('button', { name: /^Thanh toán, 2 món/ }),
  ).toBeOnTheScreen();
});
