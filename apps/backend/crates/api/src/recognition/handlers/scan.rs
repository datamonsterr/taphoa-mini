use super::request::{delete_quietly, object_key, parse_request, record_original};
use super::request::{sniff_image, unavailable, unsupported_media_type};
use super::{DOCUMENT_COLD_BUDGET, DOCUMENT_WARM_BUDGET};
use crate::auth::Actor;
use crate::auth::permissions::Action;
use crate::recognition::service as pipeline;
use crate::{ApiError, ApiResult, AppState, bad_request, busy, no_model};
use axum::Json;
use axum::extract::multipart::MultipartRejection;
use axum::extract::{Multipart, State};
use axum::http::StatusCode;
use std::sync::Arc;
use std::time::Instant;
use uuid::Uuid;

pub(super) async fn required_with_optional<R, O>(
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

pub(super) fn document_budget(cold: bool) -> std::time::Duration {
    if cold {
        DOCUMENT_COLD_BUDGET
    } else {
        DOCUMENT_WARM_BUDGET
    }
}

pub(super) type DocumentTask = tokio::task::JoinHandle<
    Result<taphoa_recognition::ocr::DocumentSignal, taphoa_recognition::ocr::OcrError>,
>;

/// Wait at most `budget` for the document signal, degrading to the absent signal on
/// detector failure or overload rather than delaying a checkout scan.
pub(super) async fn settle_document(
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

pub(super) async fn create_scan(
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
                    crate::recognition::system1::scan::ScanInputs {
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

pub(super) fn bbox_of(value: &[f32]) -> ApiResult<[f32; 4]> {
    <[f32; 4]>::try_from(value).map_err(|_| ApiError::internal())
}
