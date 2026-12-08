//! Scan pipeline: blocking segmentation/embedding work, candidate lookups,
//! persistence and response rendering. Handlers stay thin; nothing here may
//! block the async runtime or add per-detection database round trips.
use super::{
    bandit::{BanditContext, BanditDecision, BanditMode, BanditPolicy, PresentationAction},
    gallery_cache::{GalleryHit, StoreGallery, partial_view_boost},
    reranker::{self, CandidateFeatures, RerankerWeights, score_candidate},
};
use crate::{
    ApiError, AppState,
    auth::Actor,
    images::ImageRow,
    model_holder::ModelLease,
    recognition::classify::{self, DedupeKey, GalleryAcceptance, MatchClass},
    vector::{ScanSearch, VectorHit, VectorIndex},
};
use axum::http::StatusCode;
use base64::{Engine, engine::general_purpose::STANDARD};
use chrono::{DateTime, Utc};
use image::{GrayImage, ImageEncoder, RgbImage, imageops::FilterType};
use serde::{Deserialize, Serialize};
use serde_json::json;
use sqlx::PgPool;
use std::{
    collections::{HashMap, HashSet},
    sync::Arc,
    time::{Duration, Instant},
};
use taphoa_recognition::{
    Embedder, Segmenter,
    crop::{crop_with_padding, cutout},
    work::WorkControl,
};
use uuid::Uuid;

/// Public segmenter id recorded on scans while phase one runs MobileSAM.
/// Remaining fraction of every crop edge grown before embedding (architecture 5.3).
pub(crate) const CROP_PADDING: f32 = 0.08;
pub(crate) const MAX_EXTRA_VIEWS_PER_SCAN: usize = 4;
const LEGACY_LOOKUP_BUDGET: Duration = Duration::from_millis(900);
const PERSIST_RESERVE_MS: u64 = 250;
const THUMBNAIL_QUALITY: u8 = 80;
const THUMBNAIL_MAX_SIDE: u32 = 256;
const DETECTION_MASK_MAX_SIDE: u32 = 256;
const MAX_WEAK_UNKNOWN_DETECTIONS: usize = 8;
const STRONG_PROPOSAL_SCORE: f32 = 0.95;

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
    mask: Option<GrayImage>,
}

pub(crate) struct BlockingResult {
    pub image: Arc<RgbImage>,
    pub detections: Vec<BlockedDetection>,
    pub segment_ms: f64,
    pub embed_ms: f64,
}

/// Runs on the blocking thread pool while the inference permit is held:
/// segment, crop every box with padding, embed all crops in one call and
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
            None => crop_with_padding(&decoded, segment.bbox, CROP_PADDING),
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

fn is_truncated(detection: &BlockedDetection, image: &RgbImage) -> bool {
    let [x, y, width, height] = detection.bbox;
    let edge = (image.width().min(image.height()) as f32 * 0.01).max(2.0);
    x <= edge
        || y <= edge
        || x + width >= image.width() as f32 - edge
        || y + height >= image.height() as f32 - edge
        || (detection.area as f32) < 0.35 * width * height
        || width.min(height) <= 0.25 * width.max(height)
}

fn partial_view_deadline(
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

/// Decodes the original photo within the same limits segmentation uses.
fn decode_rgb(bytes: &[u8]) -> Result<RgbImage, StageError> {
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

/// The pipeline stores raw product references; the API never stores URLs.
#[derive(Debug, Clone, Serialize, Deserialize, PartialEq)]
pub(crate) struct CandidateSnapshot {
    pub product_id: Uuid,
    pub similarity: f32,
    pub name: Option<String>,
    pub price: i64,
    pub default_unit_id: Option<Uuid>,
}

/// Snapshot plus the presigning inputs captured at scan time.
#[derive(Debug, Clone)]
pub(crate) struct CandidateDisplay {
    pub snapshot: CandidateSnapshot,
    pub thumbnail_key: Option<String>,
}

#[derive(Debug)]
pub(crate) struct RatedDetection {
    pub bbox: [f32; 4],
    pub score: f32,
    pub area: u32,
    pub embedding: Vec<f32>,
    pub thumbnail: Vec<u8>,
    pub class: MatchClass,
    pub candidates: Vec<CandidateDisplay>,
    pub observation: ProposalObservation,
    pub system1_top_sim: f32,
    mask: Option<GrayImage>,
}

#[derive(Deserialize, sqlx::FromRow)]
pub(crate) struct ProductInfo {
    pub name: Option<String>,
    pub price: i64,
    pub unit_id: Option<Uuid>,
    pub thumbnail_key: Option<String>,
}

// Both metadata paths use the same archived-product and store boundaries.
const PRODUCT_INFO_SQL: &str =
    "SELECT p.id, p.name, p.price, u.unit_id, i.object_key AS thumbnail_key
     FROM products p
     LEFT JOIN LATERAL (SELECT pu.id AS unit_id FROM product_units pu
         WHERE pu.product_id = p.id ORDER BY pu.quantity_in_base LIMIT 1) u ON true
     LEFT JOIN LATERAL (SELECT pi.image_id FROM product_images pi
         WHERE pi.product_id = p.id ORDER BY pi.position LIMIT 1) primary_image ON true
     LEFT JOIN images i ON i.id = primary_image.image_id
     WHERE p.store_id = $1 AND NOT p.archived";

pub(crate) async fn product_metadata(
    pool: &PgPool,
    store_id: Uuid,
    product_ids: Vec<Uuid>,
) -> Result<HashMap<Uuid, ProductInfo>, sqlx::Error> {
    if product_ids.is_empty() {
        return Ok(HashMap::new());
    }
    let sql = sqlx::AssertSqlSafe(format!("{PRODUCT_INFO_SQL} AND p.id = ANY($2)"));
    let rows: Vec<ScanProduct> = sqlx::query_as(sql)
        .bind(store_id)
        .bind(product_ids)
        .fetch_all(pool)
        .await?;
    Ok(rows.into_iter().map(|row| (row.id, row.info)).collect())
}

#[derive(Deserialize, sqlx::FromRow)]
struct ScanProduct {
    id: Uuid,
    #[serde(flatten)]
    #[sqlx(flatten)]
    info: ProductInfo,
}

#[derive(Deserialize)]
struct ScanHit {
    ordinality: usize,
    product_id: Uuid,
    similarity: f32,
}

#[derive(Default, Deserialize)]
struct StoreCooccurrence {
    store_cooccurrence: Vec<CooccurrencePair>,
}

#[derive(Deserialize)]
struct CooccurrencePair {
    products: [Uuid; 2],
    signal: f32,
}

#[derive(sqlx::FromRow)]
pub(crate) struct ScanCatalog {
    pub epoch: i64,
    pub serving_gallery: bool,
    pub policy_id: Option<i64>,
    #[sqlx(json(nullable))]
    weights: Option<RerankerWeights>,
    gates: Option<serde_json::Value>,
    bandit_config: Option<serde_json::Value>,
    #[sqlx(json)]
    products: Vec<ScanProduct>,
    #[sqlx(json)]
    hits: Vec<ScanHit>,
    #[sqlx(skip)]
    pub(super) gallery_acceptance: HashMap<Uuid, GalleryAcceptance>,
}

impl ScanCatalog {
    pub(crate) fn into_search(mut self, query_count: usize) -> ScanSearch {
        let mut batch = vec![Vec::new(); query_count];
        for hit in self.hits.drain(..) {
            batch[hit.ordinality - 1].push(VectorHit {
                product_id: hit.product_id,
                similarity: hit.similarity,
            });
        }
        ScanSearch {
            hits: batch,
            catalog: self,
        }
    }
}

pub(crate) fn scan_catalog_sql(hits_query: &str) -> sqlx::AssertSqlSafe<String> {
    let feature_version = reranker::FEATURE_SCHEMA_VERSION;
    sqlx::AssertSqlSafe(format!(
        r#"WITH hits AS MATERIALIZED ({hits_query}), product_info AS (
            {PRODUCT_INFO_SQL} AND p.id IN (SELECT product_id FROM hits)
        )
        SELECT COALESCE(s.epoch, 0) AS epoch, COALESCE(s.is_serving, false) AS serving_gallery,
            p.id AS policy_id, p.weights, p.gates, p.bandit_config,
            COALESCE((SELECT jsonb_agg(to_jsonb(product_info)) FROM product_info), '[]') AS products,
            COALESCE((SELECT jsonb_agg(to_jsonb(hits) ORDER BY ordinality, similarity DESC, product_id)
                      FROM hits WHERE ordinality IS NOT NULL), '[]') AS hits
        FROM (VALUES (1)) AS anchor
        LEFT JOIN recognition_store_state s ON s.store_id = $1 AND s.model_key = $2
        LEFT JOIN recognition_policies p
          ON (p.store_id, p.model_key, p.id) = (s.store_id, s.model_key, s.policy_id)
         AND p.feature_schema_version BETWEEN 1 AND {feature_version}
         AND NOT p.eval_metrics @> '{{"shadow_only":true}}'::jsonb"#
    ))
}

pub(crate) async fn merge_gallery_hits(
    search: &mut ScanSearch,
    refined: Option<&mut [Vec<VectorHit>]>,
    pool: &PgPool,
    gallery: &StoreGallery,
    gallery_hits: Vec<Vec<GalleryHit>>,
) -> Result<(), sqlx::Error> {
    let gates = &mut search.catalog.gallery_acceptance;
    gates.extend(gallery.bundles.iter().map(|sku| {
        (
            sku.product_id,
            GalleryAcceptance {
                accept_threshold: sku.accept_threshold,
                suggest_only: sku.suggest_only,
            },
        )
    }));
    let mut existing: HashSet<_> = search
        .catalog
        .products
        .iter()
        .map(|product| product.id)
        .collect();
    let missing: Vec<_> = gallery_hits
        .iter()
        .flatten()
        .filter_map(|hit| existing.insert(hit.product_id).then_some(hit.product_id))
        .collect();
    let metadata = product_metadata(pool, gallery.store_id, missing).await?;
    search.catalog.products.extend(
        metadata
            .into_iter()
            .map(|(id, info)| ScanProduct { id, info }),
    );
    let active: HashSet<_> = search
        .catalog
        .products
        .iter()
        .map(|product| product.id)
        .collect();
    let merge = |batch: &mut [Vec<VectorHit>]| {
        for (hits, staged) in batch.iter_mut().zip(&gallery_hits) {
            hits.retain(|hit| !gates.contains_key(&hit.product_id));
            hits.extend(
                staged
                    .iter()
                    .filter(|hit| active.contains(&hit.product_id))
                    .map(|hit| VectorHit {
                        product_id: hit.product_id,
                        similarity: hit.similarity,
                    }),
            );
            hits.sort_unstable_by(|a, b| {
                b.similarity
                    .total_cmp(&a.similarity)
                    .then_with(|| a.product_id.cmp(&b.product_id))
            });
        }
    };
    merge(&mut search.hits);
    if let Some(refined) = refined {
        merge(refined);
    }
    Ok(())
}

pub(crate) async fn scan_catalog(
    pool: &PgPool,
    store_id: Uuid,
    model: &str,
    product_ids: Vec<Uuid>,
) -> Result<ScanCatalog, sqlx::Error> {
    sqlx::query_as(scan_catalog_sql(
        "SELECT ids.product_id, NULL::bigint AS ordinality, NULL::real AS similarity
         FROM unnest($3::uuid[]) AS ids(product_id)",
    ))
    .bind(store_id)
    .bind(model)
    .bind(product_ids)
    .fetch_one(pool)
    .await
}

pub(crate) fn candidate_displays(
    hits: &[crate::vector::VectorHit],
    products: &HashMap<Uuid, ProductInfo>,
) -> Vec<CandidateDisplay> {
    hits.iter()
        .filter_map(|hit| {
            let info = products.get(&hit.product_id)?;
            Some(CandidateDisplay {
                snapshot: CandidateSnapshot {
                    product_id: hit.product_id,
                    similarity: hit.similarity,
                    name: info.name.clone(),
                    price: info.price,
                    default_unit_id: info.unit_id,
                },
                thumbnail_key: info.thumbnail_key.clone(),
            })
        })
        .collect()
}

#[derive(Debug, Clone, Serialize)]
struct ObservedCandidate {
    product_id: Uuid,
    similarity: f32,
    #[serde(flatten)]
    features: CandidateFeatures,
    rerank_score: Option<f32>,
}

#[derive(Debug, Clone, Serialize)]
struct PresentationMetadata {
    context: BanditContext,
    #[serde(skip_serializing_if = "std::ops::Not::not")]
    system1_selected: bool,
    #[serde(flatten)]
    decision: BanditDecision,
}

#[derive(Debug, Clone)]
pub(crate) struct ProposalObservation {
    candidates: Vec<ObservedCandidate>,
    presentation: PresentationMetadata,
}

pub(crate) fn crop_geometry(detection: &BlockedDetection, image: &RgbImage) -> f32 {
    let [_, _, width, height] = detection.bbox;
    if is_truncated(detection, image) {
        0.0
    } else {
        width.min(height) / width.max(height)
    }
}

pub(crate) fn rate_detections(
    detections: Vec<BlockedDetection>,
    crop_geometry: Vec<f32>,
    mut search: ScanSearch,
    mut refined: Option<Vec<Vec<VectorHit>>>,
    display_limit: usize,
    purpose: ScanPurpose,
    config: classify::RecognitionConfig,
) -> Vec<RatedDetection> {
    let checkout = purpose == ScanPurpose::Checkout;
    let gates = search.catalog.gallery_acceptance;
    if gates.values().any(|sku| sku.suggest_only) {
        let eligible = |hit: &VectorHit| {
            gates
                .get(&hit.product_id)
                .is_none_or(|sku| !sku.suggest_only)
        };
        for (position, hits) in search.hits.iter_mut().enumerate() {
            let mut existing = hits.iter().filter(|&hit| eligible(hit));
            if let Some(top) = existing.next()
                && config.classify_candidate(
                    Some(top.similarity),
                    existing.next().map(|hit| hit.similarity),
                    !checkout,
                    gates.get(&top.product_id).copied(),
                ) == MatchClass::Matched
            {
                hits.retain(eligible);
                if let Some(refined) = refined.as_mut() {
                    refined[position].retain(eligible);
                }
            }
        }
    }
    let weights = search
        .catalog
        .weights
        .filter(|_| checkout)
        .unwrap_or_default();
    let cooccurrence: StoreCooccurrence = search
        .catalog
        .gates
        .take()
        .filter(|_| checkout)
        .and_then(|gates| serde_json::from_value(gates).ok())
        .unwrap_or_default();
    let mut signals = HashMap::<_, f32>::new();
    for pair in cooccurrence.store_cooccurrence {
        if pair.signal.is_finite() && pair.products[0] != pair.products[1] {
            let mut key = pair.products;
            key.sort_unstable();
            let signal = signals.entry(key).or_default();
            if pair.signal.abs() > signal.abs() {
                *signal = pair.signal;
            }
        }
    }
    let products: HashMap<_, _> = search
        .catalog
        .products
        .into_iter()
        .map(|entry| (entry.id, entry.info))
        .collect();

    // Fix basket evidence before applying any residual. Overlapping boxes may be duplicate proposals.
    let anchors: Vec<_> = search
        .hits
        .iter()
        .zip(&detections)
        .enumerate()
        .filter_map(|(position, (hits, detection))| {
            let top = hits.first()?;
            let class = config.classify_candidate(
                Some(top.similarity),
                hits.get(1).map(|hit| hit.similarity),
                !checkout,
                gates.get(&top.product_id).copied(),
            );
            (checkout && class == MatchClass::Matched && top.similarity >= config.match_floor)
                .then_some((position, detection.bbox, top.product_id, top.similarity))
        })
        .collect();
    let policy = search
        .catalog
        .bandit_config
        .take()
        .and_then(|config| serde_json::from_value::<BanditMode>(config).ok())
        .map_or_else(BanditPolicy::shadow_default, |mode| BanditPolicy { mode });

    detections
        .into_iter()
        .zip(crop_geometry)
        .zip(search.hits)
        .enumerate()
        .map(|(position, ((detection, crop_geometry), raw_hits))| {
            let refined = refined.as_ref().map_or(&raw_hits, |batch| &batch[position]);
            let other_anchors: Vec<_> = anchors
                .iter()
                .filter(|&&(anchor_position, bbox, _, _)| {
                    anchor_position != position
                        && taphoa_recognition::bbox_iou(bbox, detection.bbox) < 0.5
                })
                .collect();
            let [_, _, width, height] = detection.bbox;
            let visibility = (detection.area as f32 / (width * height).max(1.0)).clamp(0.0, 1.0);
            let features: Vec<_> = raw_hits
                .iter()
                .enumerate()
                .map(|(candidate, hit)| {
                    let view_agreement = refined
                        .iter()
                        .find(|view| view.product_id == hit.product_id)
                        .map_or(0.0, |view| view.similarity - hit.similarity);
                    let competing = raw_hits.get(usize::from(candidate == 0));
                    let store_cooccurrence = other_anchors
                        .iter()
                        .filter_map(|&&(_, _, other, _)| {
                            let mut key = [hit.product_id, other];
                            key.sort_unstable();
                            signals.get(&key).copied()
                        })
                        .max_by(|a, b| a.abs().total_cmp(&b.abs()))
                        .unwrap_or_default();
                    CandidateFeatures {
                        visual_similarity: hit.similarity,
                        visual_margin: competing
                            .map_or(1.0, |other| hit.similarity - other.similarity),
                        view_agreement,
                        proposal_quality: detection.score,
                        visible_area: visibility,
                        crop_geometry,
                        barcode_text_signal: 0.0,
                        store_cooccurrence,
                    }
                })
                .collect();
            let order = reranker::rerank_candidates(&weights, &features, config.match_floor);
            let score = |index| score_candidate(&weights, &features[index], config.match_floor);
            let top = order
                .first()
                .map(|&index| score(index))
                .filter(|score| score.is_finite());
            let runner = order.get(1).map(|&index| {
                let rank_score = score(index);
                if rank_score.is_finite() {
                    rank_score
                } else {
                    features[index].visual_similarity
                }
            });
            let class = config.classify_candidate(
                top,
                runner,
                !checkout,
                order
                    .first()
                    .and_then(|&index| gates.get(&raw_hits[index].product_id).copied()),
            );
            let context = BanditContext {
                top_score: top
                    .or_else(|| {
                        order
                            .first()
                            .map(|&index| features[index].visual_similarity)
                    })
                    .unwrap_or_default(),
                margin: top.zip(runner).map_or(1.0, |(top, runner)| top - runner),
                visibility,
                proposal_quality: detection.score,
                basket_confidence: other_anchors
                    .iter()
                    .map(|anchor| anchor.3)
                    .fold(0.0, f32::max)
                    .clamp(0.0, 1.0),
            };
            let baseline = match class {
                MatchClass::Matched => PresentationAction::Accept,
                MatchClass::Ambiguous => PresentationAction::Ask,
                MatchClass::Unknown => PresentationAction::Unknown,
            };
            let decision = policy.decide(context, baseline);
            let observed: Vec<_> = order
                .into_iter()
                .filter(|&index| products.contains_key(&raw_hits[index].product_id))
                .map(|index| {
                    let features = features[index];
                    let rank_score = score(index);
                    ObservedCandidate {
                        product_id: raw_hits[index].product_id,
                        similarity: features.visual_similarity + features.view_agreement,
                        features,
                        rerank_score: rank_score.is_finite().then_some(rank_score),
                    }
                })
                .collect();
            let display_hits: Vec<_> = observed
                .iter()
                .take(display_limit)
                .map(|candidate| VectorHit {
                    product_id: candidate.product_id,
                    similarity: candidate.similarity,
                })
                .collect();
            RatedDetection {
                bbox: detection.bbox,
                score: detection.score,
                area: detection.area,
                embedding: detection.embedding,
                thumbnail: detection.thumbnail,
                mask: detection.mask,
                class,
                system1_top_sim: raw_hits.first().map_or(0.0, |hit| hit.similarity),
                candidates: candidate_displays(&display_hits, &products),
                observation: ProposalObservation {
                    candidates: observed,
                    presentation: PresentationMetadata {
                        context,
                        decision,
                        system1_selected: false,
                    },
                },
            }
        })
        .collect()
}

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

/// Deduplicates against the baseline, then assigns mask pixels by segment confidence.
pub(crate) fn arrange_display_order(
    rated: Vec<RatedDetection>,
) -> (Vec<RatedDetection>, Vec<RatedDetection>) {
    let kept = classify::dedupe_with_masks(rated.iter().enumerate().collect(), |(_, d)| {
        (
            DedupeKey {
                score: d.score,
                bbox: d.bbox,
                top_product: d.candidates.first().map(|c| c.snapshot.product_id),
                class: d.class,
            },
            d.mask.as_ref().map(classify::DedupeMask::from_gray),
        )
    });
    // Use one output grid for all masks so each pixel can belong to only one detection.
    let mut occupied = kept
        .iter()
        .find_map(|(_, detection)| detection.mask.as_ref())
        .map(|mask| {
            let longest = mask.width().max(mask.height()).max(1);
            let scale = (f64::from(DETECTION_MASK_MAX_SIDE) / f64::from(longest)).min(1.0);
            GrayImage::new(
                (f64::from(mask.width()) * scale).round().max(1.0) as u32,
                (f64::from(mask.height()) * scale).round().max(1.0) as u32,
            )
        });
    let kept: Vec<_> = kept.into_iter().map(|(index, _)| index).collect();
    let mut rated: Vec<_> = rated.into_iter().map(Some).collect();
    let mut weak_unknowns = 0;
    let mut accepted = Vec::with_capacity(kept.len());
    for index in kept {
        let detection = rated[index].as_mut().unwrap();
        let weak_unknown =
            detection.class == MatchClass::Unknown && detection.score < STRONG_PROPOSAL_SCORE;
        if weak_unknown && weak_unknowns == MAX_WEAK_UNKNOWN_DETECTIONS {
            continue;
        }
        if let (Some(mask), Some(occupied)) = (&mut detection.mask, &mut occupied) {
            if mask.dimensions() != occupied.dimensions() {
                *mask = image::imageops::resize(
                    mask,
                    occupied.width(),
                    occupied.height(),
                    FilterType::Nearest,
                );
            }
            if !classify::subtract_mask_overlap(mask, occupied) {
                continue;
            }
        }
        weak_unknowns += usize::from(weak_unknown);
        detection.class = match detection.observation.presentation.decision.executed_action {
            PresentationAction::Accept => MatchClass::Matched,
            PresentationAction::Ask => MatchClass::Ambiguous,
            PresentationAction::Unknown => MatchClass::Unknown,
        };
        accepted.push(index);
    }
    let boxes: Vec<_> = accepted
        .iter()
        .map(|&index| rated[index].as_ref().unwrap().bbox)
        .collect();
    let displayed = classify::order_row_major(&boxes)
        .into_iter()
        .map(|index| rated[accepted[index]].take().unwrap())
        .collect();
    (displayed, rated.into_iter().flatten().collect())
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

pub(crate) fn no_document() -> taphoa_recognition::ocr::DocumentSignal {
    taphoa_recognition::ocr::DocumentSignal {
        detected: false,
        score: 0.,
        text_lines: 0,
        line_boxes: vec![],
    }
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
    pub(super) fn apply_system1_choice(&mut self, candidate: CandidateDisplay, class: MatchClass) {
        self.candidates
            .retain(|vision| vision.snapshot.product_id != candidate.snapshot.product_id);
        self.candidates.insert(0, candidate);
        self.observation.presentation.system1_selected = true;
        self.set_system1_class(class);
    }

    pub(super) fn ask_system1_confirmation(&mut self) {
        self.set_system1_class(MatchClass::Ambiguous);
    }

    fn set_system1_class(&mut self, class: MatchClass) {
        self.class = class;
        let presentation = &mut self.observation.presentation.decision;
        (presentation.executed_action, presentation.feasible_actions) =
            if class == MatchClass::Matched {
                (PresentationAction::Accept, &[PresentationAction::Accept])
            } else {
                (PresentationAction::Ask, &[PresentationAction::Ask])
            };
        presentation.propensity = 1.0;
    }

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

/// A stored candidate snapshot that no longer deserializes (not a sqlx error).
fn stored_snapshot_failure(error: serde_json::Error) -> ApiError {
    tracing::error!(%error, "recognition database operation failed");
    ApiError::internal()
}

pub(crate) fn database_failure(error: sqlx::Error) -> ApiError {
    crate::error::log_sqlx_error!(error, &error, "recognition database operation failed");
    ApiError::internal()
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

/// Detection rows persisted with the scan.
/// Crop bytes were already written to the bucket; keys come prepared.
pub(crate) struct PersistDetection {
    pub id: Uuid,
    pub proposal_id: Uuid,
    pub bbox: [f32; 4],
    pub score: f32,
    pub area: u32,
    pub crop_key: String,
    pub thumbnail_bytes: usize,
    pub embedding: Vec<f32>,
    pub class: MatchClass,
    pub candidates: Vec<CandidateSnapshot>,
    pub observation: ProposalObservation,
}

/// Scan insert payload (identity fields and scan timing snapshot).
pub(crate) struct ScanDraft {
    pub image_id: Uuid,
    pub mode: ScanMode,
    pub purpose: ScanPurpose,
    pub embedder_model: String,
    pub segmenter_model: String,
    pub wall_time_ms: u64,
    pub timings_ms: serde_json::Value,
    pub gallery_epoch: i64,
    pub policy_id: Option<i64>,
    pub system1: super::system1::ScanEscalation,
}

#[derive(sqlx::FromRow)]
pub(crate) struct PersistedScan {
    pub id: Uuid,
    pub created_at: DateTime<Utc>,
    pub catalog_version: i64,
    pub gallery_epoch: i64,
    pub policy_id: Option<i64>,
}

/// One statement and therefore one network exchange, whatever the detection count: crop
/// `images`, scan, detections, observations and the `scan.completed` outbox event commit
/// atomically (a single statement is its own transaction; foreign keys are checked when
/// it ends). The store row lock comes first and the outbox id is allocated after it, which
/// is the ordering rule of `events::emit`; the envelope is the shared `events::envelope`
/// with only the identity-column id filled in by the database.
pub(crate) async fn persist_scan(
    pool: &PgPool,
    actor: &Actor,
    draft: ScanDraft,
    detections: &[PersistDetection],
    suppressed: &[RatedDetection],
) -> Result<PersistedScan, sqlx::Error> {
    let ScanDraft {
        image_id,
        mode,
        purpose,
        embedder_model,
        segmenter_model,
        wall_time_ms,
        timings_ms,
        gallery_epoch,
        policy_id,
        system1,
    } = draft;
    let scan_id = Uuid::new_v4();
    let match_class = detections.first().map_or(MatchClass::Unknown, |d| d.class);
    let latency_ms = timings_ms["total"].as_u64().unwrap_or(wall_time_ms);
    let event = crate::events::Event {
        store_id: actor.store_id,
        actor: Some(actor.event_actor()),
        typ: "scan.completed",
        version: 1,
        data: json!({
            "scan_id": scan_id, "mode": mode.as_str(), "detections": detections.len(),
            "timings": timings_ms, "model": embedder_model, "purpose": purpose.as_str(),
            "match_class": match_class, "latency_ms": latency_ms,
            "escalated": system1.escalated, "api_provider": system1.api_provider,
            "api_latency_ms": system1.api_latency_ms, "estimated_cost_usd": system1.estimated_cost_usd,
            "fallback_reason": system1.fallback_reason,
        }),
        change: None,
    };
    let payload = crate::events::envelope(&event, String::new(), DateTime::<Utc>::UNIX_EPOCH);
    // Detached thumbnail rows: bucket objects were written before this statement and are
    // cleaned up by the handler when it fails.
    let n = detections.len();
    let crop_ids: Vec<Uuid> = detections.iter().map(|_| Uuid::new_v4()).collect();
    let crop_keys: Vec<&str> = detections.iter().map(|d| d.crop_key.as_str()).collect();
    let byte_sizes: Vec<i64> = detections
        .iter()
        .map(|d| d.thumbnail_bytes as i64)
        .collect();
    let ids: Vec<Uuid> = detections.iter().map(|d| d.id).collect();
    let proposal_ids: Vec<Uuid> = detections.iter().map(|d| d.proposal_id).collect();
    let positions: Vec<i16> = (0..n).map(|position| position as i16).collect();
    // SQLx 0.9 supports one-dimensional arrays, not Vec<Vec<f32>>. Bind bbox coordinates
    // separately and reconstruct each real[4] in the SELECT.
    let coordinate =
        |index: usize| -> Vec<f32> { detections.iter().map(|d| d.bbox[index]).collect() };
    let scores: Vec<f32> = detections.iter().map(|d| d.score).collect();
    let areas: Vec<i32> = detections
        .iter()
        .map(|d| d.area.min(i32::MAX as u32) as i32)
        .collect();
    // pgvector 0.4.2 implements PgHasArrayType for Vector; SQLx 0.9 also supports
    // Option<T> array elements preserve NULL for each detection's unused vector column.
    let embeddings = |dim| -> Vec<Option<pgvector::Vector>> {
        detections
            .iter()
            .map(|d| {
                (d.embedding.len() == dim).then(|| pgvector::Vector::from(d.embedding.clone()))
            })
            .collect()
    };
    let classes: Vec<String> = detections.iter().map(|d| d.class.to_string()).collect();
    let candidates: Vec<serde_json::Value> = detections
        .iter()
        .map(|d| serde_json::to_value(&d.candidates).unwrap_or_else(|_| json!([])))
        .collect();
    let feature_snapshots: Vec<_> = detections
        .iter()
        .map(|d| json!(d.observation.candidates))
        .collect();
    let presentation_metadata: Vec<_> = detections
        .iter()
        .map(|d| json!(d.observation.presentation))
        .collect();
    let presentations: Vec<_> = detections
        .iter()
        .map(|d| d.observation.presentation.decision.executed_action.as_str())
        .collect();
    let propensities: Vec<_> = detections
        .iter()
        .map(|d| d.observation.presentation.decision.propensity)
        .collect();
    let suppressed: Vec<_> = suppressed
        .iter()
        .map(|d| {
            json!({
                "proposal_id": Uuid::new_v4(),
                "bbox": d.bbox,
                "features": d.observation.candidates,
                "metadata": { "context": d.observation.presentation.context },
                "embedding": crate::vector::embedding_column(d.embedding.len()).is_ok().then_some(&d.embedding),
            })
        })
        .collect();
    // `$10` is the envelope; `id` and `occurred_at` are filled in by the database.
    // Leave rendered_at unset until the client acknowledges rendering.
    let sql = format!(
        "WITH {}, \
         crops AS ( \
             INSERT INTO images (id, store_id, object_key, content_type, byte_size, purpose, uploaded_by) \
             SELECT id, $1, object_key, 'image/jpeg', byte_size, 'crop', $3 \
             FROM UNNEST($11::uuid[], $12::text[], $13::bigint[]) AS crops(id, object_key, byte_size)), \
         scan AS ( \
             INSERT INTO scans (id, store_id, image_id, member_id, mode, purpose, segmenter, embedder, catalog_version, timings, gallery_epoch, policy_id) \
             VALUES ($2, $1, $4, $3, $5, $6, $7, $8, \
                 (SELECT COALESCE(max(seq), 0) FROM change_log WHERE store_id = $1), $9, \
                 $27, $28) \
             RETURNING id, created_at, catalog_version, gallery_epoch, policy_id), \
         detected AS ( \
             INSERT INTO detections (id, store_id, scan_id, position, bbox, score, area, crop_image_id, embedding, embedding_768, match, candidates, proposal_id, embedding_other) \
             SELECT id, $1, $2, position, ARRAY[x, y, width, height], score, area, crop_id, embedding, embedding_768, match, candidates, proposal_id, embedding_other \
             FROM UNNEST($14::uuid[], $15::smallint[], $16::real[], $17::real[], $18::real[], $19::real[], \
                         $20::real[], $21::integer[], $11::uuid[], $22::vector[], $23::vector[], $24::text[], $25::jsonb[], $26::uuid[], $35::vector[]) \
             AS batch(id, position, x, y, width, height, score, area, crop_id, embedding, embedding_768, match, candidates, proposal_id, embedding_other) \
             RETURNING id, position, proposal_id, bbox, COALESCE(embedding, embedding_768, embedding_other) AS embedding), \
         observed AS ( \
             INSERT INTO recognition_observations \
                 (store_id, proposal_id, scan_id, detection_id, bbox, model_key, gallery_epoch, policy_id, feature_version, candidate_features, presentation_metadata, presentation, propensity, embedding) \
             SELECT $1, detected.proposal_id, scan.id, detected.id, detected.bbox, $8, scan.gallery_epoch, scan.policy_id, \
                    $33::integer, audit.features, audit.metadata, audit.presentation, audit.propensity, detected.embedding \
             FROM detected CROSS JOIN scan \
             JOIN UNNEST($15::smallint[], $29::jsonb[], $30::jsonb[], $31::text[], $32::real[]) \
               AS audit(position, features, metadata, presentation, propensity) USING (position) \
             UNION ALL \
             SELECT $1, suppressed.proposal_id, scan.id, NULL, suppressed.bbox, $8, scan.gallery_epoch, scan.policy_id, \
                    $33, suppressed.features, suppressed.metadata, 'suppressed', NULL, suppressed.embedding::vector \
             FROM scan CROSS JOIN jsonb_to_recordset($34::jsonb) \
               AS suppressed(proposal_id uuid, bbox real[], features jsonb, metadata jsonb, embedding real[])) \
         SELECT scan.* \
         FROM scan, (SELECT count(pg_notify('outbox', event.id::text)) FROM event) AS notified",
        crate::events::outbox_ctes("$1", "'scan.completed'", "$10")
    );
    sqlx::query_as(sqlx::AssertSqlSafe(sql))
        .bind(actor.store_id)
        .bind(scan_id)
        .bind(actor.member_id)
        .bind(image_id)
        .bind(mode.as_str())
        .bind(purpose.as_str())
        .bind(&segmenter_model)
        .bind(&embedder_model)
        .bind(&timings_ms)
        .bind(&payload)
        .bind(&crop_ids)
        .bind(&crop_keys)
        .bind(&byte_sizes)
        .bind(&ids)
        .bind(&positions)
        .bind(coordinate(0))
        .bind(coordinate(1))
        .bind(coordinate(2))
        .bind(coordinate(3))
        .bind(&scores)
        .bind(&areas)
        .bind(embeddings(384))
        .bind(embeddings(768))
        .bind(&classes)
        .bind(&candidates)
        .bind(&proposal_ids)
        .bind(gallery_epoch)
        .bind(policy_id)
        .bind(feature_snapshots)
        .bind(presentation_metadata)
        .bind(presentations)
        .bind(propensities)
        .bind(reranker::FEATURE_SCHEMA_VERSION)
        .bind(json!(suppressed))
        .bind(
            detections
                .iter()
                .map(|d| {
                    (!matches!(d.embedding.len(), 384 | 768)
                        && crate::vector::embedding_column(d.embedding.len()).is_ok())
                    .then(|| pgvector::Vector::from(d.embedding.clone()))
                })
                .collect::<Vec<_>>(),
        )
        .fetch_one(pool)
        .await
}

/// One scan row of the actor's store, or `None` to keep ownership invisible.
pub(crate) struct ScanRow {
    pub image_id: Uuid,
    pub mode: ScanMode,
    pub purpose: ScanPurpose,
    pub segmenter: String,
    pub embedder: String,
    pub catalog_version: i64,
    pub gallery_epoch: i64,
    pub policy_id: Option<i64>,
    pub timings_ms: serde_json::Value,
    pub created_at: DateTime<Utc>,
}

pub(crate) async fn load_scan(
    pool: &PgPool,
    scan_id: Uuid,
    store_id: Uuid,
) -> Result<Option<ScanRow>, ApiError> {
    type ScanRowTuple = (
        Uuid,
        String,
        String,
        String,
        String,
        i64,
        i64,
        Option<i64>,
        serde_json::Value,
        DateTime<Utc>,
    );
    let row: Option<ScanRowTuple> = sqlx::query_as(
        "SELECT image_id, mode, purpose, segmenter, embedder, catalog_version, gallery_epoch, policy_id, timings, created_at \
             FROM scans WHERE id = $1 AND store_id = $2",
    )
    .bind(scan_id)
    .bind(store_id)
    .fetch_optional(pool)
    .await
    .map_err(database_failure)?;
    let Some((
        image_id,
        mode,
        purpose,
        segmenter,
        embedder,
        catalog_version,
        gallery_epoch,
        policy_id,
        timings_ms,
        created_at,
    )) = row
    else {
        return Ok(None);
    };
    let mode = ScanMode::parse(&mode).ok_or_else(ApiError::internal)?;
    let purpose = ScanPurpose::parse(&purpose).ok_or_else(ApiError::internal)?;
    Ok(Some(ScanRow {
        image_id,
        mode,
        purpose,
        segmenter,
        embedder,
        catalog_version,
        gallery_epoch,
        policy_id,
        timings_ms,
        created_at,
    }))
}

/// A persisted detection row joined with the crop object key.
pub(crate) struct StoredDetection {
    pub id: Uuid,
    pub proposal_id: Option<Uuid>,
    pub bbox: Vec<f32>,
    pub score: f32,
    pub crop_key: Option<String>,
    pub class: MatchClass,
    pub candidates: Vec<CandidateSnapshot>,
}

pub(crate) async fn load_detections(
    pool: &PgPool,
    scan_id: Uuid,
) -> Result<Vec<StoredDetection>, ApiError> {
    type DetectionRow = (
        Uuid,
        Option<Uuid>,
        Vec<f32>,
        f32,
        Option<String>,
        String,
        serde_json::Value,
    );
    let rows: Vec<DetectionRow> = sqlx::query_as(
        "SELECT d.id, d.proposal_id, d.bbox, d.score, i.object_key, d.match, d.candidates \
         FROM detections d LEFT JOIN images i ON i.id = d.crop_image_id \
         WHERE d.scan_id = $1 ORDER BY d.position",
    )
    .bind(scan_id)
    .fetch_all(pool)
    .await
    .map_err(database_failure)?;
    rows.into_iter()
        .map(
            |(id, proposal_id, bbox, score, crop_key, class, candidates)| {
                let class = to_class(&class)?;
                let mut snapshots = Vec::new();
                for candidate in candidates.as_array().map(Vec::as_slice).unwrap_or(&[]) {
                    snapshots.push(
                        serde_json::from_value::<CandidateSnapshot>(candidate.clone())
                            .map_err(stored_snapshot_failure)?,
                    );
                }
                Ok(StoredDetection {
                    id,
                    proposal_id,
                    bbox,
                    score,
                    crop_key,
                    class,
                    candidates: snapshots,
                })
            },
        )
        .collect()
}

pub(crate) fn to_class(value: &str) -> Result<MatchClass, ApiError> {
    match value {
        "matched" => Ok(MatchClass::Matched),
        "ambiguous" => Ok(MatchClass::Ambiguous),
        "unknown" => Ok(MatchClass::Unknown),
        _ => Err(ApiError::internal()),
    }
}

#[cfg(test)]
mod tests {
    use super::*;
    use crate::vector::InMemoryVectorIndex;
    use std::sync::{Arc, Mutex};

    #[test]
    fn scan_embeddings_are_invariant_to_pixels_outside_the_proposal() {
        use taphoa_recognition::{MockEmbedder, MockSegmenter, Segment};
        let segmenter = MockSegmenter {
            segments: vec![Segment {
                bbox: [6.0, 6.0, 12.0, 12.0],
                score: 0.9,
                area: 144,
            }],
        };
        let photo = |background| {
            let image = RgbImage::from_fn(24, 24, |x, y| {
                if (6..18).contains(&x) && (6..18).contains(&y) {
                    image::Rgb([210, 25, 10])
                } else {
                    image::Rgb(background)
                }
            });
            let mut png = std::io::Cursor::new(Vec::new());
            image.write_to(&mut png, image::ImageFormat::Png).unwrap();
            png.into_inner()
        };
        for mode in [ScanMode::Multi, ScanMode::Single] {
            let first =
                block_pipeline(&segmenter, &MockEmbedder, &photo([0, 0, 0]), mode, 4).unwrap();
            let second =
                block_pipeline(&segmenter, &MockEmbedder, &photo([255, 255, 255]), mode, 4)
                    .unwrap();
            assert_eq!(first.detections.len(), 1);
            assert_eq!(second.detections.len(), 1);
            assert_eq!(
                first.detections[0].embedding,
                second.detections[0].embedding
            );
            assert_eq!(
                first.detections[0].thumbnail,
                second.detections[0].thumbnail
            );
        }
    }

    struct TightCropEmbedder {
        batches: Mutex<Vec<Vec<(u32, u32)>>>,
        delay: Duration,
    }

    impl Embedder for TightCropEmbedder {
        fn model(&self) -> &str {
            "tight-crop-test"
        }

        fn dim(&self) -> usize {
            2
        }

        fn embed(&self, _: &[u8]) -> Result<Vec<f32>, taphoa_recognition::EmbedError> {
            panic!("tight crops must be embedded in a batch")
        }

        fn embed_crops(
            &self,
            crops: &[RgbImage],
        ) -> Result<Vec<Vec<f32>>, taphoa_recognition::EmbedError> {
            self.batches
                .lock()
                .unwrap()
                .push(crops.iter().map(RgbImage::dimensions).collect());
            std::thread::sleep(self.delay);
            Ok(vec![vec![1.0, 0.0]; crops.len()])
        }

        fn embed_crops_with_control(
            &self,
            crops: &[RgbImage],
            control: &taphoa_recognition::work::WorkControl,
        ) -> Result<Vec<Vec<f32>>, taphoa_recognition::EmbedError> {
            control.check()?;
            self.embed_crops(crops)
        }
    }

    #[tokio::test]
    async fn partial_views_embed_only_four_highest_priority_tight_crops_in_one_batch() {
        let state = AppState::default();
        let index = InMemoryVectorIndex::default();
        let embedder = Arc::new(TightCropEmbedder {
            batches: Mutex::default(),
            delay: Duration::ZERO,
        });
        let store_id = Uuid::new_v4();
        let product_id = Uuid::new_v4();
        index
            .upsert_prototype(store_id, product_id, embedder.model(), vec![1.0, 0.0])
            .unwrap();
        let detections: Vec<_> = (0..10)
            .map(|i| BlockedDetection {
                bbox: [0.0, 30.0, (20 + i) as f32, 20.0],
                score: (i + 1) as f32 / 10.0,
                area: 20 * (20 + i),
                embedding: vec![0.70, 0.7141428],
                thumbnail: vec![],
                mask: Some(GrayImage::from_pixel(100, 100, image::Luma([255]))),
            })
            .collect();
        let mut hits = vec![
            vec![VectorHit {
                product_id,
                similarity: 0.70
            }];
            10
        ];

        refine_partial_views(
            Arc::new(RgbImage::new(100, 100)),
            &detections,
            &mut hits,
            store_id,
            ModelLease::fixed(embedder.clone()),
            &index,
            &state,
        )
        .await;

        assert_eq!(
            *embedder.batches.lock().unwrap(),
            [vec![(29, 20), (28, 20), (27, 20), (26, 20)]]
        );
        assert_eq!(
            hits.iter().filter(|row| row[0].similarity > 0.70).count(),
            4
        );
        assert!((hits[9][0].similarity - 0.73).abs() < 1e-6);
    }

    #[tokio::test]
    async fn partial_views_keep_first_pass_when_tight_embedding_exceeds_budget() {
        let mut state = AppState::default();
        state.recognition.second_pass_budget_ms = 40;
        let index = InMemoryVectorIndex::default();
        let embedder = Arc::new(TightCropEmbedder {
            batches: Mutex::default(),
            delay: Duration::from_millis(240),
        });
        let store_id = Uuid::new_v4();
        let product_id = Uuid::new_v4();
        index
            .upsert_prototype(store_id, product_id, embedder.model(), vec![1.0, 0.0])
            .unwrap();
        let detections = [BlockedDetection {
            bbox: [20.0, 20.0, 30.0, 30.0],
            score: 0.9,
            area: 900,
            embedding: vec![0.70, 0.7141428],
            thumbnail: vec![],
            mask: Some(GrayImage::from_pixel(100, 100, image::Luma([255]))),
        }];
        let original = vec![vec![VectorHit {
            product_id,
            similarity: 0.70,
        }]];
        let mut hits = original.clone();

        refine_partial_views(
            Arc::new(RgbImage::new(100, 100)),
            &detections,
            &mut hits,
            store_id,
            ModelLease::fixed(embedder.clone()),
            &index,
            &state,
        )
        .await;

        assert_eq!(hits, original);
        assert_eq!(embedder.batches.lock().unwrap().len(), 1);
        assert_eq!(
            state.inference_slots.available_permits(),
            0,
            "running inference keeps admission after fallback"
        );
    }

    #[test]
    fn partial_view_deadline_leaves_250_ms_for_completion() {
        let now = Instant::now();
        let second_pass = Duration::from_millis(350);
        let request_deadline = |ms| Some(now + Duration::from_millis(ms));
        assert_eq!(
            partial_view_deadline(now, second_pass, request_deadline(250)),
            None
        );
        assert_eq!(
            partial_view_deadline(now, second_pass, request_deadline(400)),
            request_deadline(150)
        );
        assert_eq!(
            partial_view_deadline(now, second_pass, request_deadline(700)),
            request_deadline(350)
        );
        assert_eq!(
            partial_view_deadline(now, second_pass, None),
            request_deadline(350)
        );
    }

    #[test]
    fn system1_foreground_veto_keeps_strong_local_match_and_drops_weak_evidence() {
        use crate::recognition::system1::{Answer, scan::apply_answer};

        let mut strong = system1_detection(0.9);
        let mut weak = system1_detection(0.1);
        let veto = || Answer {
            choice: None,
            foreground: 0.0,
        };
        assert!(apply_answer(&mut strong, vec![], veto(), &HashMap::new()));
        assert_eq!(strong.class, MatchClass::Ambiguous);
        assert_eq!(strong.candidates.len(), 1);
        assert_eq!(
            strong.observation.presentation.decision.executed_action,
            PresentationAction::Ask
        );
        assert!(!apply_answer(&mut weak, vec![], veto(), &HashMap::new()));
    }

    #[test]
    fn system1_ocr_only_choice_requires_confirmation() {
        use crate::recognition::system1::{Answer, scan::apply_answer};

        let mut detection = system1_detection(0.7);
        let mut choice = detection.candidates[0].clone();
        choice.snapshot.product_id = Uuid::new_v4();
        choice.snapshot.similarity = 0.0;
        let id = choice.snapshot.product_id;
        let answer = Answer {
            choice: Some(id),
            foreground: 1.0,
        };
        assert!(apply_answer(
            &mut detection,
            vec![choice],
            answer,
            &HashMap::new()
        ));
        assert_eq!(detection.class, MatchClass::Ambiguous);
        assert_eq!(detection.candidates[0].snapshot.product_id, id);
        assert_eq!(
            detection.observation.presentation.decision.executed_action,
            PresentationAction::Ask
        );
    }

    #[test]
    fn block_pipeline_skips_sam_proposals_without_masks() {
        struct SamWithoutMask;
        impl Segmenter for SamWithoutMask {
            fn segment(
                &self,
                _: &[u8],
            ) -> Result<Vec<taphoa_recognition::Segment>, taphoa_recognition::SegmentError>
            {
                Ok(vec![taphoa_recognition::Segment {
                    bbox: [0., 0., 8., 8.],
                    score: 1.,
                    area: 64,
                }])
            }
        }
        let mut bytes = std::io::Cursor::new(Vec::new());
        RgbImage::new(16, 16)
            .write_to(&mut bytes, image::ImageFormat::Png)
            .unwrap();
        let result = block_pipeline(
            &SamWithoutMask,
            &taphoa_recognition::MockEmbedder,
            bytes.get_ref(),
            ScanMode::Multi,
            8,
        )
        .unwrap();
        assert!(result.detections.is_empty());
    }

    fn system1_detection(similarity: f32) -> RatedDetection {
        RatedDetection {
            bbox: [0., 0., 50., 50.],
            score: 0.9,
            area: 2500,
            embedding: vec![],
            thumbnail: vec![],
            class: if similarity >= 0.72 {
                MatchClass::Matched
            } else {
                MatchClass::Unknown
            },
            system1_top_sim: similarity,
            candidates: vec![CandidateDisplay {
                snapshot: CandidateSnapshot {
                    product_id: Uuid::new_v4(),
                    similarity,
                    name: None,
                    price: 0,
                    default_unit_id: None,
                },
                thumbnail_key: None,
            }],
            observation: ProposalObservation {
                candidates: vec![],
                presentation: PresentationMetadata {
                    context: BanditContext {
                        top_score: similarity,
                        margin: 0.2,
                        visibility: 1.0,
                        proposal_quality: 0.9,
                        basket_confidence: 0.0,
                    },
                    system1_selected: false,
                    decision: BanditDecision {
                        executed_action: PresentationAction::Accept,
                        shadow_action: PresentationAction::Accept,
                        propensity: 1.0,
                        feasible_actions: &[PresentationAction::Accept],
                    },
                },
            },
            mask: None,
        }
    }

    #[test]
    fn display_uses_executed_action_without_changing_baseline_deduplication() {
        let context = BanditContext {
            top_score: 0.7,
            margin: 0.01,
            visibility: 1.0,
            proposal_quality: 0.9,
            basket_confidence: 0.0,
        };
        let product_id = Uuid::new_v4();
        let detection = |bbox, mask, score, executed_action, propensity| RatedDetection {
            bbox,
            score,
            area: 2500,
            embedding: vec![],
            thumbnail: vec![],
            class: MatchClass::Ambiguous,
            system1_top_sim: 0.7,
            candidates: vec![CandidateDisplay {
                snapshot: CandidateSnapshot {
                    product_id,
                    similarity: 0.7,
                    name: None,
                    price: 0,
                    default_unit_id: None,
                },
                thumbnail_key: None,
            }],
            observation: ProposalObservation {
                candidates: vec![],
                presentation: PresentationMetadata {
                    context,
                    system1_selected: false,
                    decision: BanditDecision {
                        executed_action,
                        shadow_action: PresentationAction::Ask,
                        propensity,
                        feasible_actions: &[PresentationAction::Ask, PresentationAction::Unknown],
                    },
                },
            },
            mask,
        };
        let mask = |foreground: fn(u32, u32) -> bool| {
            Some(GrayImage::from_fn(13, 10, |x, y| {
                image::Luma([u8::from(foreground(x, y))])
            }))
        };
        let outer = [0., 0., 10., 10.];
        for (scenario, second, first_mask, second_mask) in [
            ("box-only overlap", outer, None, None),
            (
                "containment with disjoint masks",
                [2., 2., 2., 2.],
                mask(|x, y| x < 10 && (x == 0 || x == 9 || y == 0 || y == 9)),
                mask(|x, y| (2..4).contains(&x) && (2..4).contains(&y)),
            ),
            (
                "mask overlap alone",
                [7., 0., 6., 10.],
                mask(|x, y| (7..10).contains(&x) || (x == 0 && y == 0)),
                mask(|x, y| (7..10).contains(&x) || (x == 12 && y == 0)),
            ),
        ] {
            let (displayed, suppressed) = arrange_display_order(vec![
                detection(outer, first_mask, 0.9, PresentationAction::Unknown, 0.01),
                detection(second, second_mask, 0.8, PresentationAction::Ask, 0.99),
            ]);
            assert_eq!(displayed.len(), 1, "{scenario}");
            assert_eq!(displayed[0].class, MatchClass::Unknown, "{scenario}");
            assert_eq!(
                displayed[0].observation.presentation.decision.propensity, 0.01,
                "{scenario}"
            );
            assert_eq!(suppressed.len(), 1, "{scenario}");
            assert_eq!(suppressed[0].bbox, second, "{scenario}");
        }

        let weaker = [0., 0., 5., 10.];
        let stronger = [4., 0., 5., 10.];
        let (displayed, suppressed) = arrange_display_order(vec![
            detection(
                weaker,
                mask(|x, _| x < 5),
                0.8,
                PresentationAction::Ask,
                0.99,
            ),
            detection(
                stronger,
                mask(|x, _| (4..9).contains(&x)),
                0.9,
                PresentationAction::Ask,
                0.99,
            ),
        ]);
        assert!(suppressed.is_empty());
        assert_eq!(displayed[0].bbox, weaker);
        let weak_mask = displayed[0].mask.as_ref().unwrap();
        let strong_mask = displayed[1].mask.as_ref().unwrap();
        assert_ne!(weak_mask[(3, 0)][0], 0);
        assert_eq!(weak_mask[(4, 0)][0], 0);
        assert_ne!(strong_mask[(4, 0)][0], 0);
        assert!(
            weak_mask
                .pixels()
                .zip(strong_mask.pixels())
                .all(|(a, b)| a[0] == 0 || b[0] == 0)
        );
    }

    #[tokio::test]
    #[ignore = "real Postgres required"]
    async fn persist_scan_writes_each_embedding_to_its_dimension_column() {
        let pool = PgPool::connect(&std::env::var("DATABASE_URL").unwrap())
            .await
            .unwrap();
        crate::MIGRATOR.run(&pool).await.unwrap();
        let store_id: Uuid =
            sqlx::query_scalar("INSERT INTO stores (name) VALUES ('Embedding test') RETURNING id")
                .fetch_one(&pool)
                .await
                .unwrap();
        let clerk_user_id = format!("test_{}", Uuid::new_v4());
        let member_id: Uuid = sqlx::query_scalar("INSERT INTO members (clerk_user_id, store_id, display_name, role) VALUES ($1, $2, 'Lead', 'lead') RETURNING id")
            .bind(&clerk_user_id).bind(store_id).fetch_one(&pool).await.unwrap();
        let image_id: Uuid = sqlx::query_scalar("INSERT INTO images (id, store_id, object_key, content_type, byte_size) VALUES (gen_random_uuid(), $1, $2, 'image/jpeg', 1) RETURNING id")
            .bind(store_id).bind(format!("{store_id}/scan")).fetch_one(&pool).await.unwrap();
        let actor = Actor {
            clerk_user_id,
            member_id,
            store_id,
            clerk_session_id: "test".into(),
            role: crate::auth::Role::Lead,
            can_enroll: false,
        };
        let scan = persist_scan(
            &pool,
            &actor,
            ScanDraft {
                image_id,
                mode: ScanMode::Multi,
                purpose: ScanPurpose::Checkout,
                embedder_model: "test".into(),
                segmenter_model: "mobilesam-onnx@1".into(),
                wall_time_ms: 10,
                timings_ms: json!({}),
                gallery_epoch: 0,
                policy_id: None,
                system1: Default::default(),
            },
            &[384, 768, 3].map(|dim| PersistDetection {
                id: Uuid::new_v4(),
                proposal_id: Uuid::new_v4(),
                bbox: [1., 2., 3., 4.],
                score: 0.9,
                area: 12,
                crop_key: format!("{store_id}/{dim}"),
                thumbnail_bytes: 1,
                embedding: vec![0.25; dim],
                class: MatchClass::Unknown,
                candidates: vec![],
                observation: {
                    let context = BanditContext {
                        top_score: 0.0,
                        margin: 0.0,
                        visibility: 1.0,
                        proposal_quality: 0.9,
                        basket_confidence: 0.0,
                    };
                    ProposalObservation {
                        candidates: vec![],
                        presentation: PresentationMetadata {
                            context,
                            system1_selected: false,
                            decision: BanditPolicy::shadow_default()
                                .decide(context, PresentationAction::Unknown),
                        },
                    }
                },
            }),
            &[],
        )
        .await
        .unwrap();
        let vectors: Vec<(Option<pgvector::Vector>, Option<pgvector::Vector>)> = sqlx::query_as(
            "SELECT embedding, embedding_768 FROM detections WHERE scan_id = $1 ORDER BY position",
        )
        .bind(scan.id)
        .fetch_all(&pool)
        .await
        .unwrap();
        let observation_dims: Vec<Option<i32>> = sqlx::query_scalar(
            "SELECT vector_dims(o.embedding) FROM recognition_observations o
             JOIN detections d ON d.id = o.detection_id
             WHERE o.store_id = $1 AND o.scan_id = $2 ORDER BY d.position",
        )
        .bind(store_id)
        .bind(scan.id)
        .fetch_all(&pool)
        .await
        .unwrap();
        sqlx::query("DELETE FROM stores WHERE id = $1")
            .bind(store_id)
            .execute(&pool)
            .await
            .unwrap();
        assert_eq!(
            vectors,
            [
                (Some(pgvector::Vector::from(vec![0.25; 384])), None),
                (None, Some(pgvector::Vector::from(vec![0.25; 768]))),
                (None, None),
            ]
        );
        assert_eq!(observation_dims, [Some(384), Some(768), Some(3)]);
    }
}
