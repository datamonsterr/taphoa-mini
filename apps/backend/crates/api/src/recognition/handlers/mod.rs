//! Recognition scan endpoints: `POST /v1/recognition/scans` and
//! `GET /v1/recognition/scans/{scanId}` (architecture 5.3, contract createScan
//! and getScan).

mod request;
mod scan;

use self::request::{declared_mime, sniff_image, unavailable, unsupported_media_type};
use self::scan::{bbox_of, create_scan};
use crate::auth::Actor;
use crate::auth::permissions::Action;
use crate::error::ValidJson;
use crate::images::MAX_IMAGE_REQUEST_BYTES;
use crate::recognition::feedback;
use crate::recognition::service as pipeline;
use crate::recognition::service::CandidateDisplay;
use crate::{ApiError, ApiResult, AppState, bad_request, multipart_error};
use axum::extract::multipart::MultipartRejection;
use axum::extract::{DefaultBodyLimit, Multipart, Path, State};
use axum::http::StatusCode;
use axum::routing::{get, post};
use axum::{Json, Router};
use std::sync::Arc;
use std::time::{Duration, Instant};
use taphoa_recognition::ocr::{DocumentSignal, OcrError};
use tower_http::limit::RequestBodyLimitLayer;
use uuid::Uuid;

/// Tail budget for the optional document signal when its detector is already loaded.
pub(crate) const DOCUMENT_WARM_BUDGET: std::time::Duration = std::time::Duration::from_millis(50);
/// Budget when the detector had to load for this request (first scan after deploy or idle
/// unload). It covers the lazy OCR load plus detection and stays far below the request budget.
pub(crate) const DOCUMENT_COLD_BUDGET: std::time::Duration = std::time::Duration::from_secs(2);

const MAX_PROBE_IMAGE_BYTES: usize = 512 * 1024;
const MAX_PROBE_REQUEST_BYTES: usize = MAX_PROBE_IMAGE_BYTES + 64 * 1024;

pub(crate) fn router() -> Router<AppState> {
    Router::new()
        .route(
            "/v1/recognition/document-probes",
            post(probe_document)
                .layer::<_, std::convert::Infallible>(DefaultBodyLimit::max(
                    MAX_PROBE_REQUEST_BYTES,
                ))
                .layer(RequestBodyLimitLayer::new(MAX_PROBE_REQUEST_BYTES)),
        )
        .route(
            "/v1/recognition/scans",
            post(create_scan)
                .layer::<_, std::convert::Infallible>(DefaultBodyLimit::max(
                    MAX_IMAGE_REQUEST_BYTES,
                ))
                .layer(RequestBodyLimitLayer::new(MAX_IMAGE_REQUEST_BYTES)),
        )
        .route("/v1/recognition/scans/{scanId}", get(get_scan))
        .route(
            "/v1/recognition/scans/{scanId}/feedback",
            post(record_feedback),
        )
        .route("/v1/recognition/warm", post(super::warm::warm))
}

/// A low-rate preview still only needs text detection, with no persisted artifacts.
#[tracing::instrument(name = "recognition.document_probe", skip_all, fields(member_id = %actor.member_id))]
async fn probe_document(
    State(state): State<AppState>,
    actor: Actor,
    multipart: Result<Multipart, MultipartRejection>,
) -> ApiResult<Json<DocumentSignal>> {
    let wall = Instant::now();
    actor.require(Action::Sell)?;
    let decision = state
        .rate_limiter
        .hit(
            &format!("document_probe:{}:{}", actor.store_id, actor.member_id),
            40,
            Duration::from_secs(60),
        )
        .await
        .map_err(|error| {
            tracing::error!(%error, "document probe rate limiter failed");
            unavailable("rate limiter unavailable")
        })?;
    if !decision.allowed {
        return Err(ApiError::too_many_requests(decision.retry_after_secs));
    }
    let detector = state.model_text_detector().await?.ok_or_else(|| {
        ApiError::new(
            StatusCode::SERVICE_UNAVAILABLE,
            "ocr_unavailable",
            "text detector not configured",
        )
    })?;
    let mut multipart = multipart.map_err(|_| bad_request())?;
    let mut image = None;
    while let Some(mut field) = multipart.next_field().await.map_err(multipart_error)? {
        if field.name() != Some("image") || image.is_some() {
            return Err(bad_request());
        }
        if let Some(value) = field.content_type()
            && !matches!(
                declared_mime(value).as_deref(),
                Some("image/jpeg" | "image/png")
            )
        {
            return Err(unsupported_media_type());
        }
        let mut bytes = Vec::new();
        while let Some(chunk) = field.chunk().await.map_err(multipart_error)? {
            if bytes.len().saturating_add(chunk.len()) > MAX_PROBE_IMAGE_BYTES {
                return Err(ApiError::new(
                    StatusCode::PAYLOAD_TOO_LARGE,
                    "payload_too_large",
                    "document probe image exceeds 512 KB",
                ));
            }
            bytes.extend_from_slice(&chunk);
        }
        if bytes.is_empty() {
            return Err(bad_request());
        }
        if sniff_image(&bytes).is_none() {
            return Err(unsupported_media_type());
        }
        image = Some(bytes);
    }
    let bytes = image.ok_or_else(bad_request)?;
    let Ok(permit) = state.probe_slots.clone().try_acquire_owned() else {
        return Ok(Json(DocumentSignal {
            detected: false,
            score: 0.,
            text_lines: 0,
            line_boxes: vec![],
        }));
    };
    let inference_started = Instant::now();
    let _permit = permit;
    let signal = crate::inference::spawn_blocking(move || {
        if let Some(control) = taphoa_recognition::work::current() {
            control.check()?;
        }
        detector.document_signal(&bytes)
    })
    .await
    .map_err(|error| {
        tracing::error!(%error, "document probe task failed");
        ApiError::internal()
    })?
    .map_err(|error| match error {
        OcrError::Remote(error) => crate::remote_models::api_error(error),
        OcrError::Cancelled(_) => crate::busy(),
        OcrError::InvalidImage(_) => ApiError::new(
            StatusCode::UNPROCESSABLE_ENTITY,
            "validation_failed",
            "could not decode the image",
        ),
        error => {
            tracing::error!(%error, "document probe inference failed");
            ApiError::internal()
        }
    })?;
    tracing::info!(
        detected = signal.detected,
        text_lines = signal.text_lines,
        detect_ms = inference_started.elapsed().as_millis() as u64,
        total_ms = wall.elapsed().as_millis() as u64,
        "document probe complete"
    );
    Ok(Json(signal))
}

async fn get_scan(
    State(state): State<AppState>,
    actor: Actor,
    Path(raw_id): Path<String>,
) -> ApiResult<Json<pipeline::ScanResponse>> {
    let scan_id: Uuid = raw_id
        .parse()
        .map_err(|_| ApiError::validation_failed("scanId must be a UUID"))?;
    let storage = state
        .storage
        .as_ref()
        .map(Arc::clone)
        .ok_or_else(|| unavailable("storage not configured"))?;
    let pool = state
        .postgres
        .clone()
        .ok_or_else(|| unavailable("postgres not configured"))?;
    let repository = state
        .image_repository
        .as_ref()
        .map(Arc::clone)
        .ok_or_else(|| unavailable("postgres not configured"))?;
    // Store-scoped query: another store's scan reads as not found.
    let Some(row) = pipeline::load_scan(&pool, scan_id, actor.store_id).await? else {
        return Err(ApiError::not_found());
    };
    let stored = pipeline::load_detections(&pool, scan_id).await?;
    let original = repository
        .get(row.image_id, actor.store_id)
        .await
        .map_err(pipeline::database_failure)?
        .ok_or_else(|| ApiError::new(StatusCode::NOT_FOUND, "not_found", "image not found"))?;
    let mut product_ids: Vec<Uuid> = stored
        .iter()
        .flat_map(|detection| detection.candidates.iter().map(|c| c.product_id))
        .collect::<Vec<_>>();
    product_ids.sort_unstable();
    product_ids.dedup();
    let products = pipeline::product_metadata(&pool, actor.store_id, product_ids)
        .await
        .map_err(pipeline::database_failure)?;
    let detections: Vec<pipeline::DetectionDisplay> = stored
        .into_iter()
        .map(
            |detection| -> Result<pipeline::DetectionDisplay, ApiError> {
                Ok(pipeline::DetectionDisplay {
                    id: detection.id,
                    proposal_id: detection.proposal_id,
                    bbox: bbox_of(&detection.bbox)?,
                    score: detection.score,
                    crop_key: detection.crop_key,
                    mask: None,
                    class: detection.class,
                    candidates: detection
                        .candidates
                        .into_iter()
                        .map(|snapshot| CandidateDisplay {
                            thumbnail_key: products
                                .get(&snapshot.product_id)
                                .and_then(|info| info.thumbnail_key.clone()),
                            snapshot,
                        })
                        .collect(),
                })
            },
        )
        .collect::<Result<Vec<_>, _>>()?;
    let scan = pipeline::ScanDisplay {
        id: scan_id,
        store_id: actor.store_id,
        original,
        mode: row.mode,
        purpose: row.purpose,
        segmenter: row.segmenter,
        embedder: row.embedder,
        catalog_version: row.catalog_version,
        gallery_epoch: row.gallery_epoch,
        policy_id: row.policy_id,
        timings_ms: row.timings_ms,
        created_at: row.created_at,
        detections,
    };
    let response = pipeline::render_scan(storage.as_ref(), state.image_url_ttl, scan).await?;
    Ok(Json(response))
}

async fn record_feedback(
    State(state): State<AppState>,
    actor: Actor,
    Path(scan_id): Path<String>,
    ValidJson(mut input): ValidJson<feedback::FeedbackInput>,
) -> ApiResult<(StatusCode, Json<feedback::RecordedFeedback>)> {
    actor.require(Action::Sell)?;
    input.scan_id = scan_id
        .parse()
        .map_err(|_| ApiError::validation_failed("scanId must be a UUID"))?;
    input.source = feedback::FeedbackSource::UiEdit;
    let mut conn = crate::auth::data::pool(&state)?.acquire().await?;
    let result =
        feedback::record_feedback_event(&mut conn, actor.store_id, actor.member_id, input).await?;
    let status = if result.replayed {
        StatusCode::OK
    } else {
        StatusCode::CREATED
    };
    Ok((status, Json(result)))
}

// Keep the existing test module paths.
#[cfg(test)]
include!("tests.rs");
