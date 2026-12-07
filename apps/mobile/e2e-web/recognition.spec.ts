import type { Page, Response } from '@playwright/test';
import {
  button,
  callInference,
  createSamplePhotoUri,
  expect,
  fillEnroll,
  formatVnd,
  openCamera,
  payPill,
  recordApi,
  retake,
  saveProduct,
  scanAndAdd,
  seedScannableProduct,
  shoot,
  shutter,
  startGuidedEnrollment,
  test,
  withScanSlot,
} from './fixtures';

const PRODUCT = { name: 'Kẹo dừa E2E', price: 15_000 };

/** Open the dedicated enrollment form with a photo URI. */
async function openEnrollment(page: Page, photoUri: string, product = PRODUCT) {
  await page.goto(`/enroll?photoUri=${encodeURIComponent(photoUri)}`);
  await fillEnroll(page, product);
}

/** Stage the dedicated enrollment form on two pages to exercise duplicate resolution. */
async function duplicateEnroll(camera: Page) {
  const photoUri = await createSamplePhotoUri(camera);
  const page = await camera.context().newPage();
  await openEnrollment(page, photoUri, { name: 'Bản sao', price: 9000 });
  await openEnrollment(camera, photoUri);
  const product = await callInference(camera, 'POST', '/v1/products', () =>
    saveProduct(camera).click(),
  );
  return { page, product };
}

test.describe('recognition and enroll (real models)', () => {
  test('an unknown scan leaves the cart empty; the indexed product then matches automatically', async ({
    page,
    store,
  }) => {
    await openCamera(page);
    const first = await shoot(page);
    expect(first.status).toBe(201);
    expect(first.body.mode).toBe('multi');
    expect(first.body.pipeline.segmenter).toContain('sam');
    expect(first.body.pipeline.embedder).toContain('dino');
    expect(first.body.detections.length).toBeGreaterThan(0);
    for (const detection of first.body.detections)
      expect(detection).toMatchObject({ match: 'unknown', candidates: [] });
    await expect(payPill(page)).toHaveCount(0);

    await retake(page).click();
    await expect(shutter(page)).toBeEnabled();
    const product = await seedScannableProduct(store.api, {
      ...PRODUCT,
      cost_price: 7500,
    });
    const { detection } = await scanAndAdd(page, product);
    expect(detection.candidates[0].similarity).toBeGreaterThanOrEqual(0.8);
    await expect(payPill(page)).toHaveAccessibleName(
      `Thanh toán, 1 món, ${formatVnd(product.price)}`,
    );
  });

  test('guided inline enrollment creates product with 3 references and imports extra angles asynchronously', async ({
    page,
    store,
  }) => {
    test.setTimeout(150_000);
    await openCamera(page);
    const bar = page.getByTestId('inline-enroll-bar');
    const save = button(bar, 'Lưu sản phẩm');

    await withScanSlot(async () => {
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
        await expect(bar).toBeVisible({ timeout: 20_000 });
        await expect.poll(() => segmented, { timeout: 80_000 }).toBe(15);
      } finally {
        page.off('response', onSegment);
      }
    });

    await bar
      .getByRole('textbox', { name: 'Tên (không bắt buộc)' })
      .fill('Nhiều góc');
    await bar.getByLabel('Giá bán', { exact: true }).fill('7000');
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
    expect(created.requestBody.references).toHaveLength(3);
    expect(created.body.images).toHaveLength(3);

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
  });

  test('enrolling the same item again: the server suspects a duplicate; merge adds a photo to the existing product', async ({
    page: camera,
    store,
  }) => {
    const { page, product } = await duplicateEnroll(camera);
    await store.api.waitForIndex(product.body.id);

    const duplicate = await callInference(
      page,
      'POST',
      '/v1/products',
      () => saveProduct(page).click(),
      409,
    );
    expect(duplicate.body.code).toBe('duplicate_suspected');
    await expect(page.getByText(`Giống "${PRODUCT.name}"`)).toContainText(
      formatVnd(PRODUCT.price),
    );

    // merge: the photo is attached to the existing product, no second product appears
    const merged = await callInference(
      page,
      'POST',
      `/v1/products/${product.body.id}/images`,
      () => button(page, 'Gộp ảnh vào món có sẵn').click(),
    );
    expect(merged.status).toBeLessThan(300);
    await expect(page).not.toHaveURL(/\/enroll/);
    const catalog = await store.api.get('/v1/products');
    expect(catalog.items).toHaveLength(1);
    const detail = await store.api.get(`/v1/products/${product.body.id}`);
    expect(detail.images).toHaveLength(2);
  });

  test('enrolling the same item again: "create anyway" sends force_new and makes a second product', async ({
    page: camera,
    store,
  }) => {
    const { page, product } = await duplicateEnroll(camera);
    await store.api.waitForIndex(product.body.id);
    await callInference(
      page,
      'POST',
      '/v1/products',
      () => saveProduct(page).click(),
      409,
    );
    const forced = await callInference(page, 'POST', '/v1/products', () =>
      button(page, 'Vẫn tạo món mới').click(),
    );
    expect(forced.status).toBe(201);
    expect(forced.requestBody.force_new).toBe(true);
    expect(forced.body).toMatchObject({ name: 'Bản sao', price: 9000 });
    await expect(page).not.toHaveURL(/\/enroll/);
    const catalog = await store.api.get('/v1/products');
    expect(catalog.items.map((p: any) => p.name).sort()).toEqual(
      ['Bản sao', PRODUCT.name].sort(),
    );
  });
});
