import { colorForDetection } from '../camera/cameraSegmentation';
import { selectCanAdd, selectReferences } from '../camera/quickEnroll';
import { shouldDismiss } from '@/components/ui/Sheet';
import { tutorialSteps } from '../tutorial/tutorialSteps';
import { useSettingsStore } from '@/stores/settings';
import type { Detection } from '@/lib/api/types';
import {
  enqueueProductImport,
  useAsyncImportStore,
} from '../enroll/asyncImportQueue';
import { downsizeForUpload } from '@/lib/api/downsize';
import { uploadImage } from '@/lib/api/images';

jest.mock('@/lib/api/downsize', () => ({ downsizeForUpload: jest.fn() }));
jest.mock('@/lib/api/images', () => ({ uploadImage: jest.fn() }));
jest.mock('@/lib/api/products', () => ({ addProductImage: jest.fn() }));

const detection = (id: string, productId: string): Detection => ({
  id,
  bbox: [0, 0, 1, 1],
  score: 1,
  match: 'matched',
  crop_url: '',
  candidates: [
    { name: productId, product_id: productId, similarity: 1, price: 1 },
  ],
});

describe('APK redesign DoD acceptance', () => {
  it('DoD 1: resolves product import enqueue while reference image upload continues asynchronously', async () => {
    jest
      .mocked(downsizeForUpload)
      .mockResolvedValue({ uri: 'file:///small.jpg' } as never);
    jest.mocked(uploadImage).mockReturnValue(new Promise(() => {}));
    await expect(
      enqueueProductImport('dod-product', [
        { uri: 'file:///angle.jpg', width: 100, height: 100 },
      ]),
    ).resolves.toBeUndefined();
    expect(useAsyncImportStore.getState().jobs['dod-product']).toMatchObject({
      status: 'uploading',
      totalCount: 1,
    });
    expect(uploadImage).toHaveBeenCalledTimes(1);
    useAsyncImportStore.getState().clear('dod-product');
  });

  it('DoD 2: enables inline enrollment after three accepted camera references', () => {
    const shots = Array.from({ length: 3 }, (_, index) => ({
      id: `shot-${index}`,
      imageId: `image-${index}`,
      cutoutImageId: `cutout-${index}`,
      uri: `file:///shot-${index}.jpg`,
      width: 1080,
      height: 1440,
      bbox: [0, 0, 1, 1] as [number, number, number, number],
      points: [],
      status: 'accepted' as const,
    }));
    expect(selectCanAdd({ active: true, shots })).toBe(true);
    expect(selectReferences({ active: true, shots })).toHaveLength(3);
  });

  it('DoD 3: colors detections by product identity and keeps still-capture actions intentional', () => {
    expect(colorForDetection(detection('a', 'product-a'))).toBe(
      colorForDetection(detection('b', 'product-a')),
    );
    expect(colorForDetection(detection('a', 'product-a'))).not.toBe(
      colorForDetection(detection('b', 'product-b')),
    );
    // Dedicated LiveCameraScreen and overlay tests in this command cover the
    // Retake, remove_fp, cart dock, intentional mic, and count-prompt behaviors.
  });

  it('DoD 4: accepts a downward swipe as a sheet-dismiss gesture', () => {
    expect(shouldDismiss(130, 0)).toBe(true);
    expect(shouldDismiss(10, 900)).toBe(true);
  });

  it('DoD 5: defines the four interactive tutorial steps and persists replay state', () => {
    expect(tutorialSteps.map(({ title }) => title)).toEqual([
      'Nhập 1 món · Import 1 item',
      'Chụp nhận diện · Identify',
      'Sửa giỏ hàng · Edit cart',
      'Trò chuyện giọng nói · Voice chat',
    ]);
    const settings = useSettingsStore.getState();
    settings.setTutorialCompleted(true);
    expect(useSettingsStore.getState().tutorialCompleted).toBe(true);
    useSettingsStore.getState().resetTutorial();
    expect(useSettingsStore.getState().tutorialCompleted).toBe(false);
  });
});
