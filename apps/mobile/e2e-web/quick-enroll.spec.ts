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
  const sheet = page.getByTestId('quick-enroll-sheet');
  await withScanSlot(async () => {
    await startGuidedEnrollment(page);
    await expect(sheet).toBeVisible({ timeout: 20_000 });
    await sheet
      .getByRole('textbox', { name: 'Tên (không bắt buộc)' })
      .fill('Bỏ thay đổi');
    await button(sheet, 'Đóng').click();
    await expect(sheet).toHaveCount(0);
  });
  await expectLiveVideo(page);
  await expect(payPill(page)).toHaveCount(0);
  expect((await store.api.get('/v1/products')).items).toEqual([]);
});
