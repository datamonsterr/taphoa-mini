import {
  button,
  expect,
  expectLiveVideo,
  openCamera,
  payPill,
  startGuidedEnrollment,
  test,
  withScanSlot,
} from './fixtures';

test('closing guided enrollment discards unsaved details and returns to the live camera', async ({
  page,
  store,
}) => {
  await openCamera(page);
  const bar = page.getByTestId('inline-enroll-bar');
  await withScanSlot(async () => {
    await startGuidedEnrollment(page);
    await expect(bar).toBeVisible({ timeout: 20_000 });
    await bar
      .getByRole('textbox', { name: 'Tên (không bắt buộc)' })
      .fill('Bỏ thay đổi');
    await button(bar, 'Hủy').click();
    await expect(bar).toHaveCount(0);
  });
  await expectLiveVideo(page);
  await expect(payPill(page)).toHaveCount(0);
  expect((await store.api.get('/v1/products')).items).toEqual([]);
});
