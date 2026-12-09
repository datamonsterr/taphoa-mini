use super::super::gallery_cache::partial_view_boost;
use super::CROP_PADDING;
use super::{BlockedDetection, BlockingResult, MAX_EXTRA_VIEWS_PER_SCAN, ScanPurpose};
use crate::AppState;
use crate::model_holder::ModelLease;
use crate::recognition::classify;
use crate::recognition::classify::MatchClass;
use crate::vector::{ScanSearch, VectorHit, VectorIndex};
use image::RgbImage;
use std::collections::HashSet;
use std::sync::Arc;
use std::time::{Duration, Instant};
use taphoa_recognition::Embedder;
use taphoa_recognition::crop::{crop_with_padding, cutout};
use taphoa_recognition::work::WorkControl;
use uuid::Uuid;

const LEGACY_LOOKUP_BUDGET: Duration = Duration::from_millis(900);
const PERSIST_RESERVE_MS: u64 = 250;

pub(super) fn is_truncated(detection: &BlockedDetection, image: &RgbImage) -> bool {
    let [x, y, width, height] = detection.bbox;
    let edge = (image.width().min(image.height()) as f32 * 0.01).max(2.0);
    x <= edge
        || y <= edge
        || x + width >= image.width() as f32 - edge
        || y + height >= image.height() as f32 - edge
        || (detection.area as f32) < 0.35 * width * height
        || width.min(height) <= 0.25 * width.max(height)
}

pub(super) fn partial_view_deadline(
    now: Instant,
    budget: Duration,
    request: Option<Instant>,
) -> Option<Instant> {
    let mut deadline = now.checked_add(budget)?;
    if let Some(request) = request {
        deadline = deadline.min(request.checked_sub(Duration::from_millis(PERSIST_RESERVE_MS))?);
    }
    (deadline > now).then_some(deadline)
}

/// Legacy catalog vectors include background. Try the padded rectangle for uncertain
/// proposals, retaining masked evidence as competition and leaving clear matches alone.
pub(crate) async fn resolve_legacy_matches(
    work: &BlockingResult,
    search: &mut ScanSearch,
    store_id: Uuid,
    embedder: ModelLease<dyn Embedder>,
    state: &AppState,
    purpose: ScanPurpose,
    limit: usize,
) {
    let (Some(index), Some(pool)) = (&state.vector_index, &state.postgres) else {
        return;
    };
    let config = state.recognition;
    let matched = |hits: &[VectorHit]| {
        config.classify_candidate(
            hits.first().map(|hit| hit.similarity),
            hits.get(1).map(|hit| hit.similarity),
            purpose == ScanPurpose::Enrollment,
            None,
        ) == MatchClass::Matched
    };
    let mut pending: Vec<_> = work
        .detections
        .iter()
        .zip(&search.hits)
        .enumerate()
        .filter(|(_, (_, hits))| !hits.is_empty() && !matched(hits))
        .map(|(position, (detection, _))| (position, detection.area, detection.bbox))
        .collect();
    if pending.is_empty() {
        return;
    }
    pending.sort_by_key(|&(_, area, _)| std::cmp::Reverse(area));
    pending.truncate(MAX_EXTRA_VIEWS_PER_SCAN);
    let Some(deadline) = partial_view_deadline(
        Instant::now(),
        LEGACY_LOOKUP_BUDGET,
        crate::inference::current_deadline(),
    ) else {
        return;
    };
    let Ok(permit) = state.inference_slots.clone().try_acquire_owned() else {
        return;
    };
    let permit = crate::inference::admit(permit);
    let model = embedder.model().to_owned();
    let image = work.image.clone();
    let control = WorkControl::new(deadline);
    let task = crate::inference::spawn_blocking(move || {
        let _permit = permit;
        let (positions, crops): (Vec<_>, Vec<_>) = pending
            .into_iter()
            .take_while(|_| control.check().is_ok())
            .filter_map(|(position, _, bbox)| {
                crop_with_padding(&image, bbox, CROP_PADDING).map(|crop| (position, crop))
            })
            .unzip();
        let vectors = embedder.embed_crops_with_control(&crops, &control).ok()?;
        (positions.len() == vectors.len()).then_some((positions, vectors))
    });
    let result = tokio::time::timeout_at(deadline.into(), async {
        let (positions, vectors) = task.await.ok()??;
        let queries: Vec<_> = vectors.iter().map(Vec::as_slice).collect();
        let legacy = index
            .search_for_scan(pool, store_id, &model, &queries, limit)
            .await
            .ok()?;
        Some((positions, legacy))
    })
    .await;
    let Ok(Some((positions, legacy))) = result else {
        return;
    };
    if search.catalog.epoch != legacy.catalog.epoch {
        return;
    }
    for (position, legacy_hits) in positions.into_iter().zip(legacy.hits) {
        if !matched(&legacy_hits) {
            continue;
        }
        let primary = &mut search.hits[position];
        let mut combined = primary.clone();
        for legacy in legacy_hits {
            if let Some(hit) = combined
                .iter_mut()
                .find(|hit| hit.product_id == legacy.product_id)
            {
                hit.similarity = hit.similarity.max(legacy.similarity);
            } else {
                combined.push(legacy);
            }
        }
        combined.sort_unstable_by(|a, b| {
            b.similarity
                .total_cmp(&a.similarity)
                .then_with(|| a.product_id.cmp(&b.product_id))
        });
        if matched(&combined) {
            combined.truncate(limit);
            *primary = combined;
        }
    }
    let existing: HashSet<_> = search
        .catalog
        .products
        .iter()
        .map(|product| product.id)
        .collect();
    search.catalog.products.extend(
        legacy
            .catalog
            .products
            .into_iter()
            .filter(|product| !existing.contains(&product.id)),
    );
}

/// Optional checkout refinement. Only SKUs supported by the padded view can gain score.
pub(crate) async fn refine_partial_views(
    image: Arc<RgbImage>,
    detections: &[BlockedDetection],
    hits: &mut [Vec<VectorHit>],
    store_id: Uuid,
    embedder: ModelLease<dyn Embedder>,
    index: &dyn VectorIndex,
    state: &AppState,
) {
    let config = state.recognition;
    let budget = Duration::from_millis(config.second_pass_budget_ms);
    let Some(deadline) =
        partial_view_deadline(Instant::now(), budget, crate::inference::current_deadline())
    else {
        return;
    };
    let mut selected: Vec<_> = detections
        .iter()
        .zip(hits.iter())
        .enumerate()
        .filter_map(|(position, (detection, first_view))| {
            let top = first_view.first().map(|hit| hit.similarity);
            let runner = first_view.get(1).map(|hit| hit.similarity);
            let ambiguous = classify::classify(
                top,
                runner,
                config.match_threshold,
                config.match_margin,
                config.match_floor,
            ) == MatchClass::Ambiguous
                || top
                    .zip(runner)
                    .is_some_and(|(top, runner)| top - runner < config.match_margin);
            let priority = u8::from(is_truncated(detection, &image)) + u8::from(ambiguous);
            (priority > 0).then_some((position, priority, detection.score, detection.bbox))
        })
        .collect();
    selected.sort_by(|(_, priority_a, score_a, _), (_, priority_b, score_b, _)| {
        priority_b
            .cmp(priority_a)
            .then_with(|| score_b.total_cmp(score_a))
    });
    selected.truncate(MAX_EXTRA_VIEWS_PER_SCAN);
    let selected: Vec<_> = selected
        .into_iter()
        .filter_map(|(position, _, _, bbox)| {
            Some((position, bbox, detections[position].mask.clone()?))
        })
        .collect();
    // A tight view can only help if at least one selected proposal has a supported SKU.
    if Instant::now() >= deadline
        || !selected.iter().any(|(position, ..)| {
            hits[*position]
                .first()
                .is_some_and(|hit| hit.similarity >= config.match_floor)
        })
    {
        return;
    }
    let Ok(permit) = state.inference_slots.clone().try_acquire_owned() else {
        return;
    };
    let permit = crate::inference::admit(permit);
    let model = embedder.model().to_owned();
    let control = WorkControl::new(deadline);
    let task = crate::inference::spawn_blocking(move || {
        let _permit = permit;
        if let Some(request) = taphoa_recognition::work::current() {
            request.check().ok()?;
        }
        let (positions, crops): (Vec<_>, Vec<_>) = selected
            .into_iter()
            .take_while(|_| control.check().is_ok())
            .filter_map(|(position, bbox, mask)| {
                cutout(&image, &mask, bbox, 0.0).map(|crop| (position, crop))
            })
            .unzip();
        if crops.is_empty() || control.check().is_err() {
            return None;
        }
        let vectors = embedder.embed_crops_with_control(&crops, &control).ok()?;
        (positions.len() == vectors.len()).then_some((positions, vectors))
    });
    let result = tokio::time::timeout_at(deadline.into(), async {
        let (positions, vectors) = task.await.ok()??;
        if Instant::now() >= deadline {
            return None;
        }
        let queries: Vec<_> = vectors.iter().map(Vec::as_slice).collect();
        let limit = positions
            .iter()
            .map(|&position| hits[position].len())
            .max()?;
        let tight_hits = index
            .search_batch(store_id, &model, &queries, limit)
            .await
            .ok()?;
        (positions.len() == tight_hits.len()).then_some((positions, tight_hits))
    })
    .await;
    let Ok(Some((positions, tight_hits))) = result else {
        return;
    };
    if Instant::now() >= deadline {
        return;
    }
    for (position, tight_view) in positions.into_iter().zip(tight_hits) {
        let primary = &mut hits[position];
        for first in primary.iter_mut() {
            if let Some(tight) = tight_view
                .iter()
                .find(|tight| tight.product_id == first.product_id)
            {
                first.similarity += partial_view_boost(
                    first.similarity,
                    tight.similarity,
                    config.match_floor,
                    true,
                );
            }
        }
        primary.sort_by(|a, b| b.similarity.total_cmp(&a.similarity));
    }
}
