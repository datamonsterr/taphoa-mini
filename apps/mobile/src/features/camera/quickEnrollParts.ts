import { RATE_LIMIT_MESSAGE, isApiError, isRateLimited } from '@/lib/api';

/** Which quick-enroll step failed, and what the seller does next. */
export function quickPhotoAlert(step: 'capture' | 'upload', error: unknown) {
  if (step === 'capture')
    return {
      title: 'Chưa chụp được ảnh',
      message: 'Máy ảnh chưa chụp được. Giữ máy yên rồi bấm Chụp lần nữa.',
    };
  const title = 'Chưa tải được ảnh';
  if (isRateLimited(error)) return { title, message: RATE_LIMIT_MESSAGE };
  if (isApiError(error) && error.status === 403)
    return {
      title,
      message: 'Bạn chưa có quyền thêm hàng. Nhờ chủ cửa hàng cấp quyền.',
    };
  return {
    title,
    message: 'Ảnh chưa lên được máy chủ. Kiểm tra mạng rồi chụp lại.',
  };
}
