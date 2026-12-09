//! Crop, resize and normalize helpers shared by the embedder and the scan pipeline.
use image::{GrayImage, RgbImage, imageops::FilterType};

/// Side of the square embedder input.
pub const EMBED_SIDE: u32 = 224;
/// ImageNet statistics used by DINOv2.
pub const IMAGENET_MEAN: [f32; 3] = [0.485, 0.456, 0.406];
pub const IMAGENET_STD: [f32; 3] = [0.229, 0.224, 0.225];

/// Longest accepted edge of a decoded photo.
pub const MAX_DECODE_SIDE: u32 = 4096;
/// A 4096 x 4096 RGBA decode is 64 MiB; nothing legitimate needs more.
pub const MAX_DECODE_ALLOC: u64 = 64 * 1024 * 1024;

/// Image formats the API accepts, from magic bytes (never from the declared type).
pub fn sniff_format(bytes: &[u8]) -> Option<image::ImageFormat> {
    if bytes.starts_with(b"\xff\xd8\xff") {
        Some(image::ImageFormat::Jpeg)
    } else if bytes.starts_with(b"\x89PNG\r\n\x1a\n") {
        Some(image::ImageFormat::Png)
    } else {
        None
    }
}

/// Decodes a JPEG or PNG within fixed dimension and allocation limits. Other formats, even
/// ones the `image` crate could guess, are rejected before any decoder runs.
pub fn decode_limited(bytes: &[u8]) -> Result<image::DynamicImage, String> {
    let format = sniff_format(bytes).ok_or("expected a JPEG or PNG image")?;
    let mut reader = image::ImageReader::with_format(std::io::Cursor::new(bytes), format);
    let mut limits = image::Limits::default();
    limits.max_image_width = Some(MAX_DECODE_SIDE);
    limits.max_image_height = Some(MAX_DECODE_SIDE);
    limits.max_alloc = Some(MAX_DECODE_ALLOC);
    reader.limits(limits);
    reader.decode().map_err(|e| e.to_string())
}

/// Crops `bbox` (x, y, width, height in pixels) grown by `pad` (fraction of each side, e.g. 0.08)
/// on every edge, clamped to the image. Returns `None` for an empty or non-finite box.
pub fn crop_with_padding(image: &RgbImage, bbox: [f32; 4], pad: f32) -> Option<RgbImage> {
    let (x, y, width, height) = padded_box(image, bbox, pad)?;
    Some(image::imageops::crop_imm(image, x, y, width, height).to_image())
}

/// Padded crop rectangle as `(x, y, width, height)` in photo pixels.
fn padded_box(image: &RgbImage, bbox: [f32; 4], pad: f32) -> Option<(u32, u32, u32, u32)> {
    if bbox.iter().any(|v| !v.is_finite()) || bbox[2] <= 0.0 || bbox[3] <= 0.0 {
        return None;
    }
    let (iw, ih) = (image.width() as f32, image.height() as f32);
    let x0 = (bbox[0] - bbox[2] * pad).floor().clamp(0.0, iw);
    let y0 = (bbox[1] - bbox[3] * pad).floor().clamp(0.0, ih);
    let x1 = (bbox[0] + bbox[2] * (1.0 + pad)).ceil().clamp(0.0, iw);
    let y1 = (bbox[1] + bbox[3] * (1.0 + pad)).ceil().clamp(0.0, ih);
    if x1 - x0 < 1.0 || y1 - y0 < 1.0 {
        return None;
    }
    Some((x0 as u32, y0 as u32, (x1 - x0) as u32, (y1 - y0) as u32))
}

/// Grey used outside the mask so the embedder sees a neutral background.
pub const CUTOUT_BACKGROUND: image::Rgb<u8> = image::Rgb([128, 128, 128]);

/// Masked crop of `bbox` (photo pixels, `[x, y, w, h]`) padded like `crop_with_padding`.
///
/// `mask` may be lower resolution than the photo as long as it covers the whole frame with the
/// same aspect ratio; it is sampled nearest-neighbour over the crop region and thresholded at
/// 128 (1 for legacy automatic SAM bitmaps). Pixels outside the mask become
/// [`CUTOUT_BACKGROUND`]; the rest keep their colour.
pub fn cutout(image: &RgbImage, mask: &GrayImage, bbox: [f32; 4], pad: f32) -> Option<RgbImage> {
    if mask.width() == 0 || mask.height() == 0 {
        return None;
    }
    let (x, y, width, height) = padded_box(image, bbox, pad)?;
    let threshold = if mask.as_raw().iter().all(|&value| value <= 1) {
        1
    } else {
        128
    };
    let mut out = RgbImage::from_pixel(width, height, CUTOUT_BACKGROUND);
    let scale_x = f64::from(mask.width()) / f64::from(image.width());
    let scale_y = f64::from(mask.height()) / f64::from(image.height());
    let last_x = mask.width() - 1;
    let last_y = mask.height() - 1;
    let mut has_foreground = false;
    for (dx, dy, pixel) in out.enumerate_pixels_mut() {
        let mx = ((f64::from(x + dx) + 0.5) * scale_x).floor() as u32;
        let my = ((f64::from(y + dy) + 0.5) * scale_y).floor() as u32;
        if mask.get_pixel(mx.min(last_x), my.min(last_y))[0] >= threshold {
            *pixel = *image.get_pixel(x + dx, y + dy);
            has_foreground = true;
        }
    }
    has_foreground.then_some(out)
}

/// Exact square resize used for both local tensors and remote RGB transport.
/// Already-sized crops are preserved byte-for-byte on the worker.
pub fn resize_for_embedding(crop: &RgbImage, side: u32) -> std::borrow::Cow<'_, RgbImage> {
    if crop.width() == side && crop.height() == side {
        std::borrow::Cow::Borrowed(crop)
    } else {
        std::borrow::Cow::Owned(image::imageops::resize(
            crop,
            side,
            side,
            FilterType::CatmullRom,
        ))
    }
}

/// Rounded ImageNet mean colour used for letterbox padding before normalization.
pub const LETTERBOX_BACKGROUND: image::Rgb<u8> = image::Rgb([124, 116, 104]);

pub fn fit_dimensions(image: &RgbImage, longest: u32) -> (u32, u32) {
    let scale = f64::from(longest) / f64::from(image.width().max(image.height()).max(1));
    (
        (f64::from(image.width()) * scale).round().max(1.) as u32,
        (f64::from(image.height()) * scale).round().max(1.) as u32,
    )
}

/// Aspect-preserving resize centred on a mean-coloured square.
pub fn letterbox(image: &RgbImage, side: u32) -> RgbImage {
    letterbox_with_fill(image, side, LETTERBOX_BACKGROUND.0)
}

pub fn letterbox_with_fill(image: &RgbImage, side: u32, fill: [u8; 3]) -> RgbImage {
    let (width, height) = fit_dimensions(image, side);
    let resized = image::imageops::resize(image, width, height, FilterType::CatmullRom);
    let mut out = RgbImage::from_pixel(side, side, image::Rgb(fill));
    image::imageops::replace(
        &mut out,
        &resized,
        i64::from((side - width) / 2),
        i64::from((side - height) / 2),
    );
    out
}

/// Resizes to `EMBED_SIDE` square and writes CHW floats normalized with ImageNet statistics
/// into `out` (length `3 * EMBED_SIDE * EMBED_SIDE`).
pub fn normalize_into(crop: &RgbImage, out: &mut [f32], side_px: u32) {
    let side = side_px as usize;
    debug_assert_eq!(out.len(), 3 * side * side);
    let source = resize_for_embedding(crop, side_px);
    for (x, y, pixel) in source.enumerate_pixels() {
        for channel in 0..3 {
            out[channel * side * side + y as usize * side + x as usize] =
                (f32::from(pixel[channel]) / 255.0 - IMAGENET_MEAN[channel])
                    / IMAGENET_STD[channel];
        }
    }
}

/// Letterbox with the rounded model mean, then normalize CHW using that model's statistics.
pub fn normalize_with_stats(
    crop: &RgbImage,
    out: &mut [f32],
    side_px: u32,
    mean: [f32; 3],
    std: [f32; 3],
) {
    let fill = mean.map(|v| (v * 255.).round().clamp(0., 255.) as u8);
    let (width, height) = fit_dimensions(crop, side_px);
    let resized = image::imageops::resize(crop, width, height, FilterType::CatmullRom);
    normalize_letterbox(&resized, out, side_px, mean, std, fill);
}

pub(crate) fn normalize_letterbox(
    resized: &RgbImage,
    out: &mut [f32],
    side_px: u32,
    mean: [f32; 3],
    std: [f32; 3],
    background: [u8; 3],
) {
    let side = side_px as usize;
    assert!(side_px > 0 && resized.width() > 0 && resized.height() > 0);
    assert_eq!(out.len(), 3 * side * side);
    for channel in 0..3 {
        out[channel * side * side..(channel + 1) * side * side]
            .fill((f32::from(background[channel]) / 255. - mean[channel]) / std[channel]);
    }
    let (left, top) = (
        (side_px - resized.width()) / 2,
        (side_px - resized.height()) / 2,
    );
    for (x, y, pixel) in resized.enumerate_pixels() {
        for channel in 0..3 {
            out[channel * side * side + (top + y) as usize * side + (left + x) as usize] =
                (f32::from(pixel[channel]) / 255.0 - mean[channel]) / std[channel];
        }
    }
}

/// Seven deterministic index views, or just the original when augmentation is disabled.
/// Occlusion keeps sqrt(0.7) of each edge; the far view loses detail at a 48 px longest edge.
/// This helper is used only by index jobs; queries still embed once per crop.
pub fn index_augmentations(image: &RgbImage, enabled: bool) -> Vec<(&'static str, RgbImage)> {
    let mut views = vec![("original", image.clone())];
    if !enabled {
        return views;
    }
    let (width, height) = image.dimensions();
    let ratio = 0.7_f64.sqrt();
    let cw = (f64::from(width) * ratio).round().max(1.) as u32;
    let ch = (f64::from(height) * ratio).round().max(1.) as u32;
    let (fw, fh) = fit_dimensions(image, width.max(height).min(48));
    let small = image::imageops::resize(image, fw, fh, FilterType::CatmullRom);
    views.extend([
        ("rotate90", image::imageops::rotate90(image)),
        ("rotate180", image::imageops::rotate180(image)),
        ("rotate270", image::imageops::rotate270(image)),
        (
            "occlude_tl",
            image::imageops::crop_imm(image, 0, 0, cw, ch).to_image(),
        ),
        (
            "occlude_br",
            image::imageops::crop_imm(image, width - cw, height - ch, cw, ch).to_image(),
        ),
        (
            "far48",
            image::imageops::resize(&small, width, height, FilterType::CatmullRom),
        ),
    ]);
    views
}

/// L2-normalizes in place; a zero vector is left unchanged.
pub fn l2_normalize(vector: &mut [f32]) {
    let norm = vector.iter().map(|v| v * v).sum::<f32>().sqrt();
    if norm > 0.0 && norm.is_finite() {
        vector.iter_mut().for_each(|v| *v /= norm);
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    fn png(width: u32, height: u32) -> Vec<u8> {
        let mut bytes = Vec::new();
        RgbImage::new(width, height)
            .write_to(
                &mut std::io::Cursor::new(&mut bytes),
                image::ImageFormat::Png,
            )
            .unwrap();
        bytes
    }

    #[test]
    fn sniffs_only_jpeg_and_png() {
        assert_eq!(sniff_format(&png(2, 2)), Some(image::ImageFormat::Png));
        assert_eq!(
            sniff_format(b"\xff\xd8\xff\xe0rest"),
            Some(image::ImageFormat::Jpeg)
        );
        assert_eq!(sniff_format(b"RIFF\0\0\0\0WEBPVP8 "), None);
        assert_eq!(sniff_format(b"GIF89a"), None);
        assert_eq!(sniff_format(b""), None);
    }

    #[test]
    fn decode_limited_enforces_formats_and_dimensions() {
        assert!(decode_limited(&png(8, 8)).is_ok());
        assert!(decode_limited(b"RIFF\0\0\0\0WEBPVP8 ").is_err());
        assert!(decode_limited(b"not an image").is_err());
        assert!(decode_limited(&png(MAX_DECODE_SIDE + 1, 1)).is_err());
        assert!(decode_limited(&png(MAX_DECODE_SIDE, 1)).is_ok());
    }

    #[test]
    fn padding_grows_box_and_clamps_to_image() {
        let image = RgbImage::new(100, 100);
        let crop = crop_with_padding(&image, [20., 20., 50., 50.], 0.08).unwrap();
        assert_eq!((crop.width(), crop.height()), (58, 58));
        let edge = crop_with_padding(&image, [0., 0., 100., 100.], 0.08).unwrap();
        assert_eq!((edge.width(), edge.height()), (100, 100));
    }

    #[test]
    fn rejects_empty_or_nonfinite_boxes() {
        let image = RgbImage::new(10, 10);
        assert!(crop_with_padding(&image, [0., 0., 0., 5.], 0.08).is_none());
        assert!(crop_with_padding(&image, [f32::NAN, 0., 5., 5.], 0.08).is_none());
        assert!(crop_with_padding(&image, [50., 50., 5., 5.], 0.0).is_none());
    }

    #[test]
    fn normalizes_with_imagenet_statistics() {
        let crop = RgbImage::from_pixel(8, 8, image::Rgb([255, 0, 128]));
        let mut out = vec![0.0; 3 * 224 * 224];
        normalize_into(&crop, &mut out, EMBED_SIDE);
        assert!((out[0] - (1.0 - 0.485) / 0.229).abs() < 1e-4);
        assert!((out[224 * 224] - (0.0 - 0.456) / 0.224).abs() < 1e-4);
        assert!((out[2 * 224 * 224 + 5] - (128.0 / 255.0 - 0.406) / 0.225).abs() < 1e-3);
    }

    #[test]
    fn cutout_keeps_foreground_and_paints_background_grey() {
        let image = RgbImage::from_pixel(16, 16, image::Rgb([10, 20, 30]));
        let mut mask = image::GrayImage::new(16, 16);
        for (x, _y, pixel) in mask.enumerate_pixels_mut() {
            *pixel = image::Luma([if x < 8 { 128 } else { 127 }]);
        }
        let cut = cutout(&image, &mask, [0., 0., 16., 16.], 0.0).unwrap();
        assert_eq!(*cut.get_pixel(3, 3), image::Rgb([10, 20, 30]));
        assert_eq!(*cut.get_pixel(12, 12), CUTOUT_BACKGROUND);
    }

    #[test]
    fn cutout_matches_padded_crop_dimensions() {
        let image = RgbImage::new(100, 100);
        let mask = image::GrayImage::from_pixel(25, 25, image::Luma([255]));
        let bbox = [20., 20., 50., 50.];
        let cut = cutout(&image, &mask, bbox, 0.08).unwrap();
        let plain = crop_with_padding(&image, bbox, 0.08).unwrap();
        assert_eq!((cut.width(), cut.height()), (plain.width(), plain.height()));
    }

    #[test]
    fn cutout_upscales_low_resolution_mask() {
        let image = RgbImage::from_pixel(16, 16, image::Rgb([200, 100, 50]));
        for foreground in [1, 255] {
            let mask = image::GrayImage::from_fn(4, 4, |x, _| {
                image::Luma([if x < 2 { foreground } else { 0 }])
            });
            let cut = cutout(&image, &mask, [0., 0., 16., 16.], 0.0).unwrap();
            assert_eq!(*cut.get_pixel(0, 0), image::Rgb([200, 100, 50]));
            assert_eq!(*cut.get_pixel(7, 15), image::Rgb([200, 100, 50]));
            assert_eq!(*cut.get_pixel(8, 0), CUTOUT_BACKGROUND);
            assert_eq!(*cut.get_pixel(15, 15), CUTOUT_BACKGROUND);
        }
    }

    #[test]
    fn cutout_rejects_empty_or_out_of_bounds_boxes() {
        let image = RgbImage::new(10, 10);
        let mask = image::GrayImage::from_pixel(5, 5, image::Luma([255]));
        assert!(cutout(&image, &mask, [0., 0., 0., 5.], 0.08).is_none());
        assert!(cutout(&image, &mask, [f32::NAN, 0., 5., 5.], 0.08).is_none());
        assert!(cutout(&image, &mask, [50., 50., 5., 5.], 0.0).is_none());
    }

    #[test]
    fn l2_normalize_gives_unit_norm_and_keeps_zero() {
        let mut v = vec![3.0, 4.0];
        l2_normalize(&mut v);
        assert!((v[0] - 0.6).abs() < 1e-6 && (v[1] - 0.8).abs() < 1e-6);
        let mut z = vec![0.0; 3];
        l2_normalize(&mut z);
        assert_eq!(z, vec![0.0; 3]);
    }

    #[test]
    fn letterbox_preserves_tall_wide_square_geometry_and_mean_padding() {
        let colour = image::Rgb([255, 0, 128]);
        for (width, height, left, top, content_width, content_height) in [
            (20, 40, 4, 0, 8, 16),
            (40, 20, 0, 4, 16, 8),
            (20, 20, 0, 0, 16, 16),
        ] {
            let image = RgbImage::from_pixel(width, height, colour);
            let mut out = vec![0.0; 3 * 16 * 16];
            normalize_with_stats(&image, &mut out, 16, IMAGENET_MEAN, IMAGENET_STD);
            for y in 0..16 {
                for x in 0..16 {
                    let inside = x >= left
                        && x < left + content_width
                        && y >= top
                        && y < top + content_height;
                    let expected = if inside { colour.0 } else { [124, 116, 104] };
                    for c in 0..3 {
                        let normalized =
                            (f32::from(expected[c]) / 255.0 - IMAGENET_MEAN[c]) / IMAGENET_STD[c];
                        assert!(
                            (out[c * 256 + y * 16 + x] - normalized).abs() < 1e-5,
                            "{width}x{height}: wrong pixel at {x},{y} channel {c}"
                        );
                    }
                }
            }
        }
    }

    #[test]
    fn siglip_letterbox_uses_model_mean_and_half_normalization() {
        let crop = RgbImage::from_pixel(4, 8, image::Rgb([255, 0, 128]));
        let mut output = vec![0.; 3 * 8 * 8];
        normalize_with_stats(&crop, &mut output, 8, [0.5; 3], [0.5; 3]);
        for c in 0..3 {
            assert!((output[c * 64] - (128.0_f32 / 255.0 - 0.5) / 0.5).abs() < 1e-6);
            assert!(
                (output[c * 64 + 3] - (f32::from([255_u8, 0, 128][c]) / 255.0 - 0.5) / 0.5).abs()
                    < 1e-6
            );
        }
    }

    #[test]
    fn index_augmentation_is_deterministic_and_preserves_view_identity() {
        let image = RgbImage::from_fn(100, 200, |x, y| image::Rgb([x as u8, y as u8, 42]));
        let variants = index_augmentations(&image, true);
        assert_eq!(variants, index_augmentations(&image, true));
        assert_eq!(variants.len(), 7);
        assert_eq!(index_augmentations(&image, false).len(), 1);
    }

    #[test]
    fn letterbox_is_square_and_centred() {
        let out = letterbox(&RgbImage::from_pixel(100, 50, image::Rgb([0, 0, 0])), 224);
        assert_eq!(out.dimensions(), (224, 224));
        assert_eq!(*out.get_pixel(0, 0), LETTERBOX_BACKGROUND);
        assert_eq!(*out.get_pixel(112, 112), image::Rgb([0, 0, 0]));
    }
}
