import type { Frame } from 'react-native-vision-camera';

/** Root mean square of sampled horizontal and vertical luma gradients. */
export function frameSharpness(frame: Frame): number | undefined {
  'worklet';
  try {
    if (!frame.isPlanar) return;
    const y = frame.getPlanes()[0];
    if (!y?.isValid) return;
    const { width, height, bytesPerRow } = y;
    const pixels = new Uint8Array(y.getPixelBuffer());
    if (
      width < 2 ||
      height < 2 ||
      bytesPerRow < width ||
      pixels.length < (height - 1) * bytesPerRow + width
    )
      return;

    const strideX = Math.ceil((width - 1) / 32);
    const strideY = Math.ceil((height - 1) / 32);
    let sum = 0;
    let samples = 0;
    for (let row = 0; row < height - 1; row += strideY) {
      for (let col = 0; col < width - 1; col += strideX) {
        const i = row * bytesPerRow + col;
        const dx = pixels[i + 1]! - pixels[i]!;
        const dy = pixels[i + bytesPerRow]! - pixels[i]!;
        sum += dx * dx + dy * dy;
        samples += 2;
      }
    }
    return Math.min(1, Math.sqrt(sum / samples) / 48);
  } catch {
    // Detection can still work when this frame does not expose a CPU buffer.
    return undefined;
  }
}
