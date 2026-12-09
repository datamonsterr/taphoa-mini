//! Recognition scan endpoints: `POST /v1/recognition/scans` and
//! `GET /v1/recognition/scans/{scanId}` (architecture 5.3, contract createScan
//! and getScan).
use crate::{
    ApiError, ApiResult, AppState,
    auth::{Actor, permissions::Action},
    bad_request, busy,
    error::ValidJson,
    images::{ImageRow, MAX_IMAGE_REQUEST_BYTES},
    multipart_error, no_model,
    recognition::{feedback, service as pipeline, service::CandidateDisplay},
    storage::ObjectStore,
};
use axum::{
    Json, Router,
    extract::{
        DefaultBodyLimit, Multipart, Path, State,
        multipart::{Field, MultipartRejection},
    },
    http::StatusCode,
    routing::{get, post},
};
use chrono::Utc;
use std::{
    sync::Arc,
    time::{Duration, Instant},
};
use taphoa_recognition::ocr::{DocumentSignal, OcrError};
use tower_http::limit::RequestBodyLimitLayer;
use uuid::Uuid;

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

struct ScanRequest {
    image: Option<Vec<u8>>,
    image_id: Option<Uuid>,
    mode: pipeline::ScanMode,
    purpose: pipeline::ScanPurpose,
    top_k: u8,
}

/// Field order rules: the inference slot is taken by the caller before the
/// body here is read; exactly one of `image` or `image_id` is required.
async fn parse_request(multipart: Result<Multipart, MultipartRejection>) -> ApiResult<ScanRequest> {
    let mut multipart = multipart.map_err(|_| bad_request())?;
    let mut image: Option<Vec<u8>> = None;
    let mut image_id: Option<Uuid> = None;
    let mut mode = None;
    let mut purpose = None;
    let mut top_k = None;
    while let Some(mut field) = multipart.next_field().await.map_err(multipart_error)? {
        match field.name() {
            Some("image") if image.is_none() && image_id.is_none() => {
                let declared = field.content_type().map(str::to_owned);
                if let Some(value) = &declared
                    && !matches!(
                        declared_mime(value).as_deref(),
                        Some("image/jpeg" | "image/png")
                    )
                {
                    return Err(unsupported_media_type());
                }
                let mut bytes = Vec::new();
                while let Some(chunk) = field.chunk().await.map_err(multipart_error)? {
                    if bytes.len().saturating_add(chunk.len()) > MAX_IMAGE_REQUEST_BYTES {
                        return Err(ApiError::new(
                            StatusCode::PAYLOAD_TOO_LARGE,
                            "payload_too_large",
                            "image upload too large",
                        ));
                    }
                    bytes.extend_from_slice(&chunk);
                }
                if bytes.is_empty() {
                    return Err(bad_request());
                }
                image = Some(bytes);
            }
            Some("image_id") if image_id.is_none() && image.is_none() => {
                image_id = Some(
                    read_text(&mut field, 64)
                        .await?
                        .parse()
                        .map_err(|_| ApiError::validation_failed("image_id must be a UUID"))?,
                );
            }
            Some("mode") if mode.is_none() => {
                mode = Some(
                    pipeline::ScanMode::parse(&read_text(&mut field, 16).await?)
                        .ok_or_else(bad_request)?,
                );
            }
            Some("purpose") if purpose.is_none() => {
                purpose = Some(
                    pipeline::ScanPurpose::parse(&read_text(&mut field, 16).await?)
                        .ok_or_else(bad_request)?,
                );
            }
            Some("top_k") if top_k.is_none() => {
                let parsed: u8 = match read_text(&mut field, 4).await?.parse() {
                    Ok(value) if (1..=5).contains(&value) => value,
                    _ => return Err(top_k_error()),
                };
                top_k = Some(parsed);
            }
            _ => return Err(bad_request()),
        }
    }
    if image.is_none() && image_id.is_none() {
        return Err(bad_request());
    }
    Ok(ScanRequest {
        image,
        image_id,
        mode: mode.unwrap_or(pipeline::ScanMode::Multi),
        purpose: purpose.unwrap_or(pipeline::ScanPurpose::Checkout),
        top_k: top_k.unwrap_or(4),
    })
}

fn unsupported_media_type() -> ApiError {
    ApiError::new(
        StatusCode::UNSUPPORTED_MEDIA_TYPE,
        "unsupported_media_type",
        "expected a JPEG or PNG image",
    )
}

fn top_k_error() -> ApiError {
    ApiError::validation_failed("top_k must be between 1 and 5")
}

/// MIME type without parameters, lowercased.
fn declared_mime(value: &str) -> Option<String> {
    value
        .split(';')
        .next()
        .map(|part| part.trim().to_ascii_lowercase())
}

async fn read_text(field: &mut Field<'_>, limit: usize) -> ApiResult<String> {
    let mut bytes = Vec::new();
    while let Some(chunk) = field.chunk().await.map_err(multipart_error)? {
        if bytes.len().saturating_add(chunk.len()) > limit {
            return Err(bad_request());
        }
        bytes.extend_from_slice(&chunk);
    }
    std::str::from_utf8(&bytes)
        .map(str::to_owned)
        .map_err(|_| bad_request())
}

/// JPEG/PNG magic bytes; other formats belong to `POST /v1/images`.
fn sniff_image(bytes: &[u8]) -> Option<(&'static str, &'static str)> {
    match taphoa_recognition::crop::sniff_format(bytes)? {
        image::ImageFormat::Jpeg => Some(("image/jpeg", "jpg")),
        image::ImageFormat::Png => Some(("image/png", "png")),
        _ => None,
    }
}

fn unavailable(message: &'static str) -> ApiError {
    ApiError::new(StatusCode::SERVICE_UNAVAILABLE, "unavailable", message)
}

fn object_key(extension: &str) -> String {
    format!(
        "images/{}/{}.{}",
        Utc::now().format("%Y/%m"),
        Uuid::new_v4(),
        extension
    )
}

async fn record_original(
    storage: &dyn ObjectStore,
    repository: &dyn crate::images::ImageRepository,
    actor: &Actor,
    purpose: pipeline::ScanPurpose,
    bytes: &[u8],
) -> ApiResult<ImageRow> {
    let Some((content_type, extension)) = sniff_image(bytes) else {
        return Err(unsupported_media_type());
    };
    let row = ImageRow {
        id: Uuid::new_v4(),
        object_key: object_key(extension),
        content_type: content_type.into(),
        byte_size: bytes.len() as i64,
        purpose: purpose.as_str().into(),
    };
    storage
        .put(&row.object_key, content_type, bytes.to_vec())
        .await
        .map_err(pipeline::storage_failure)?;
    if let Err(error) = repository.insert(&row, actor).await {
        if let Err(cleanup) = storage.delete(&row.object_key).await {
            tracing::error!(%cleanup, "failed to delete object after image insert failure");
        }
        return Err(pipeline::database_failure(error));
    }
    Ok(row)
}

async fn delete_quietly(storage: &dyn ObjectStore, keys: &[String], reason: &'static str) {
    for key in keys {
        if let Err(error) = storage.delete(key).await {
            tracing::error!(%error, reason);
        }
    }
}

async fn required_with_optional<R, O>(
    required: impl std::future::Future<Output = ApiResult<R>>,
    optional: impl std::future::Future<Output = ApiResult<Option<O>>>,
) -> ApiResult<(R, Option<O>)> {
    tokio::pin!(required, optional);
    let (required, optional) = tokio::select! {
        result = &mut optional => (required.await, Some(result)),
        result = &mut required => (result, tokio::time::timeout(std::time::Duration::ZERO, optional).await.ok()),
    };
    let optional = match optional {
        Some(Ok(value)) => value,
        Some(Err(error)) => {
            tracing::warn!(status = %error.status, "optional document detector unavailable; skipping signal");
            None
        }
        None => {
            tracing::warn!("optional document detector still loading; skipping signal");
            None
        }
    };
    Ok((required?, optional))
}

/// Tail budget for the optional document signal when its detector is already loaded.
pub(crate) const DOCUMENT_WARM_BUDGET: std::time::Duration = std::time::Duration::from_millis(50);
/// Budget when the detector had to load for this request (first scan after deploy or idle
/// unload). It covers the lazy OCR load plus detection and stays far below the request budget.
pub(crate) const DOCUMENT_COLD_BUDGET: std::time::Duration = std::time::Duration::from_secs(2);

fn document_budget(cold: bool) -> std::time::Duration {
    if cold {
        DOCUMENT_COLD_BUDGET
    } else {
        DOCUMENT_WARM_BUDGET
    }
}

type DocumentTask = tokio::task::JoinHandle<
    Result<taphoa_recognition::ocr::DocumentSignal, taphoa_recognition::ocr::OcrError>,
>;

/// Wait at most `budget` for the document signal, degrading to the absent signal on
/// detector failure or overload rather than delaying a checkout scan.
async fn settle_document(
    task: Option<DocumentTask>,
    budget: std::time::Duration,
) -> taphoa_recognition::ocr::DocumentSignal {
    let Some(task) = task else {
        return pipeline::no_document();
    };
    match tokio::time::timeout(budget, task).await {
        Ok(Ok(Ok(signal))) => signal,
        _ => {
            tracing::warn!(
                budget_ms = budget.as_millis() as u64,
                "optional document signal failed or exceeded its tail budget"
            );
            pipeline::no_document()
        }
    }
}

async fn create_scan(
    State(state): State<AppState>,
    actor: Actor,
    multipart: Result<Multipart, MultipartRejection>,
) -> ApiResult<(StatusCode, Json<pipeline::ScanResponse>)> {
    let wall = Instant::now();
    crate::ratelimit::enforce(
        &state,
        &format!("scan:{}:{}", actor.store_id, actor.member_id),
        state.rate_limits.scan_per_minute,
        std::time::Duration::from_secs(60),
        "scans",
    )
    .await?;
    // Cheap early rejection while the slot is taken; the permit itself is only held around
    // the blocking segment + embed work below, so storage and database I/O of other scans
    // is never serialized behind it (architecture 5.3).
    if state.inference_slots.available_permits() == 0 {
        return Err(busy());
    }
    // Let optional OCR loading overlap required families, with no additional wait
    // once SAM and DINO are ready. A cold/failed OCR family cannot veto checkout.
    let required = async { tokio::try_join!(state.model_segmenter(), state.model_embedder()) };
    let ((segmenter, embedder), text_detector) =
        required_with_optional(required, state.model_text_detector()).await?;
    let (segmenter, embedder, vector_index) = match (
        segmenter,
        embedder,
        state.vector_index.as_ref().map(Arc::clone),
    ) {
        (Some(segmenter), Some(embedder), Some(vector_index)) => {
            (segmenter, embedder, vector_index)
        }
        _ => return Err(no_model()),
    };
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
    let request = parse_request(multipart).await?;
    let read_ms = wall.elapsed().as_millis() as u64;
    match request.purpose {
        pipeline::ScanPurpose::Enrollment => actor.require(Action::EnrollProduct)?,
        pipeline::ScanPurpose::Checkout => actor.require(Action::Sell)?,
    }
    let (image_bytes, existing) = match &request.image {
        Some(bytes) => (bytes.clone(), None),
        None => {
            let image_id = request
                .image_id
                .filter(|_| request.image.is_none())
                .ok_or_else(bad_request)?;
            let row = repository
                .get(image_id, actor.store_id)
                .await
                .map_err(pipeline::database_failure)?
                .ok_or_else(|| {
                    ApiError::new(StatusCode::NOT_FOUND, "not_found", "image not found")
                })?;
            (
                storage
                    .get(&row.object_key)
                    .await
                    .map_err(pipeline::storage_failure)?,
                Some(row),
            )
        }
    };
    // Only JPEG and PNG reach the decoders, whatever the declared content type said.
    if sniff_image(&image_bytes).is_none() {
        return Err(unsupported_media_type());
    }
    // Taken before anything is stored, so a busy slot leaves no orphan original behind.
    let permit = state
        .inference_slots
        .clone()
        .try_acquire_owned()
        .map_err(|_| busy())?;
    let config = state.recognition;
    let block_embedder = embedder.clone();
    let block_segmenter = segmenter.clone();
    let mode = request.mode;
    let pipeline_bytes = image_bytes.clone();
    // Storing the original (a bucket round trip) overlaps with inference.
    let record = async {
        match existing {
            Some(row) => Ok(row),
            None => {
                record_original(
                    storage.as_ref(),
                    repository.as_ref(),
                    &actor,
                    request.purpose,
                    &image_bytes,
                )
                .await
            }
        }
    };
    // Native OCR retains admission on success; request cancellation releases it
    // and stops the next cooperative inference stage.
    let permit = crate::inference::admit(permit);
    let detector_permit = permit.clone();
    // Decided before the task starts: a cold detector loads inside the task.
    let document_budget = document_budget(state.document_detector_cold());
    let document_task = text_detector.map(|detector| {
        let bytes = image_bytes.clone();
        crate::inference::spawn_blocking(move || {
            let _permit = detector_permit;
            if let Some(control) = taphoa_recognition::work::current() {
                control.check()?;
            }
            detector.document_signal(&bytes)
        })
    });
    let inference = crate::inference::spawn_blocking(move || {
        let _permit = permit;
        pipeline::block_pipeline(
            &*block_segmenter,
            &*block_embedder,
            &pipeline_bytes,
            mode,
            config.max_detections,
        )
    });
    let record = async {
        let started = Instant::now();
        let row = record.await;
        (row, started.elapsed().as_millis() as u64)
    };
    let (original, inference) = tokio::join!(record, inference);
    let (original, original_ms) = original;
    let original = original?;
    let work: pipeline::BlockingResult = match inference {
        Ok(Ok(work)) => work,
        Ok(Err(pipeline::StageError::Remote(error))) => {
            return Err(crate::remote_models::api_error(error));
        }
        Ok(Err(pipeline::StageError::InvalidImage(_))) => {
            return Err(ApiError::validation_failed("could not decode the image"));
        }
        Ok(Err(pipeline::StageError::Inference(error))) => {
            tracing::error!(%error, "recognition inference failed");
            return Err(ApiError::internal());
        }
        Err(error) => {
            tracing::error!(%error, "scan task failed");
            return Err(ApiError::internal());
        }
    };
    // Detection overlaps SAM. Bound any tail latency, degrading to the absent signal
    // on detector failure/overload rather than delaying a checkout scan.
    let document = settle_document(document_task, document_budget).await;
    // The primary lookup and any optional tight-view lookup are each batched.
    let search_wall = Instant::now();
    let multi_checkout =
        mode == pipeline::ScanMode::Multi && request.purpose == pipeline::ScanPurpose::Checkout;
    let display_limit = usize::from(request.top_k);
    let lookup_limit = if multi_checkout {
        display_limit.max(2)
    } else {
        display_limit
    };
    let embeddings: Vec<_> = work
        .detections
        .iter()
        .map(|detection| detection.embedding.as_slice())
        .collect();
    let mut search = vector_index
        .search_for_scan(
            &pool,
            actor.store_id,
            embedder.model(),
            &embeddings,
            lookup_limit,
        )
        .await
        .map_err(|error| {
            crate::error::log_anyhow_error!(error, &error, "vector search failed");
            ApiError::internal()
        })?;
    pipeline::resolve_legacy_matches(
        &work,
        &mut search,
        actor.store_id,
        embedder.clone(),
        &state,
        request.purpose,
        lookup_limit,
    )
    .await;
    let mut search_ms = search_wall.elapsed().as_secs_f64() * 1000.0;
    let crop_geometry: Vec<_> = work
        .detections
        .iter()
        .map(|detection| pipeline::crop_geometry(detection, &work.image))
        .collect();
    let scan_image = work.image.clone();
    let mut refined = if multi_checkout {
        let mut hits = search.hits.clone();
        pipeline::refine_partial_views(
            work.image,
            &work.detections,
            &mut hits,
            actor.store_id,
            embedder.clone(),
            vector_index.as_ref(),
            &state,
        )
        .await;
        Some(hits)
    } else {
        None
    };
    if search.catalog.serving_gallery && !embeddings.is_empty() {
        let gallery_wall = Instant::now();
        let gallery = state
            .gallery_cache
            .load_epoch(
                &pool,
                actor.store_id,
                embedder.model(),
                search.catalog.epoch,
            )
            .await
            .map_err(|error| {
                crate::error::log_anyhow_error!(error, &error, "recognition gallery load failed");
                ApiError::internal()
            })?;
        if gallery.dim == embedder.dim() {
            let queries: Vec<_> = embeddings
                .iter()
                .map(|embedding| embedding.to_vec())
                .collect();
            let truncated: Vec<_> = crop_geometry
                .iter()
                .map(|&geometry| multi_checkout && geometry == 0.0)
                .collect();
            let scoring_gallery = gallery.clone();
            let gallery_hits = tokio::task::spawn_blocking(move || {
                let queries: Vec<_> = queries.iter().map(Vec::as_slice).collect();
                scoring_gallery.score_batch_with_floor(
                    &queries,
                    &truncated,
                    lookup_limit,
                    None,
                    config.match_floor,
                )
            })
            .await
            .map_err(|error| {
                tracing::error!(%error, "recognition gallery scoring failed");
                ApiError::internal()
            })?;
            pipeline::merge_gallery_hits(
                &mut search,
                refined.as_deref_mut(),
                &pool,
                &gallery,
                gallery_hits,
            )
            .await
            .map_err(pipeline::database_failure)?;
        }
        search_ms += gallery_wall.elapsed().as_secs_f64() * 1000.0;
    }
    let gallery_epoch = search.catalog.epoch;
    let policy_id = search.catalog.policy_id;
    let gate = multi_checkout
        && state.system1.enabled()
        && state
            .system1
            .basket_gate(embedder.model(), &work.detections, &search);
    let system1_gallery = gate.then(|| search.catalog.gallery_acceptance.clone());
    let mut rated = pipeline::rate_detections(
        work.detections,
        crop_geometry,
        search,
        refined,
        display_limit,
        request.purpose,
        config,
    );
    let (system1, mut foreground_rejected) = match system1_gallery {
        Some(gallery) => {
            state
                .system1
                .rerank_scan(
                    super::system1::scan::ScanInputs {
                        state: &state,
                        pool: &pool,
                        store: actor.store_id,
                        model: embedder.model(),
                        index: vector_index.as_ref(),
                        image: scan_image,
                        gallery: &gallery,
                    },
                    &mut rated,
                )
                .await
        }
        None => (state.system1.skipped(), Vec::new()),
    };
    let (ordered, suppressed, masks) = tokio::task::spawn_blocking(move || {
        let (mut ordered, mut suppressed) = pipeline::arrange_display_order(rated);
        suppressed.append(&mut foreground_rejected);
        let masks = ordered
            .iter_mut()
            .map(pipeline::RatedDetection::encode_mask)
            .collect::<Result<Vec<_>, _>>()?;
        Ok::<_, ApiError>((ordered, suppressed, masks))
    })
    .await
    .map_err(|error| {
        tracing::error!(%error, "scan detection preparation failed");
        ApiError::internal()
    })??;
    // Crop thumbnails reach the bucket once; only object keys are persisted.
    // A bucket round trip costs ~0.85 s on Railway, a third of the 3 s budget, and the phone
    // only needs the thumbnails after it has rendered the lines. They upload concurrently in
    // the background while the scan is persisted; a failure is logged and the row's
    // presigned URL will 404 (thumbnails are cosmetic, labels live in the database).
    let crop_keys: Vec<String> = ordered.iter().map(|_| object_key("jpg")).collect();
    let uploads: Vec<(String, Vec<u8>)> = ordered
        .iter()
        .zip(&crop_keys)
        .map(|(detection, key)| (key.clone(), detection.thumbnail.clone()))
        .collect();
    let upload_task = {
        let storage = Arc::clone(&storage);
        tokio::spawn(async move {
            let results = futures_util::future::join_all(
                uploads
                    .iter()
                    .map(|(key, bytes)| storage.put(key, "image/jpeg", bytes.clone())),
            )
            .await;
            let failed = results.iter().filter(|result| result.is_err()).count();
            if failed > 0 {
                tracing::error!(failed, "crop thumbnail uploads failed");
            }
            failed
        })
    };
    let detections_persist: Vec<pipeline::PersistDetection> = ordered
        .iter()
        .zip(&crop_keys)
        .map(|(detection, key)| pipeline::PersistDetection {
            id: Uuid::new_v4(),
            proposal_id: Uuid::new_v4(),
            bbox: detection.bbox,
            score: detection.score,
            area: detection.area,
            crop_key: key.clone(),
            thumbnail_bytes: detection.thumbnail.len(),
            embedding: detection.embedding.clone(),
            class: detection.class,
            candidates: detection
                .candidates
                .iter()
                .map(|c| c.snapshot.clone())
                .collect(),
            observation: detection.observation.clone(),
        })
        .collect();
    let mut timings_ms = pipeline::timings_value(
        work.segment_ms,
        work.embed_ms,
        search_ms,
        wall.elapsed().as_secs_f64() * 1000.0,
    );
    // Keep the signal in the existing scan snapshot; render_scan exposes it at the
    // contract's top level and removes this internal timing entry.
    timings_ms["document"] = serde_json::to_value(document).map_err(|_| ApiError::internal())?;
    let persist_started = Instant::now();
    let persisted = match pipeline::persist_scan(
        &pool,
        &actor,
        pipeline::ScanDraft {
            image_id: original.id,
            mode: request.mode,
            purpose: request.purpose,
            embedder_model: embedder.model().to_owned(),
            segmenter_model: segmenter.model().to_owned(),
            wall_time_ms: wall.elapsed().as_millis().try_into().unwrap_or(u64::MAX),
            timings_ms: timings_ms.clone(),
            gallery_epoch,
            policy_id,
            system1,
        },
        &detections_persist,
        &suppressed,
    )
    .await
    {
        Ok(result) => result,
        Err(error) => {
            // Wait for the in-flight uploads, then remove them: nothing references them.
            let cleanup_storage = Arc::clone(&storage);
            let cleanup_keys = crop_keys.clone();
            tokio::spawn(async move {
                let _ = upload_task.await;
                delete_quietly(
                    cleanup_storage.as_ref(),
                    &cleanup_keys,
                    "failed to delete crop thumbnails after scan insert failure",
                )
                .await;
            });
            return Err(pipeline::database_failure(error));
        }
    };
    let scan_id = persisted.id;
    let display: Vec<pipeline::DetectionDisplay> = ordered
        .into_iter()
        .zip(crop_keys)
        .zip(detections_persist)
        .zip(masks)
        .map(
            |(((detection, crop_key), stored), mask)| pipeline::DetectionDisplay {
                id: stored.id,
                proposal_id: Some(stored.proposal_id),
                bbox: detection.bbox,
                score: detection.score,
                crop_key: Some(crop_key),
                mask,
                class: detection.class,
                candidates: detection.candidates,
            },
        )
        .collect();
    let scan = pipeline::ScanDisplay {
        id: scan_id,
        store_id: actor.store_id,
        original,
        mode: request.mode,
        purpose: request.purpose,
        segmenter: segmenter.model().to_owned(),
        embedder: embedder.model().to_string(),
        catalog_version: persisted.catalog_version,
        gallery_epoch: persisted.gallery_epoch,
        policy_id: persisted.policy_id,
        timings_ms,
        created_at: persisted.created_at,
        detections: display,
    };
    let response = pipeline::render_scan(storage.as_ref(), state.image_url_ttl, scan).await?;
    let (segment_ms, embed_ms, search_ms, total_ms) = (
        work.segment_ms.round() as u64,
        work.embed_ms.round() as u64,
        search_ms.round() as u64,
        wall.elapsed().as_millis() as u64,
    );
    tracing::info!(
        scan_id = %scan_id,
        detections = response.detections.len(),
        segment_ms,
        embed_ms,
        search_ms,
        read_ms,
        original_ms,
        persist_ms = persist_started.elapsed().as_millis() as u64,
        total_ms,
        "recognition scan complete"
    );
    Ok((StatusCode::CREATED, Json(response)))
}

fn bbox_of(value: &[f32]) -> ApiResult<[f32; 4]> {
    <[f32; 4]>::try_from(value).map_err(|_| ApiError::internal())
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

#[cfg(test)]
mod optional_tests {
    use super::*;
    #[tokio::test]
    async fn failed_or_slow_ocr_does_not_delay_ready_scan_models() {
        let result = required_with_optional(async { Ok(42) }, async {
            Err::<Option<()>, _>(crate::busy())
        })
        .await
        .unwrap();
        assert_eq!(result, (42, None));
        let result = tokio::time::timeout(
            std::time::Duration::from_millis(50),
            required_with_optional(
                async { Ok(42) },
                std::future::pending::<ApiResult<Option<()>>>(),
            ),
        )
        .await
        .unwrap()
        .unwrap();
        assert_eq!(result, (42, None));
    }
}

#[cfg(test)]
mod document_budget_tests {
    use super::*;
    use taphoa_recognition::ocr::DocumentSignal;

    fn slow_task(delay_ms: u64) -> Option<DocumentTask> {
        Some(tokio::task::spawn_blocking(move || {
            std::thread::sleep(std::time::Duration::from_millis(delay_ms));
            Ok(DocumentSignal {
                detected: true,
                score: 0.9,
                text_lines: 12,
                line_boxes: vec![],
            })
        }))
    }

    #[test]
    fn cold_detector_gets_a_larger_bounded_budget() {
        assert_eq!(document_budget(false), DOCUMENT_WARM_BUDGET);
        assert_eq!(document_budget(true), DOCUMENT_COLD_BUDGET);
        assert!(DOCUMENT_COLD_BUDGET > DOCUMENT_WARM_BUDGET);
        assert!(DOCUMENT_COLD_BUDGET <= std::time::Duration::from_secs(3));
    }

    #[tokio::test]
    async fn warm_budget_drops_a_slow_signal_but_cold_budget_waits() {
        let warm = settle_document(slow_task(200), document_budget(false)).await;
        assert!(!warm.detected);
        let cold = settle_document(slow_task(200), document_budget(true)).await;
        assert!(cold.detected);
        let fast = settle_document(slow_task(0), document_budget(false)).await;
        assert!(fast.detected);
    }

    #[tokio::test]
    async fn cold_state_reflects_local_ocr_holder_load() {
        let mut state = AppState::default();
        assert!(!state.document_detector_cold());
        state.models.ocr = Some(crate::model_holder::ModelHolder::new(
            "ocr",
            std::time::Duration::ZERO,
            || anyhow::bail!("not loadable in this test"),
        ));
        assert!(state.document_detector_cold());
    }
}
