import type { Response } from '@playwright/test';
import {
  button,
  callApi,
  callInference,
  expect,
  openCamera,
  recordApi,
  scanAndAdd,
  shutter,
  startGuidedEnrollment,
  test,
  withScanSlot,
} from './fixtures';

test.describe('one-trip enroll (real SAM and DINO models)', () => {
  test('hold starts the 15-frame guide, release lets it finish, voice fills inline bar, and async import completes', async ({
    page,
    store,
  }) => {
    test.setTimeout(150_000);
    const timings: string[] = [];
    page.on('console', (message) => {
      if (
        message.type() === 'info' &&
        /^(enroll\.one_trip_completed|scan\.tap_to_result)/.test(message.text())
      )
        timings.push(message.text());
    });
    await openCamera(page, '/?fixture=product-name-price.m4a');
    const bar = page.getByTestId('inline-enroll-bar');
    const save = button(bar, 'Lưu sản phẩm');

    // All angles share the backend's inference slot with other Playwright workers.
    const { uploads, segments } = await withScanSlot(async () => {
      const uploadCalls = recordApi(page, 'POST', '/v1/images');
      const segmentCalls = recordApi(page, 'POST', '/v1/segment/points');
      let segmented = 0;
      const onSegment = (response: Response) => {
        if (
          response.request().method() === 'POST' &&
          new URL(response.url()).pathname === '/v1/segment/points'
        )
          segmented += 1;
      };
      page.on('response', onSegment);
      try {
        await startGuidedEnrollment(page);
        await expect(page.getByText('Xoay sang mặt bên trái')).toBeVisible();
        await expect(
          page.getByText('Nghiêng để thấy mặt trên và mặt dưới'),
        ).toBeVisible();
        await expect(bar).toBeVisible({ timeout: 20_000 });
        await expect.poll(() => segmented, { timeout: 80_000 }).toBe(15);
        return {
          uploads: await uploadCalls.stop(),
          segments: await segmentCalls.stop(),
        };
      } finally {
        page.off('response', onSegment);
      }
    });
    expect(uploads).toHaveLength(15);
    for (const upload of uploads)
      expect(upload.requestBody.multipart.purpose).toBe('enrollment');
    expect(segments).toHaveLength(15);
    for (const segment of segments) {
      expect(segment.status).toBe(200);
      expect(segment.requestBody.points).toEqual([
        { x: expect.any(Number), y: expect.any(Number), label: 1 },
      ]);
    }
    await expect(page.getByTestId('point-overlay-canvas')).toHaveCount(0);
    await expect(page.getByTestId('quick-enroll-sheet')).toHaveCount(0);

    const utterance = await callApi(page, 'POST', '/v1/voice/utterances', () =>
      button(page, 'Nói tên và giá').click(),
    );
    expect(utterance.requestBody.multipart.mode).toBe('transcribe');
    await expect(
      bar.getByRole('textbox', { name: 'Tên (không bắt buộc)' }),
    ).toHaveValue('Mì hảo hảo');
    await expect(bar.getByLabel('Giá bán', { exact: true })).toHaveValue(
      '5000',
    );
    await expect(save).toBeEnabled();

    const extraImages = recordApi(
      page,
      'POST',
      /\/v1\/products\/[^/]+\/images$/,
    );
    const created = await callInference(page, 'POST', '/v1/products', () =>
      save.click(),
    );
    await expect(bar).toHaveCount(0, { timeout: 30_000 });
    expect(created.status).toBe(201);
    expect(created.body.images).toHaveLength(3);
    expect(created.requestBody).toMatchObject({
      name: 'Mì hảo hảo',
      price: 5000,
      force_new: false,
    });
    expect(created.requestBody.references).toEqual(
      segments.slice(0, 3).map((segment) =>
        expect.objectContaining({
          cutout_image_id: segment.body.cutout_image_id,
        }),
      ),
    );
    await expect(shutter(page)).toBeEnabled();
    await expect
      .poll(() =>
        timings.some((t) => t.startsWith('enroll.one_trip_completed')),
      )
      .toBe(true);

    // QuickEnrollForm submits MIN_SHOTS (3) references and asyncImportQueue caps extra frames at 8.
    await expect
      .poll(
        async () =>
          (await store.api.get(`/v1/products/${created.body.id}`)).images
            .length,
        { timeout: 30_000 },
      )
      .toBe(11);
    expect(await extraImages.stop()).toHaveLength(8);

    await store.api.waitForIndex(created.body.id);
    await scanAndAdd(page, created.body);
    await expect
      .poll(() => timings.some((t) => t.startsWith('scan.tap_to_result')))
      .toBe(true);
  });
});
