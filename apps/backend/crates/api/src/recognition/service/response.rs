use super::CandidateDisplay;
use super::RatedDetection;
use super::ScanMode;
use super::ScanPurpose;
use super::no_document;
use crate::ApiError;
use crate::images::ImageRow;
use crate::recognition::classify::MatchClass;
use axum::http::StatusCode;
use base64::Engine;
use base64::engine::general_purpose::STANDARD;
use chrono::{DateTime, Utc};
use image::ImageEncoder;
use serde::Serialize;
use serde_json::json;
use std::time::Duration;
use uuid::Uuid;

/// `{segment, embed, search, total}` in rounded milliseconds.
pub(crate) fn timings_value(
    segment_ms: f64,
    embed_ms: f64,
    search_ms: f64,
    total_ms: f64,
) -> serde_json::Value {
    let ms = |value: f64| value.max(0.0).round() as i64;
    json!({"segment": ms(segment_ms), "embed": ms(embed_ms), "search": ms(search_ms), "total": ms(total_ms)})
}

/// Everything a rendered scan response needs.
pub(crate) struct ScanDisplay {
    pub id: Uuid,
    // Kept alongside the other render inputs so callers cannot mix stores.
    #[allow(dead_code)]
    pub store_id: Uuid,
    pub original: ImageRow,
    pub mode: ScanMode,
    pub purpose: ScanPurpose,
    pub segmenter: String,
    pub embedder: String,
    pub catalog_version: i64,
    pub gallery_epoch: i64,
    pub policy_id: Option<i64>,
    pub timings_ms: serde_json::Value,
    pub created_at: DateTime<Utc>,
    pub detections: Vec<DetectionDisplay>,
}

#[derive(Debug, Clone)]
pub(crate) struct DetectionDisplay {
    pub id: Uuid,
    pub proposal_id: Option<Uuid>,
    pub bbox: [f32; 4],
    pub score: f32,
    pub crop_key: Option<String>,
    pub mask: Option<DetectionMaskJson>,
    pub class: MatchClass,
    pub candidates: Vec<CandidateDisplay>,
}

#[derive(Serialize)]
pub(crate) struct ScanResponse {
    id: Uuid,
    image: ImageJson,
    mode: ScanMode,
    purpose: ScanPurpose,
    pipeline: PipelineJson,
    gallery_epoch: i64,
    policy_id: Option<i64>,
    timings_ms: serde_json::Value,
    document: taphoa_recognition::ocr::DocumentSignal,
    pub(crate) detections: Vec<DetectionJson>,
    created_at: DateTime<Utc>,
}

#[derive(Serialize)]
struct ImageJson {
    id: Uuid,
    object_key: String,
    content_type: String,
    byte_size: i64,
    purpose: String,
    url: String,
    url_expires_at: DateTime<Utc>,
}

#[derive(Serialize)]
struct PipelineJson {
    segmenter: String,
    embedder: String,
    catalog_version: i64,
}

#[derive(Serialize)]
pub(crate) struct DetectionJson {
    id: Uuid,
    proposal_id: Option<Uuid>,
    bbox: [f32; 4],
    score: f32,
    crop_url: Option<String>,
    #[serde(skip_serializing_if = "Option::is_none")]
    mask: Option<DetectionMaskJson>,
    #[serde(rename = "match")]
    match_class: MatchClass,
    candidates: Vec<CandidateJson>,
}

#[derive(Debug, Clone, Serialize)]
pub(crate) struct DetectionMaskJson {
    width: u32,
    height: u32,
    png_base64: String,
}

impl RatedDetection {
    pub(crate) fn encode_mask(&mut self) -> Result<Option<DetectionMaskJson>, ApiError> {
        let Some(mask) = self.mask.take() else {
            return Ok(None);
        };
        let (width, height) = mask.dimensions();
        let alpha = image::GrayAlphaImage::from_fn(width, height, |x, y| {
            image::LumaA([255, if mask[(x, y)][0] == 0 { 0 } else { 255 }])
        });
        let mut png = Vec::new();
        image::codecs::png::PngEncoder::new(&mut png)
            .write_image(alpha.as_raw(), width, height, image::ExtendedColorType::La8)
            .map_err(|error| {
                tracing::error!(%error, "detection mask PNG encoding failed");
                ApiError::internal()
            })?;
        Ok(Some(DetectionMaskJson {
            width,
            height,
            png_base64: STANDARD.encode(png),
        }))
    }
}

#[derive(Serialize)]
struct CandidateJson {
    product_id: Uuid,
    similarity: f32,
    name: Option<String>,
    price: i64,
    default_unit_id: Option<Uuid>,
    /// Absent when the product has no primary image; never drifted from
    /// `CandidateSnapshot` (presigning happens at read time).
    #[serde(skip_serializing_if = "Option::is_none")]
    thumbnail_url: Option<String>,
}

pub(crate) fn storage_failure(error: anyhow::Error) -> ApiError {
    tracing::error!(%error, "object storage operation failed");
    ApiError::new(
        StatusCode::BAD_GATEWAY,
        "storage_failure",
        "storage failure",
    )
}

/// Presigns all images and maps every display into the contract JSON.
pub(crate) async fn render_scan(
    storage: &dyn crate::storage::ObjectStore,
    ttl: Duration,
    mut scan: ScanDisplay,
) -> Result<ScanResponse, ApiError> {
    let signed = |key: String| async move {
        storage
            .presign_get(&key, ttl)
            .await
            .map_err(storage_failure)
    };
    let original_url = signed(scan.original.object_key.clone()).await?;
    let mut answer = Vec::with_capacity(scan.detections.len());
    for detection in scan.detections {
        let crop_url = match &detection.crop_key {
            Some(key) => Some(signed(key.clone()).await?.url),
            None => None,
        };
        let mut candidates = Vec::with_capacity(detection.candidates.len());
        for candidate in detection.candidates {
            let thumbnail_url = match &candidate.thumbnail_key {
                Some(key) => Some(signed(key.clone()).await?.url),
                None => None,
            };
            candidates.push(CandidateJson {
                product_id: candidate.snapshot.product_id,
                similarity: candidate.snapshot.similarity,
                name: candidate.snapshot.name,
                price: candidate.snapshot.price,
                default_unit_id: candidate.snapshot.default_unit_id,
                thumbnail_url,
            });
        }
        answer.push(DetectionJson {
            id: detection.id,
            proposal_id: detection.proposal_id,
            bbox: detection.bbox,
            score: detection.score,
            crop_url,
            mask: detection.mask,
            match_class: detection.class,
            candidates,
        });
    }
    let document = scan
        .timings_ms
        .as_object_mut()
        .and_then(|timings| timings.remove("document"))
        .and_then(|value| serde_json::from_value(value).ok())
        .unwrap_or_else(no_document);
    Ok(ScanResponse {
        id: scan.id,
        image: ImageJson {
            id: scan.original.id,
            object_key: scan.original.object_key,
            content_type: scan.original.content_type,
            byte_size: scan.original.byte_size,
            purpose: scan.original.purpose,
            url: original_url.url,
            url_expires_at: original_url.expires_at,
        },
        mode: scan.mode,
        purpose: scan.purpose,
        pipeline: PipelineJson {
            segmenter: scan.segmenter,
            embedder: scan.embedder,
            catalog_version: scan.catalog_version,
        },
        gallery_epoch: scan.gallery_epoch,
        policy_id: scan.policy_id,
        timings_ms: scan.timings_ms,
        document,
        detections: answer,
        created_at: scan.created_at,
    })
}
