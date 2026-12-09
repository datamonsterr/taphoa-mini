//! In-memory snapshots and batched SQL lookup for exact tenant gallery scoring.
use super::classify::{DEFAULT_MATCH_FLOOR, RecognitionConfig};
use anyhow::{Context, ensure};
use futures_util::TryStreamExt;
use pgvector::Vector;
use sqlx::{Executor, PgConnection, PgPool, Postgres};
use std::{
    collections::{HashSet, VecDeque},
    mem::size_of,
    sync::{Arc, Mutex},
};
use uuid::Uuid;

pub const DEFAULT_GALLERY_CACHE_BYTES: usize = 64 * 1024 * 1024;
pub(super) const MAX_PARTIAL_VIEW_BOOST: f32 = 0.03;

/// Bounded partial-view similarity boost when `eligible` and `real_score >= match_floor`.
pub(super) fn partial_view_boost(
    real_score: f32,
    partial_similarity: f32,
    match_floor: f32,
    eligible: bool,
) -> f32 {
    if !eligible
        || !real_score.is_finite()
        || !partial_similarity.is_finite()
        || !match_floor.is_finite()
        || real_score < match_floor
    {
        return 0.0;
    }
    let boost = (partial_similarity - real_score).clamp(0.0, MAX_PARTIAL_VIEW_BOOST);
    if boost == 0.0 { 0.0 } else { boost }
}

fn default_match_floor(model_key: &str) -> f32 {
    let bare = ["siglip2", "dinov2", "mock"]
        .into_iter()
        .find(|&family| {
            model_key == family
                || model_key
                    .strip_prefix(family)
                    .is_some_and(|rest| rest.starts_with(['-', '@', '/']))
        })
        .unwrap_or(model_key);
    RecognitionConfig::for_model(bare)
        .map(|config| config.match_floor)
        .unwrap_or(DEFAULT_MATCH_FLOOR)
}

pub struct StoreGallery {
    pub store_id: Uuid,
    pub model_key: String,
    pub epoch: i64,
    /// Zero when there are no vectors for this store and model.
    pub dim: usize,
    pub bundles: Vec<CachedBundle>,
    pub byte_size: usize,
}

pub struct CachedBundle {
    pub product_id: Uuid,
    pub bundle_id: i64,
    pub accept_threshold: f32,
    pub suggest_only: bool,
    pub real_medoids: Vec<Vec<f32>>,
    pub centroid: Option<Vec<f32>>,
    pub partial_medoids: Vec<Vec<f32>>,
    pub margin_prototype: Option<Vec<f32>>,
}

#[derive(Debug, Clone, sqlx::FromRow)]
pub struct GalleryHit {
    pub product_id: Uuid,
    pub bundle_id: i64,
    pub accept_threshold: f32,
    pub suggest_only: bool,
    pub similarity: f32,
}

impl CachedBundle {
    pub(super) fn score(&self, query: &[f32], truncated: bool) -> Option<GalleryHit> {
        self.score_with_floor(query, truncated, DEFAULT_MATCH_FLOOR)
    }

    pub(super) fn score_with_floor(
        &self,
        query: &[f32],
        truncated: bool,
        match_floor: f32,
    ) -> Option<GalleryHit> {
        let best_real = best_dot(query, &self.real_medoids);
        let centroid = self.centroid.as_ref().map(|v| dot(query, v));
        let base = match (best_real, centroid) {
            (Some(real), Some(centroid)) => 0.8 * real + 0.2 * centroid,
            (Some(score), None) | (None, Some(score)) => score,
            (None, None) => return None,
        };
        let base = self
            .margin_prototype
            .as_ref()
            .map_or(base, |prototype| base.max(dot(query, prototype)));
        let eligible = truncated
            && match_floor.is_finite()
            && best_real.is_some_and(|real| real >= match_floor);
        let boost = if eligible {
            best_dot(query, &self.partial_medoids).map_or(0.0, |partial| {
                partial_view_boost(base, partial, match_floor, true)
            })
        } else {
            0.0
        };
        Some(GalleryHit {
            product_id: self.product_id,
            bundle_id: self.bundle_id,
            accept_threshold: self.accept_threshold,
            suggest_only: self.suggest_only,
            similarity: base + boost,
        })
    }

    fn vector_bytes(&self) -> usize {
        let bytes = |vectors: &Vec<Vec<f32>>| {
            vectors.capacity() * size_of::<Vec<f32>>()
                + vectors
                    .iter()
                    .map(|v| v.capacity() * size_of::<f32>())
                    .sum::<usize>()
        };
        bytes(&self.real_medoids)
            + bytes(&self.partial_medoids)
            + self
                .centroid
                .iter()
                .chain(&self.margin_prototype)
                .map(|v| v.capacity() * size_of::<f32>())
                .sum::<usize>()
    }
}

pub(super) fn dot(query: &[f32], vector: &[f32]) -> f32 {
    let similarity = query
        .iter()
        .zip(vector)
        .map(|(&q, &v)| f64::from(q) * f64::from(v))
        .sum::<f64>();
    similarity.clamp(-1.0, 1.0) as f32
}

fn best_dot(query: &[f32], vectors: &[Vec<f32>]) -> Option<f32> {
    vectors.iter().map(|v| dot(query, v)).reduce(f32::max)
}

impl StoreGallery {
    /// Queries are L2-normalized. Missing truncation flags are treated as false.
    pub fn score_batch(
        &self,
        queries: &[&[f32]],
        truncated: &[bool],
        limit: usize,
        active_products: Option<&HashSet<Uuid>>,
    ) -> Vec<Vec<GalleryHit>> {
        self.score_batch_with_floor(
            queries,
            truncated,
            limit,
            active_products,
            default_match_floor(&self.model_key),
        )
    }

    /// Queries are L2-normalized. Missing truncation flags are treated as false.
    pub fn score_batch_with_floor(
        &self,
        queries: &[&[f32]],
        truncated: &[bool],
        limit: usize,
        active_products: Option<&HashSet<Uuid>>,
        match_floor: f32,
    ) -> Vec<Vec<GalleryHit>> {
        let active: Vec<_> = self
            .bundles
            .iter()
            .filter(|bundle| active_products.is_none_or(|ids| ids.contains(&bundle.product_id)))
            .collect();
        queries
            .iter()
            .enumerate()
            .map(|(i, query)| {
                if limit == 0 || query.len() != self.dim || !query.iter().all(|q| q.is_finite()) {
                    return Vec::new();
                }
                let truncated = truncated.get(i).copied().unwrap_or(false);
                let mut hits: Vec<_> = active
                    .iter()
                    .filter_map(|bundle| bundle.score_with_floor(query, truncated, match_floor))
                    .collect();
                hits.sort_unstable_by(|a, b| {
                    b.similarity
                        .total_cmp(&a.similarity)
                        .then_with(|| a.product_id.cmp(&b.product_id))
                });
                hits.truncate(limit);
                hits
            })
            .collect()
    }

    fn measure_bytes(&self) -> usize {
        size_of::<Self>()
            + size_of::<Arc<Self>>()
            + 2 * size_of::<usize>() // Arc's strong and weak counters
            + self.model_key.capacity()
            + self.bundles.capacity() * size_of::<CachedBundle>()
            + self.bundles.iter().map(CachedBundle::vector_bytes).sum::<usize>()
    }
}

pub struct GalleryCache {
    max_bytes: usize,
    entries: Mutex<Entries>,
}

#[derive(Default)]
struct Entries {
    // Front is least recently used.
    lru: VecDeque<Arc<StoreGallery>>,
    bytes: usize,
}

impl Entries {
    fn get(&mut self, store_id: Uuid, model_key: &str, epoch: i64) -> Option<Arc<StoreGallery>> {
        let index = self.lru.iter().position(|gallery| {
            gallery.store_id == store_id && gallery.model_key == model_key && gallery.epoch == epoch
        })?;
        let gallery = self.lru.remove(index)?;
        self.lru.push_back(Arc::clone(&gallery));
        Some(gallery)
    }
}

impl Default for GalleryCache {
    fn default() -> Self {
        Self::new(DEFAULT_GALLERY_CACHE_BYTES)
    }
}

impl GalleryCache {
    pub fn new(max_bytes: usize) -> Self {
        Self {
            max_bytes,
            entries: Mutex::default(),
        }
    }

    fn get(&self, store_id: Uuid, model_key: &str, epoch: i64) -> Option<Arc<StoreGallery>> {
        self.entries.lock().ok()?.get(store_id, model_key, epoch)
    }

    fn insert(&self, gallery: Arc<StoreGallery>) -> Arc<StoreGallery> {
        if gallery.byte_size > self.max_bytes {
            return gallery;
        }
        let Ok(mut entries) = self.entries.lock() else {
            return gallery;
        };
        if let Some(cached) = entries.get(gallery.store_id, &gallery.model_key, gallery.epoch) {
            return cached;
        }
        while entries.bytes > self.max_bytes - gallery.byte_size {
            let oldest = entries
                .lru
                .pop_front()
                .expect("cached bytes require an entry");
            entries.bytes -= oldest.byte_size;
        }
        entries.bytes += gallery.byte_size;
        entries.lru.push_back(Arc::clone(&gallery));
        gallery
    }

    pub async fn load_or_refresh(
        &self,
        pool: &PgPool,
        store_id: Uuid,
        model_key: &str,
    ) -> anyhow::Result<Option<Arc<StoreGallery>>> {
        let epoch = current_epoch(pool, store_id, model_key).await?;
        let Some(epoch) = epoch else { return Ok(None) };
        self.load_epoch(pool, store_id, model_key, epoch)
            .await
            .map(Some)
    }

    pub(super) async fn load_epoch(
        &self,
        pool: &PgPool,
        store_id: Uuid,
        model_key: &str,
        epoch: i64,
    ) -> anyhow::Result<Arc<StoreGallery>> {
        if let Some(gallery) = self.get(store_id, model_key, epoch) {
            return Ok(gallery);
        }
        let gallery = load_gallery(pool, store_id, model_key, epoch).await?;
        Ok(self.insert(Arc::new(gallery)))
    }

    pub async fn load_and_verify_epoch(
        &self,
        pool: &PgPool,
        store_id: Uuid,
        model_key: &str,
        expected_epoch: i64,
    ) -> anyhow::Result<Arc<StoreGallery>> {
        let gallery = self
            .load_or_refresh(pool, store_id, model_key)
            .await?
            .context("recognition gallery is missing")?;
        ensure!(
            gallery.epoch >= expected_epoch,
            "recognition gallery epoch {} is behind {expected_epoch}",
            gallery.epoch
        );
        Ok(gallery)
    }
}

// Find the latest change before discarding null bundle IDs so tombstones suppress older bundles.
macro_rules! active_vector_query {
    ($store:literal, $model:literal, $epoch:literal, $query:literal) => {
        concat!(
            "WITH latest AS (
                SELECT DISTINCT ON (product_id) product_id, bundle_id
                FROM recognition_gallery_changes
                WHERE store_id = ", $store, " AND model_key = ", $model, " AND epoch <= ", $epoch, "
                ORDER BY product_id, epoch DESC
            ), active_vectors AS (
                SELECT b.product_id, b.id AS bundle_id, b.accept_threshold, b.suggest_only,
                       v.ordinal, v.kind, v.embedding
                FROM latest l
                JOIN products p ON p.id = l.product_id AND p.store_id = ", $store, " AND NOT p.archived
                JOIN recognition_sku_bundles b ON b.store_id = p.store_id AND b.product_id = p.id
                  AND b.model_key = ", $model, " AND b.id = l.bundle_id
                JOIN recognition_sku_vectors v ON v.store_id = b.store_id AND v.bundle_id = b.id
                WHERE vector_norm(v.embedding) > 0
            ) ", $query
        )
    };
}

#[derive(sqlx::FromRow)]
struct GalleryVector {
    product_id: Uuid,
    bundle_id: i64,
    accept_threshold: f32,
    suggest_only: bool,
    kind: String,
    embedding: Vector,
}

/// Read the current gallery inside a publisher's transaction.
pub(super) async fn load_current_gallery(
    conn: &mut PgConnection,
    store_id: Uuid,
    model_key: &str,
) -> anyhow::Result<Option<StoreGallery>> {
    match current_epoch(&mut *conn, store_id, model_key).await? {
        Some(epoch) => Ok(Some(load_gallery(conn, store_id, model_key, epoch).await?)),
        None => Ok(None),
    }
}

async fn current_epoch<'e>(
    executor: impl Executor<'e, Database = Postgres>,
    store_id: Uuid,
    model_key: &str,
) -> Result<Option<i64>, sqlx::Error> {
    sqlx::query_scalar(
        "SELECT epoch FROM recognition_store_state WHERE store_id = $1 AND model_key = $2",
    )
    .bind(store_id)
    .bind(model_key)
    .fetch_optional(executor)
    .await
}

async fn load_gallery<'e>(
    executor: impl Executor<'e, Database = Postgres>,
    store_id: Uuid,
    model_key: &str,
    epoch: i64,
) -> anyhow::Result<StoreGallery> {
    let mut rows = sqlx::query_as::<_, GalleryVector>(active_vector_query!(
        "$1",
        "$2",
        "$3",
        "SELECT product_id, bundle_id, accept_threshold, suggest_only, kind, embedding
         FROM active_vectors ORDER BY product_id, ordinal"
    ))
    .bind(store_id)
    .bind(model_key)
    .bind(epoch)
    .fetch(executor);
    let mut gallery = StoreGallery {
        store_id,
        model_key: model_key.to_owned(),
        epoch,
        dim: 0,
        bundles: Vec::new(),
        byte_size: 0,
    };
    while let Some(row) = rows.try_next().await? {
        let mut vector: Vec<f32> = row.embedding.into();
        if gallery.dim == 0 {
            gallery.dim = vector.len();
        }
        ensure!(
            gallery.dim == vector.len(),
            "mixed vector dimensions in recognition gallery"
        );
        let norm = vector
            .iter()
            .map(|&v| f64::from(v).powi(2))
            .sum::<f64>()
            .sqrt();
        for v in &mut vector {
            *v = (f64::from(*v) / norm) as f32;
        }
        if gallery
            .bundles
            .last()
            .is_none_or(|bundle| bundle.bundle_id != row.bundle_id)
        {
            gallery.bundles.push(CachedBundle {
                product_id: row.product_id,
                bundle_id: row.bundle_id,
                accept_threshold: row.accept_threshold,
                suggest_only: row.suggest_only,
                real_medoids: Vec::new(),
                centroid: None,
                partial_medoids: Vec::new(),
                margin_prototype: None,
            });
        }
        let bundle = gallery.bundles.last_mut().expect("bundle added above");
        match row.kind.as_str() {
            "real_medoid" => bundle.real_medoids.push(vector),
            "centroid" => {
                ensure!(
                    bundle.centroid.is_none(),
                    "multiple centroids in recognition bundle"
                );
                bundle.centroid = Some(vector);
            }
            "partial_medoid" => bundle.partial_medoids.push(vector),
            "margin_prototype" => {
                ensure!(
                    bundle.margin_prototype.replace(vector).is_none(),
                    "multiple margin prototypes in recognition bundle"
                );
            }
            _ => anyhow::bail!("unknown recognition gallery vector kind"),
        }
    }
    gallery.byte_size = gallery.measure_bytes();
    Ok(gallery)
}

#[derive(sqlx::FromRow)]
struct QueryHit {
    ordinality: i64,
    #[sqlx(flatten)]
    hit: GalleryHit,
}

pub async fn search_gallery_sql_batch(
    pool: &PgPool,
    store_id: Uuid,
    model_key: &str,
    epoch: i64,
    queries: &[&[f32]],
    limit: usize,
) -> anyhow::Result<Vec<Vec<GalleryHit>>> {
    let mut hits = vec![Vec::new(); queries.len()];
    if queries.is_empty() || limit == 0 {
        return Ok(hits);
    }
    let mut vectors = Vec::with_capacity(queries.len());
    for &query in queries {
        ensure!(
            crate::vector::embedding_column(query.len()).is_ok()
                && query.iter().all(|value| value.is_finite())
                && query.iter().any(|&value| value != 0.0),
            "invalid recognition gallery query vector"
        );
        vectors.push(Vector::from(query.to_vec()));
    }
    let rows = sqlx::query_as::<_, QueryHit>(active_vector_query!(
        "$2", "$3", "$4",
        "SELECT q.ordinality, hit.*
         FROM unnest($1::vector[]) WITH ORDINALITY AS q(embedding, ordinality)
         CROSS JOIN LATERAL (
             SELECT product_id, bundle_id, accept_threshold, suggest_only,
                    GREATEST(margin_prototype, CASE WHEN best_real IS NOT NULL AND centroid IS NOT NULL
                         THEN 0.8::real * best_real + 0.2::real * centroid
                         ELSE COALESCE(best_real, centroid) END) AS similarity
             FROM (
                 SELECT product_id, bundle_id, accept_threshold, suggest_only,
                        max(similarity) FILTER (WHERE kind = 'real_medoid') AS best_real,
                        max(similarity) FILTER (WHERE kind = 'centroid') AS centroid,
                        max(similarity) FILTER (WHERE kind = 'margin_prototype') AS margin_prototype
                 FROM (
                     SELECT v.*, CASE WHEN vector_dims(v.embedding) = vector_dims(q.embedding)
                                      THEN (1 - (v.embedding <=> q.embedding))::real END AS similarity
                     FROM active_vectors v WHERE v.kind IN ('real_medoid', 'centroid', 'margin_prototype')
                 ) similarities WHERE similarity IS NOT NULL
                 GROUP BY product_id, bundle_id, accept_threshold, suggest_only
             ) scored
             ORDER BY similarity DESC, product_id
             LIMIT $5
         ) hit
         ORDER BY q.ordinality, hit.similarity DESC, hit.product_id"
    ))
    .bind(vectors)
    .bind(store_id)
    .bind(model_key)
    .bind(epoch)
    .bind(i64::try_from(limit).unwrap_or(i64::MAX))
    .fetch_all(pool)
    .await?;
    for row in rows {
        hits[(row.ordinality - 1) as usize].push(row.hit);
    }
    Ok(hits)
}

#[cfg(test)]
mod tests;
