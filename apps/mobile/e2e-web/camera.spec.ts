import {
  button,
  expect,
  expectLiveVideo,
  formatVnd,
  hydrate,
  openCamera,
  payPill,
  retake,
  scanAndAdd,
  seedScannableProduct,
  shoot,
  shopHome,
  shutter,
  swipeToShop,
  test,
} from './fixtures';

test.describe('live camera', () => {
  test('opens a full-screen preview and hides Pay while the cart is empty', async ({
    page,
  }) => {
    await openCamera(page);
    const screen = (await shopHome(page).boundingBox())!;
    const finder = (await page
      .getByTestId('live-camera-finder')
      .boundingBox())!;
    expect(finder.width).toBe(screen.width);
    expect(finder.height).toBe(screen.height);
    expect(finder.height).toBeGreaterThan(finder.width);

    for (const name of [
      'Một món',
      'Nhiều món',
      'Chụp',
      'Chụp lại',
      'Thêm vào giỏ',
      'Thêm vào kho với giá',
      'Vuốt lên: cửa hàng',
      'Giỏ hàng trống',
      'Quét mã',
      'Quét mã vạch',
    ]) {
      await expect(button(page, name)).toHaveCount(0);
    }
    await expect(page.getByTestId('live-camera-cart')).toHaveCount(0);
    await expect(page.getByTestId('live-cart-bubble')).toHaveCount(0);
    await expect(page.getByTestId('live-object-box')).toHaveCount(0);
    await expect(payPill(page)).toHaveCount(0);
  });

  test('a matched scan automatically adds the product, collapses to cart bubble, and Pay opens checkout', async ({
    page,
    store,
  }) => {
    const coca = await seedScannableProduct(store.api);
    await openCamera(page);
    await scanAndAdd(page, coca);
    await expect(payPill(page)).toHaveAccessibleName(
      `Thanh toán, 1 món, ${formatVnd(coca.price)}`,
    );
    await expect(page.getByTestId('live-camera-photo')).toBeVisible();
    await expect(retake(page)).toBeEnabled();

    const cart = page.getByTestId('live-camera-cart');
    await button(cart, 'Đóng').click();
    await expect(cart).toHaveCount(0);
    const bubble = page.getByTestId('live-cart-bubble');
    await expect(bubble).toHaveAccessibleName('Mở giỏ hàng, 1 món');
    await bubble.click();
    await expect(cart).toBeVisible();

    await payPill(page).click();
    await expect(page).toHaveURL(/\/pay/);
    await expect(
      page.getByLabel('Món trong đơn').getByText(coca.name, { exact: true }),
    ).toBeVisible();
  });

  test('Retake returns to the live preview and starts another multi scan', async ({
    page,
  }) => {
    await openCamera(page);
    const first = await shoot(page);
    await retake(page).click();
    await expectLiveVideo(page);
    await expect(shutter(page)).toBeEnabled();
    const again = await shoot(page);
    expect(again.body.id).not.toBe(first.body.id);
    await expect(page.getByTestId('live-camera-photo')).toBeVisible();
    await expect(payPill(page)).toHaveCount(0);
  });

  test('interactive 4-step tutorial can be stepped through and persists completion', async ({
    page,
  }) => {
    await openCamera(page, '/', { dismissTutorial: false });
    await expect(page.getByText('1/4')).toBeVisible();
    await button(page, 'Tiếp').click();
    await expect(page.getByText('2/4')).toBeVisible();
    await button(page, 'Tiếp').click();
    await expect(page.getByText('3/4')).toBeVisible();
    await button(page, 'Tiếp').click();
    await expect(page.getByText('4/4')).toBeVisible();
    await button(page, 'Hoàn tất').click();
    await expect(button(page, 'Bỏ qua')).toHaveCount(0);
    await page.reload();
    await hydrate(page, shopHome(page));
    await expect(button(page, 'Bỏ qua')).toHaveCount(0);
  });

  test('an upward swipe on the preview opens the shop', async ({ page }) => {
    await openCamera(page);
    await swipeToShop(page);
    await expect(page.getByRole('heading', { name: 'Kho' })).toBeVisible();
    await button(page, 'Mở camera').click();
    await expect(shutter(page)).toBeEnabled();
  });

  test('the camera button on every shop tab opens the live camera', async ({
    page,
  }) => {
    for (const path of ['/inventory', '/dashboard', '/account'] as const) {
      await page.goto(path);
      await expect(page.getByRole('tablist', { name: 'Chính' })).toBeVisible();
      await button(page, 'Mở camera').click();
      await expect(shutter(page)).toBeEnabled();
      await expectLiveVideo(page);
    }
  });
});
