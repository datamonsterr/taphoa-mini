import {
  button,
  callApi,
  expect,
  formatVnd,
  openCamera,
  recordApi,
  scanAndAdd,
  shutter,
  startGuidedEnrollment,
  test,
  withScanSlot,
} from './fixtures';

test.describe('one-trip enroll (real SAM and DINO models)', () => {
  test('hold starts the 15-frame guide, release lets it finish, and voice fills name and price', async ({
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
    const sheet = page.getByTestId('quick-enroll-sheet');
    const save = button(sheet, 'Lưu sản phẩm');

    // All angles share the backend's inference slot with other Playwright workers.
    const { uploads, segments } = await withScanSlot(async () => {
      const uploadCalls = recordApi(page, 'POST', '/v1/images');
      const segmentCalls = recordApi(page, 'POST', '/v1/segment/points');
      await startGuidedEnrollment(page);
      await expect(page.getByText('Xoay sang mặt bên trái')).toBeVisible();
      await expect(
        page.getByText('Nghiêng để thấy mặt trên và mặt dưới'),
      ).toBeVisible();
      await expect(sheet).toBeVisible({ timeout: 20_000 });
      await expect(sheet.getByLabel('15 trên 15 ảnh')).toBeVisible({
        timeout: 80_000,
      });
      return {
        uploads: await uploadCalls.stop(),
        segments: await segmentCalls.stop(),
      };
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

    const utterance = await callApi(page, 'POST', '/v1/voice/utterances', () =>
      button(sheet, 'Nói tên và giá').click(),
    );
    expect(utterance.requestBody.multipart.mode).toBe('transcribe');
    const name = sheet.getByRole('textbox', { name: 'Tên (không bắt buộc)' });
    await expect(name).toHaveValue('Mì hảo hảo');
    await expect(sheet.getByLabel('Giá bán')).toHaveText(formatVnd(5000));
    await expect(save).toBeEnabled();

    const { call: created, referenceCount } = await withScanSlot(async () => {
      const calls = recordApi(page, 'POST', '/v1/products');
      await save.click();
      await expect(sheet).toHaveCount(0, { timeout: 30_000 });
      const requests = await calls.stop();
      expect(requests[0].requestBody.references).toHaveLength(15);
      if (requests[0].status === 201) {
        expect(requests).toHaveLength(1);
        return { call: requests[0], referenceCount: 15 };
      }
      expect(requests.map(({ status }) => status)).toEqual([409, 201]);
      expect(requests[0].body.code).toBe('image_limit');
      return { call: requests[1], referenceCount: 8 };
    });
    expect(created.requestBody).toMatchObject({
      name: 'Mì hảo hảo',
      price: 5000,
      force_new: false,
    });
    expect(created.requestBody.references).toEqual(
      segments.slice(0, referenceCount).map((segment) =>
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

    await store.api.waitForIndex(created.body.id);
    await scanAndAdd(page, created.body);
    await expect
      .poll(() => timings.some((t) => t.startsWith('scan.tap_to_result')))
      .toBe(true);
  });
});
