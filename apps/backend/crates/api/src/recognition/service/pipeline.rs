use super::CROP_PADDING;
use super::partial_views::is_truncated;
use crate::recognition::classify;
use image::imageops::FilterType;
use image::{GrayImage, RgbImage};
use serde::Serialize;
use std::sync::Arc;
use taphoa_recognition::crop::{crop_with_padding, cutout};
use taphoa_recognition::{Embedder, Segmenter};

const THUMBNAIL_QUALITY: u8 = 80;
const THUMBNAIL_MAX_SIDE: u32 = 256;

#[derive(Debug, Clone, Copy, PartialEq, Eq, Serialize)]
#[serde(rename_all = "lowercase")]
pub(crate) enum ScanMode {
    Single,
    Multi,
}
impl ScanMode {
    pub(crate) fn as_str(self) -> &'static str {
        match self {
            Self::Single => "single",
            Self::Multi => "multi",
        }
    }
    pub(crate) fn parse(value: &str) -> Option<Self> {
        match value {
            "single" => Some(Self::Single),
            "multi" => Some(Self::Multi),
            _ => None,
        }
    }
}

#[derive(Debug, Clone, Copy, PartialEq, Eq, Serialize)]
#[serde(rename_all = "lowercase")]
pub(crate) enum ScanPurpose {
    Checkout,
    Enrollment,
}
impl ScanPurpose {
    pub(crate) fn as_str(self) -> &'static str {
        match self {
            Self::Checkout => "checkout",
            Self::Enrollment => "enrollment",
        }
    }
    pub(crate) fn parse(value: &str) -> Option<Self> {
        match value {
            "checkout" => Some(Self::Checkout),
            "enrollment" => Some(Self::Enrollment),
            _ => None,
        }
    }
}

#[derive(Debug, thiserror::Error)]
pub(crate) enum StageError {
    #[error(transparent)]
    Remote(taphoa_recognition::wire::RemoteError),
    #[error("invalid image: {0}")]
    InvalidImage(String),
    #[error("inference failed: {0}")]
    Inference(String),
}

pub(crate) struct BlockedDetection {
    pub bbox: [f32; 4],
    pub score: f32,
    pub area: u32,
    pub embedding: Vec<f32>,
    pub thumbnail: Vec<u8>,
    pub(super) mask: Option<GrayImage>,
}

pub(crate) struct BlockingResult {
    pub image: Arc<RgbImage>,
    pub detections: Vec<BlockedDetection>,
    pub segment_ms: f64,
    pub embed_ms: f64,
}

/// Runs on the blocking thread pool while the inference permit is held:
/// segment, crop every proposal, embed all crops in one call and
/// encode the crop thumbnails.
pub(crate) fn block_pipeline(
    segmenter: &dyn Segmenter,
    embedder: &dyn Embedder,
    image_bytes: &[u8],
    mode: ScanMode,
    max_detections: usize,
) -> Result<BlockingResult, StageError> {
    let started = std::time::Instant::now();
    let decoded = decode_rgb(image_bytes)?;
    let mut segments: Vec<_> = segmenter
        .segment_with_masks(image_bytes, taphoa_recognition::work::current().as_ref())
        .map_err(|error| match error {
            taphoa_recognition::SegmentError::InvalidImage(_) => {
                StageError::InvalidImage(error.to_string())
            }
            taphoa_recognition::SegmentError::Remote(error) => StageError::Remote(error),
            taphoa_recognition::SegmentError::Cancelled(_) => {
                StageError::Remote(taphoa_recognition::wire::RemoteError {
                    status: 503,
                    message: "request deadline exceeded".into(),
                })
            }
            other => StageError::Inference(other.to_string()),
        })?
        .into_iter()
        .filter(|(_, mask)| mask.is_some() || segmenter.supports_box_proposals())
        .collect();
    let segment_ms = started.elapsed().as_secs_f64() * 1000.0;
    let chosen = match mode {
        ScanMode::Multi => {
            // Keep the strongest boxes when the segmenter reports more than we accept.
            segments.sort_by(|(a, _), (b, _)| b.score.total_cmp(&a.score));
            segments.truncate(max_detections);
            segments
        }
        ScanMode::Single => {
            let (width, height) = decoded.dimensions();
            let boxes: Vec<_> = segments
                .iter()
                .map(|(segment, _)| segment.clone())
                .collect();
            classify::pick_single(&boxes, width, height)
                .and_then(|chosen| segments.into_iter().find(|(segment, _)| *segment == chosen))
                .into_iter()
                .collect()
        }
    };
    let started_embed = std::time::Instant::now();
    let mut picks = Vec::with_capacity(chosen.len());
    for (segment, mask) in chosen {
        let crop = match &mask {
            Some(mask) => cutout(&decoded, mask, segment.bbox, CROP_PADDING),
            None => crop_with_padding(&decoded, segment.bbox, 0.),
        };
        let Some(crop) = crop else {
            continue;
        };
        picks.push(((segment, mask), crop));
    }
    let thumbnails: Result<Vec<Vec<u8>>, StageError> = picks
        .iter()
        .map(|(.., crop)| encode_thumbnail(crop).map_err(|e| StageError::Inference(e.to_string())))
        .collect();
    let thumbnails = thumbnails?;
    // One embedding call for all crops; ownership moves instead of copying.
    let (segments, crops): (Vec<_>, Vec<_>) = picks.into_iter().unzip();
    let vectors: Vec<Vec<f32>> =
        crate::inference::embed_crops(embedder, &crops).map_err(|error| match error {
            taphoa_recognition::EmbedError::Remote(error) => StageError::Remote(error),
            taphoa_recognition::EmbedError::Cancelled(_) => {
                StageError::Remote(taphoa_recognition::wire::RemoteError {
                    status: 503,
                    message: "request deadline exceeded".into(),
                })
            }
            error => StageError::Inference(error.to_string()),
        })?;
    if vectors.len() != segments.len() {
        return Err(StageError::Inference("incomplete crop embeddings".into()));
    }
    drop(crops);
    let embed_ms = started_embed.elapsed().as_secs_f64() * 1000.0;
    Ok(BlockingResult {
        image: Arc::new(decoded),
        detections: std::iter::zip(segments, std::iter::zip(vectors, thumbnails))
            .map(
                |((segment, mask), (embedding, thumbnail))| BlockedDetection {
                    bbox: segment.bbox,
                    score: segment.score,
                    area: segment.area,
                    embedding,
                    thumbnail,
                    mask,
                },
            )
            .collect(),
        segment_ms,
        embed_ms,
    })
}

/// Decodes the original photo within the same limits segmentation uses.
pub(super) fn decode_rgb(bytes: &[u8]) -> Result<RgbImage, StageError> {
    taphoa_recognition::crop::decode_limited(bytes)
        .map(|image| image.to_rgb8())
        .map_err(StageError::InvalidImage)
}

/// JPEG quality 80, longest side at most 256 (architecture 5.3).
pub(crate) fn encode_thumbnail(crop: &RgbImage) -> Result<Vec<u8>, image::ImageError> {
    let long_side = crop.width().max(crop.height());
    let thumbnail = if long_side > THUMBNAIL_MAX_SIDE {
        let scale = f64::from(THUMBNAIL_MAX_SIDE) / f64::from(long_side);
        image::imageops::resize(
            crop,
            (f64::from(crop.width()) * scale).round().max(1.0) as u32,
            (f64::from(crop.height()) * scale).round().max(1.0) as u32,
            FilterType::Triangle,
        )
    } else {
        image::imageops::resize(crop, crop.width(), crop.height(), FilterType::Triangle)
    };
    let mut bytes = Vec::new();
    let mut encoder =
        image::codecs::jpeg::JpegEncoder::new_with_quality(&mut bytes, THUMBNAIL_QUALITY);
    encoder.encode_image(&thumbnail)?;
    Ok(bytes)
}

pub(crate) fn crop_geometry(detection: &BlockedDetection, image: &RgbImage) -> f32 {
    let [_, _, width, height] = detection.bbox;
    if is_truncated(detection, image) {
        0.0
    } else {
        width.min(height) / width.max(height)
    }
}

pub(crate) fn no_document() -> taphoa_recognition::ocr::DocumentSignal {
    taphoa_recognition::ocr::DocumentSignal {
        detected: false,
        score: 0.,
        text_lines: 0,
        line_boxes: vec![],
    }
}
