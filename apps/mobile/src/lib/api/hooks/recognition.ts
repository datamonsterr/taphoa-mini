import { useMutation } from '@tanstack/react-query';

import {
  createScan,
  segmentPoints,
  uploadImage,
  type CreateScanInput,
} from '../images';
import type { ImagePurpose, SegmentPointsRequest, UploadFile } from '../types';

export function useCreateScan() {
  return useMutation({
    mutationFn: (input: CreateScanInput) => createScan(input),
  });
}

export function useUploadImage() {
  return useMutation({
    mutationFn: (input: { file: UploadFile; purpose?: ImagePurpose }) =>
      uploadImage(input.file, input.purpose),
  });
}

export function useSegmentPoints() {
  return useMutation({
    mutationFn: (body: SegmentPointsRequest) => segmentPoints(body),
  });
}
