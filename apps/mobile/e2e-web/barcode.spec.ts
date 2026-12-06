/* eslint-disable react-hooks/rules-of-hooks, no-empty-pattern -- Playwright fixtures use `use`. */
import {
  mkdirSync,
  mkdtempSync,
  readFileSync,
  rmSync,
  writeFileSync,
} from 'node:fs';
import { tmpdir } from 'node:os';
import path from 'node:path';
import type { Response } from '@playwright/test';
import {
  button,
  callApi,
  callInference,
  expect,
  openCamera,
  signInAs,
  startGuidedEnrollment,
  test,
  withScanSlot,
} from './fixtures';

// A real EAN-13 image, decoded by expo-camera's web detector from Chromium's fake webcam.
// Generate another clip with fixtures/make-video.sh fixtures/barcode.jpg <output.mjpeg>.
const CODE = '4006381333931';
test.use({
  signedIn: false,
  actionTimeout: 15_000,
  launchOptions: async ({}, use) => {
    const dir = mkdtempSync(path.join(tmpdir(), 'i89-barcode-'));
    const video = path.join(dir, 'barcode.mjpeg');
    const photo = readFileSync(path.join(__dirname, 'fixtures/barcode.jpg'));
    writeFileSync(
      video,
      Buffer.concat(Array.from({ length: 10 }, () => photo)),
    );
    try {
      await use({
        args: [
          '--use-fake-device-for-media-stream',
          '--use-fake-ui-for-media-stream',
          `--use-file-for-fake-video-capture=${video}`,
        ],
      });
    } finally {
      rmSync(dir, { recursive: true, force: true });
    }
  },
});

test('enroll with barcode duplicate correction and edit the saved barcode', async ({
  page,
  store,
}, testInfo) => {
  test.setTimeout(180_000);
  // Seed a different photo so the 409 is the barcode unique index, not visual similarity.
  const existing = await store.api.createProduct({
    name: 'Mã đã dùng',
    price: 9000,
  });
  const seeded = await store.api.patch(`/v1/products/${existing.id}`, {
    barcode: CODE,
  });
  expect(seeded.barcode).toBe(CODE);
  const shots =
    process.env.I89_SHOTS_DIR ?? testInfo.outputPath('barcode-shots');
  mkdirSync(shots, { recursive: true });
  await signInAs(page, store.user, store.api);
  await openCamera(page);

  const bar = page.getByTestId('inline-enroll-bar');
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
    .fill('Hàng mã vạch');
  await bar.getByLabel('Giá bán', { exact: true }).fill('12000');
  await button(bar, 'Quét mã vạch').click();
  await expect(bar.getByText(CODE)).toBeVisible();
  await page.screenshot({ path: path.join(shots, 'enroll-barcode.png') });

  const save = button(bar, 'Lưu sản phẩm');
  await expect(save).toBeEnabled();
  await callInference(page, 'POST', '/v1/products', () => save.click(), 409);
  await expect(bar.getByText('Mã vạch đã dùng cho Mã đã dùng')).toBeVisible();
  await page.screenshot({ path: path.join(shots, 'duplicate-barcode.png') });

  await button(bar, 'Xóa mã vạch').click();
  await expect(bar.getByText(CODE)).toHaveCount(0);
  const created = await callInference(page, 'POST', '/v1/products', () =>
    save.click(),
  );
  expect(created.requestBody.barcode).toBeUndefined();
  await expect(bar).toHaveCount(0, { timeout: 30_000 });

  await store.api.patch(`/v1/products/${existing.id}`, { barcode: null });
  await page.goto('/inventory');
  await button(page, 'Hàng mã vạch, 12.000đ').click();
  await button(page, 'Sửa giá').click();
  await button(page, 'Quét mã vạch').click();
  await expect(page.getByText(CODE)).toBeVisible();
  await expect
    .poll(() =>
      page
        .getByTestId('sheet-panel')
        .evaluate((el) => new DOMMatrix(getComputedStyle(el).transform).m42),
    )
    .toBe(0);
  await page.screenshot({ path: path.join(shots, 'product-edit-barcode.png') });
  const patched = await callApi(
    page,
    'PATCH',
    `/v1/products/${created.body.id}`,
    () => button(page, 'Lưu giá').click(),
  );
  expect(patched.requestBody.barcode).toBe(CODE);
  await expect(page.getByText(`Mã vạch · ${CODE}`)).toBeVisible();
  await page.screenshot({ path: path.join(shots, 'product-barcode.png') });
});
