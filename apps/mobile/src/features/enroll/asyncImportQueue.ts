import { create } from 'zustand';
import { Image as NativeImage } from 'react-native';

import { downsizeForUpload } from '@/lib/api/downsize';
import { isApiError } from '@/lib/api/errors';
import { uploadImage } from '@/lib/api/images';
import { addProductImage } from '@/lib/api/products';

export type ImportFrame = { uri: string; width?: number; height?: number };
export type ImportStatus = 'pending' | 'uploading' | 'done' | 'failed';
type Job = {
  status: ImportStatus;
  uploadedCount: number;
  totalCount: number;
  error: string | null;
};
type AsyncImportState = {
  jobs: Record<string, Job>;
  retry: (productId: string) => void;
  clear: (productId: string) => void;
};

const MAX_FRAMES = 8;
const MAX_RETRIES = 3;
const BASE_DELAY = 500;
const queued = new Map<string, ImportFrame[]>();

export const useAsyncImportStore = create<AsyncImportState>((set) => ({
  jobs: {},
  retry: (productId) => {
    const frames = queued.get(productId);
    if (frames) {
      useAsyncImportStore.setState(({ jobs }) => ({
        jobs: {
          ...jobs,
          [productId]: { ...jobs[productId], status: 'pending', error: null },
        },
      }));
      void run(productId, frames);
    }
  },
  clear: (productId) => {
    queued.delete(productId);
    set(({ jobs }) => {
      const next = { ...jobs };
      delete next[productId];
      return { jobs: next };
    });
  },
}));

const transient = (error: unknown) =>
  !isApiError(error) || error.status >= 500 || error.status === 429;

async function attempt<T>(operation: () => Promise<T>): Promise<T> {
  for (let count = 0; ; count++) {
    try {
      return await operation();
    } catch (error) {
      if (!transient(error) || count >= MAX_RETRIES) throw error;
      await new Promise((resolve) =>
        setTimeout(resolve, BASE_DELAY * 2 ** count),
      );
    }
  }
}

async function run(productId: string, frames: ImportFrame[]) {
  const setJob = (patch: Partial<Job>) =>
    useAsyncImportStore.setState(({ jobs }) => ({
      jobs: { ...jobs, [productId]: { ...jobs[productId], ...patch } },
    }));
  const startAt =
    useAsyncImportStore.getState().jobs[productId]?.uploadedCount ?? 0;
  setJob({
    status: 'uploading',
    uploadedCount: startAt,
    totalCount: frames.length,
    error: null,
  });
  try {
    for (let index = startAt; index < frames.length; index++) {
      const frame = frames[index];
      const dimensions =
        frame.width && frame.height
          ? { width: frame.width, height: frame.height }
          : await new Promise<{ width: number; height: number }>((resolve) =>
              NativeImage.getSize(
                frame.uri,
                (width, height) => resolve({ width, height }),
                () => resolve({ width: 1024, height: 1024 }),
              ),
            );
      const sized = await downsizeForUpload(
        frame.uri,
        dimensions.width,
        dimensions.height,
      );
      const uploaded = await attempt(() =>
        uploadImage(
          {
            uri: sized.uri,
            name: `angle-${index + 1}.jpg`,
            type: 'image/jpeg',
          },
          'enrollment',
        ),
      );
      await attempt(() =>
        addProductImage(productId, { image_id: uploaded.id }),
      );
      setJob({ uploadedCount: index + 1 });
    }
    setJob({ status: 'done' });
  } catch (error) {
    setJob({
      status: 'failed',
      error: error instanceof Error ? error.message : 'Import failed',
    });
  }
}

/** Filters duplicates and starts the remaining product images without blocking the save flow. */
export async function enqueueProductImport(
  productId: string,
  candidates: ImportFrame[],
): Promise<void> {
  const unique = [
    ...new Map(candidates.map((frame) => [frame.uri, frame])).values(),
  ].slice(0, MAX_FRAMES);
  if (!unique.length) return;
  queued.set(productId, unique);
  useAsyncImportStore.setState(({ jobs }) => ({
    jobs: {
      ...jobs,
      [productId]: {
        status: 'pending',
        uploadedCount: 0,
        totalCount: unique.length,
        error: null,
      },
    },
  }));
  void run(productId, unique);
}
