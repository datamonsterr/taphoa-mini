import type { Page } from '@playwright/test';
import {
  button,
  callInference,
  expect,
  expectLiveVideo,
  fillEnroll,
  formatVnd,
  openCamera,
  payPill,
  saveEnroll,
  scanAndAdd,
  seedScannableProduct,
  shoot,
  test,
} from './fixtures';

const PRODUCT = { name: 'Kẹo dừa E2E', price: 15_000 };

async function addAngle(page: Page) {
  await button(page, 'Thêm ảnh góc khác').click();
  const dialog = page.getByRole('dialog');
  await expectLiveVideo(dialog);
  await button(dialog, 'Chụp').click();
  await expect(dialog).toHaveCount(0);
}

/** Open the dedicated enrollment form with a photo from its own capture modal. */
async function openEnrollment(page: Page, product = PRODUCT) {
  await page.goto('/enroll');
  await addAngle(page);
  await fillEnroll(page, product);
}

/** Stage the dedicated enrollment form on two pages to exercise duplicate resolution. */
async function duplicateEnroll(camera: Page) {
  const page = await camera.context().newPage();
  await openEnrollment(page, { name: 'Bản sao', price: 9000 });
  await openEnrollment(camera);
  const product = await callInference(camera, 'POST', '/v1/products', () =>
    button(camera, 'Lưu vào kho và thêm vào giỏ').click(),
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

  test('enroll with an extra angle uploads both photos and creates one product', async ({
    page,
  }) => {
    await openEnrollment(page, { name: 'Hai góc', price: 7000 });
    await addAngle(page);
    await expect(page.getByText('2/5')).toBeVisible();
    const { images, product } = await saveEnroll(page, 2);
    expect(images.map((i) => i.status)).toEqual([201, 201]);
    expect(product.requestBody.image_ids).toEqual(images.map((i) => i.body.id));
    expect(product.body.images).toHaveLength(2);
  });

  test('enrolling the same item again: the server suspects a duplicate; merge adds a photo to the existing product', async ({
    page: camera,
    store,
  }) => {
    const { page, product } = await duplicateEnroll(camera);

    const duplicate = await callInference(
      page,
      'POST',
      '/v1/products',
      () => button(page, 'Lưu vào kho và thêm vào giỏ').click(),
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
    const { page } = await duplicateEnroll(camera);
    await callInference(
      page,
      'POST',
      '/v1/products',
      () => button(page, 'Lưu vào kho và thêm vào giỏ').click(),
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
