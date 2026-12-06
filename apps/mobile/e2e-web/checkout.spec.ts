import {
  button,
  callApi,
  expect,
  expectDashboardShows,
  formatVnd,
  openCamera,
  openShop,
  payPill,
  retake,
  scanAndAdd,
  seedScannableProduct,
  shutter,
  test,
  waitForApi,
} from './fixtures';

/**
 * Cart, payment and the sale record. The catalog has one product, enrolled with the very picture
 * the fake camera shows, so the real models match it on every shot.
 */

const COCA = { name: 'Coca-Cola lon 330ml', price: 10_000, cost_price: 7_500 };

test('live cart quantity and remove controls update or hide Pay', async ({
  page,
  store,
}) => {
  const coca = await seedScannableProduct(store.api, COCA);
  await openCamera(page);
  await scanAndAdd(page, coca);
  await expect(payPill(page)).toHaveAccessibleName(
    `Thanh toán, 1 món, ${formatVnd(coca.price)}`,
  );

  await button(page, `Tăng ${coca.name}`).click();
  await expect(payPill(page)).toHaveAccessibleName(
    `Thanh toán, 2 món, ${formatVnd(2 * coca.price)}`,
  );

  await button(page, `Giảm ${coca.name}`).click();
  await expect(payPill(page)).toHaveAccessibleName(
    `Thanh toán, 1 món, ${formatVnd(coca.price)}`,
  );

  await button(page, `Xóa ${coca.name}`).click();
  await expect(page.getByText('Giỏ hàng trống')).toBeVisible();
  await expect(payPill(page)).toHaveCount(0);
  await expect(retake(page)).toBeEnabled();
  await retake(page).click();
  await expect(shutter(page)).toBeEnabled();
});

test('pay total remains fully visible with a populated cart', async ({
  page,
  store,
}) => {
  await store.api.setBank();
  const coca = await seedScannableProduct(store.api, COCA);
  await openCamera(page);
  await scanAndAdd(page, coca);
  await payPill(page).click();
  const total = page.getByTestId('pay-total');
  const qr = page.getByRole('img', { name: 'Mã VietQR 10.000đ' }).locator('..');
  const metrics = await total.evaluate((el) => {
    const rect = el.getBoundingClientRect();
    return {
      height: rect.height,
      lineHeight: parseFloat(getComputedStyle(el).lineHeight),
      bottom: rect.bottom,
    };
  });
  const qrBox = await qr.boundingBox();
  expect(metrics.height).toBeGreaterThanOrEqual(metrics.lineHeight);
  expect(metrics.bottom).toBeLessThanOrEqual(qrBox!.y);
});

test.describe('checkout and payment', () => {
  test('transfer: the QR shows the store bank; "Đã nhận tiền" posts the sale and the dashboard counts it', async ({
    page,
    store,
  }) => {
    const bank = (await store.api.setBank()).bank_account;
    const coca = await seedScannableProduct(store.api, COCA);
    await openCamera(page);
    const scan = await scanAndAdd(page, coca);
    await payPill(page).click();
    await expect(page).toHaveURL(/\/pay/);
    await expect(
      page.getByRole('img', { name: `Mã VietQR ${formatVnd(coca.price)}` }),
    ).toBeVisible();
    await expect(page.getByText('VCB · 0123 456 789')).toBeVisible();
    await expect(
      page.getByLabel(`${bank.account_name}, VCB 0123 456 789`),
    ).toBeVisible();
    await expect(page.getByLabel('Món trong đơn')).toBeVisible();

    // received: one POST /v1/sales, idempotent by its own id
    const sale = await callApi(page, 'POST', '/v1/sales', () =>
      button(page, 'Đã nhận tiền').click(),
    );
    expect(sale.status).toBe(201);
    expect(sale.requestHeaders['idempotency-key']).toBe(sale.requestBody.id);
    expect(sale.requestBody).toMatchObject({
      payment_method: 'transfer',
      total: coca.price,
      scan_ids: [scan.body.id],
      lines: [
        {
          product_id: coca.id,
          quantity: 1,
          unit_price: coca.price,
          source: 'multi_photo',
          detection_id: scan.detection.id,
          suggested_product_id: coca.id,
        },
      ],
    });
    expect(sale.requestBody.cash_received).toBeUndefined();
    expect(sale.body).toMatchObject({
      id: sale.requestBody.id,
      total: coca.price,
      payment_method: 'transfer',
      status: 'completed',
    });
    expect(sale.body.lines).toHaveLength(1);
    expect(sale.body.vietqr_memo).toBe(sale.requestBody.vietqr_memo);

    // success, then the camera with an empty cart
    await expect(page.getByLabel('Đã nhận tiền xong')).toBeVisible();
    await expect(page).toHaveURL(/\/$/);
    await expect(shutter(page)).toBeEnabled();
    await expect(payPill(page)).toHaveCount(0);

    // the server holds exactly that sale ...
    const sales = await store.api.get('/v1/sales');
    expect(sales.items.map((s: any) => s.id)).toEqual([sale.body.id]);

    // ... and the dashboard shows the day's report as the server computed it
    const [report] = await Promise.all([
      waitForApi(page, 'GET', '/v1/reports/today'),
      openShop(page, '/dashboard'),
    ]);
    expect(report.body).toMatchObject({
      revenue: coca.price,
      sales_count: 1,
      transfer_revenue: coca.price,
      cash_revenue: 0,
    });
    await expectDashboardShows(page, report.body);
  });

  test('cash: every quick note shows its change; the sale records what was handed over', async ({
    page,
    store,
  }) => {
    const coca = await seedScannableProduct(store.api, COCA);
    await openCamera(page);
    await scanAndAdd(page, coca);
    // a second unit: the sale line carries the quantity
    await button(page, `Tăng ${coca.name}`).click();
    const total = 2 * coca.price;
    await expect(payPill(page)).toHaveAccessibleName(
      `Thanh toán, 2 món, ${formatVnd(total)}`,
    );
    await payPill(page).click();
    await page.getByRole('radio', { name: 'Tiền mặt' }).click();
    await expect(page).toHaveURL(/\/pay/);

    await expect(page.getByRole('radio', { name: 'Tiền mặt' })).toBeChecked();
    await expect(page.getByRole('img', { name: /Mã VietQR/ })).toHaveCount(0);
    const change = page.getByLabel('Tiền thối');
    await expect(change).toHaveText('0đ');
    for (const note of [50_000, 100_000, 200_000, 500_000]) {
      await button(page, formatVnd(note).replace('đ', '')).click();
      await expect(change).toHaveText(formatVnd(note - total));
    }
    await button(page, '100.000').click();
    await expect(change).toHaveText(formatVnd(100_000 - total));

    const sale = await callApi(page, 'POST', '/v1/sales', () =>
      button(page, 'Đã nhận tiền').click(),
    );
    expect(sale.status).toBe(201);
    expect(sale.requestBody).toMatchObject({
      payment_method: 'cash',
      total,
      cash_received: 100_000,
      lines: [{ product_id: coca.id, quantity: 2, unit_price: coca.price }],
    });
    // the change on screen is what the server worked out
    expect(sale.body.change_given).toBe(100_000 - total);
    expect(sale.body.total).toBe(total);
    await expect(page.getByLabel('Đã nhận tiền xong')).toBeVisible();
    await expect(shutter(page)).toBeEnabled();
    await expect(payPill(page)).toHaveCount(0);

    const [report] = await Promise.all([
      waitForApi(page, 'GET', '/v1/reports/today'),
      openShop(page, '/dashboard'),
    ]);
    expect(report.body).toMatchObject({
      revenue: total,
      cash_revenue: total,
      transfer_revenue: 0,
      sales_count: 1,
    });
    await expectDashboardShows(page, report.body);
  });

  test('without a bank account the QR says so; cash still works', async ({
    page,
    store,
  }) => {
    const coca = await seedScannableProduct(store.api, COCA);
    await openCamera(page);
    await scanAndAdd(page, coca);
    await payPill(page).click();
    await expect(page.getByText('Chưa có tài khoản ngân hàng')).toBeVisible();
    await expect(page.getByRole('img', { name: /Mã VietQR/ })).toHaveCount(0);
    // cash still works
    await page.getByRole('radio', { name: 'Tiền mặt' }).click();
    await expect(button(page, 'Đã nhận tiền')).toBeEnabled();
  });
});
