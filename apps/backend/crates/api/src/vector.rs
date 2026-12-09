use async_trait::async_trait;
use std::{collections::HashMap, sync::RwLock};
use uuid::Uuid;

pub const VOTES_PER_PRODUCT: usize = 3;
pub const DEFAULT_EMBED_KNN: usize = 20;
pub const KNN_OVERFETCH: usize = 8;
pub const KNN_OVERFETCH_FLOOR: usize = 32;
pub const MAX_PRODUCT_REFERENCE_VECTORS: usize = crate::catalog::model::MAX_IMAGES * 2 * 7;

pub fn embed_knn() -> usize {
    std::env::var("EMBED_KNN")
        .ok()
        .and_then(|v| v.parse().ok())
        .filter(|n: &usize| *n > 0)
        .unwrap_or(DEFAULT_EMBED_KNN)
}

static EDGE_MODELS: std::sync::RwLock<Vec<String>> = std::sync::RwLock::new(Vec::new());

/// Marks an embedder model id (from the edge card) whose 768-d scores were calibrated on
/// max(reference, prototype) cosine, not SigLIP2 top-three voting.
pub fn register_edge_model(model: &str) {
    if let Ok(mut models) = EDGE_MODELS.write()
        && !models.iter().any(|m| m == model)
    {
        models.push(model.to_owned());
    }
}

fn is_edge_model(model: &str) -> bool {
    EDGE_MODELS
        .read()
        .is_ok_and(|models| models.iter().any(|m| m == model))
}

/// SigLIP2 retrieval v2 votes over 768-d vectors; edge models and other dimensions use max cosine.
pub fn uses_voting(model: &str, dim: usize) -> bool {
    dim == 768 && !is_edge_model(model)
}

pub fn search_limits(limit: usize, knn: usize) -> (usize, usize) {
    let votes = knn.max(limit.saturating_mul(VOTES_PER_PRODUCT));
    (
        votes
            .saturating_mul(KNN_OVERFETCH)
            .max(limit.saturating_mul(MAX_PRODUCT_REFERENCE_VECTORS))
            .max(KNN_OVERFETCH_FLOOR),
        votes,
    )
}

/// Capped per-product voting over reference hits, with prototype fallback.
pub fn voting_scores(
    mut references: Vec<VectorHit>,
    prototypes: Vec<VectorHit>,
    limit: usize,
) -> Vec<VectorHit> {
    let (fetch, budget) = search_limits(limit, embed_knn());
    let order = |a: &VectorHit, b: &VectorHit| {
        b.similarity
            .total_cmp(&a.similarity)
            .then_with(|| a.product_id.cmp(&b.product_id))
    };
    references.sort_by(order);
    let mut total_refs = HashMap::<Uuid, usize>::new();
    for hit in &references {
        *total_refs.entry(hit.product_id).or_default() += 1;
    }
    references.truncate(fetch);
    let mut counts = HashMap::<Uuid, usize>::new();
    let mut sums = HashMap::<Uuid, f32>::new();
    let mut votes = 0;
    for hit in references {
        let count = counts.entry(hit.product_id).or_default();
        if *count == VOTES_PER_PRODUCT {
            continue;
        }
        if votes == budget {
            break;
        }
        *count += 1;
        votes += 1;
        *sums.entry(hit.product_id).or_default() += hit.similarity;
    }
    let mut scores = HashMap::<Uuid, f32>::new();
    for (product_id, sum) in sums {
        let divisor = total_refs
            .get(&product_id)
            .copied()
            .unwrap_or(1)
            .clamp(1, VOTES_PER_PRODUCT);
        scores.insert(product_id, sum / divisor as f32);
    }
    for hit in prototypes {
        scores.entry(hit.product_id).or_insert(hit.similarity);
    }
    let mut hits: Vec<_> = scores
        .into_iter()
        .map(|(product_id, similarity)| VectorHit {
            product_id,
            similarity,
        })
        .collect();
    hits.sort_by(order);
    hits.truncate(limit);
    hits
}

/// SQL identifiers are selected only from this fixed allow-list, never from environment input.
pub fn embedding_column(dim: usize) -> anyhow::Result<&'static str> {
    match dim {
        384 => Ok("embedding"),
        768 => Ok("embedding_768"),
        1..=taphoa_recognition::edge::MAX_EMBEDDING_DIM => Ok("embedding_other"),
        _ => anyhow::bail!("unsupported embedding dimension {dim}"),
    }
}

#[derive(Debug, Clone, Copy, PartialEq)]
pub struct VectorHit {
    pub product_id: Uuid,
    pub similarity: f32,
}
pub struct ScanSearch {
    pub(crate) hits: Vec<Vec<VectorHit>>,
    pub(crate) catalog: crate::recognition::service::ScanCatalog,
}

#[async_trait]
pub trait VectorIndex: Send + Sync {
    async fn upsert(
        &self,
        store_id: Uuid,
        product_id: Uuid,
        image_id: Uuid,
        model: &str,
        embedding: Vec<f32>,
    ) -> anyhow::Result<()>;
    async fn search(
        &self,
        store_id: Uuid,
        model: &str,
        embedding: &[f32],
        limit: usize,
    ) -> anyhow::Result<Vec<VectorHit>>;
    /// One hit list per input vector, in input order. Adapters with a database
    /// should override this to share one connection and query across the batch.
    /// The fallback keeps other adapters bounded to one search at a time.
    async fn search_batch(
        &self,
        store_id: Uuid,
        model: &str,
        embeddings: &[&[f32]],
        limit: usize,
    ) -> anyhow::Result<Vec<Vec<VectorHit>>> {
        let mut hits = Vec::with_capacity(embeddings.len());
        for embedding in embeddings {
            hits.push(self.search(store_id, model, embedding, limit).await?);
        }
        Ok(hits)
    }
    /// Postgres can retrieve the candidates, their metadata and the policy snapshot together.
    async fn search_for_scan(
        &self,
        pool: &sqlx::PgPool,
        store_id: Uuid,
        model: &str,
        embeddings: &[&[f32]],
        limit: usize,
    ) -> anyhow::Result<ScanSearch> {
        let hits = self
            .search_batch(store_id, model, embeddings, limit)
            .await?;
        let product_ids = hits.iter().flatten().map(|hit| hit.product_id).collect();
        let catalog =
            crate::recognition::service::scan_catalog(pool, store_id, model, product_ids).await?;
        Ok(ScanSearch { hits, catalog })
    }
    async fn remove_product(&self, store_id: Uuid, product_id: Uuid) -> anyhow::Result<()>;
}
// None is an explicitly supplied prototype; Some(image) is a reference.
type ReferenceKey = (Uuid, Uuid, Option<Uuid>, String);
#[derive(Default)]
pub struct InMemoryVectorIndex {
    entries: RwLock<HashMap<ReferenceKey, Vec<f32>>>,
}
impl InMemoryVectorIndex {
    /// Supply a worker-computed prototype without changing the VectorIndex trait.
    pub fn upsert_prototype(
        &self,
        store_id: Uuid,
        product_id: Uuid,
        model: &str,
        embedding: Vec<f32>,
    ) -> anyhow::Result<()> {
        self.store_embedding(store_id, product_id, None, model, embedding)
    }

    fn store_embedding(
        &self,
        store_id: Uuid,
        product_id: Uuid,
        image_id: Option<Uuid>,
        model: &str,
        embedding: Vec<f32>,
    ) -> anyhow::Result<()> {
        norm(&embedding)?;
        let mut entries = self
            .entries
            .write()
            .map_err(|_| anyhow::anyhow!("vector index lock poisoned"))?;
        anyhow::ensure!(
            entries
                .iter()
                .all(|((_, _, _, m), v)| m != model || v.len() == embedding.len()),
            "model embedding dimension mismatch"
        );
        entries.insert((store_id, product_id, image_id, model.into()), embedding);
        Ok(())
    }
}
fn norm(embedding: &[f32]) -> anyhow::Result<f64> {
    anyhow::ensure!(
        !embedding.is_empty() && embedding.iter().all(|x| x.is_finite()),
        "embedding must be finite and nonempty"
    );
    let norm = embedding
        .iter()
        .map(|&x| f64::from(x).powi(2))
        .sum::<f64>()
        .sqrt();
    anyhow::ensure!(norm > 0., "embedding must have nonzero norm");
    Ok(norm)
}
#[async_trait]
impl VectorIndex for InMemoryVectorIndex {
    async fn upsert(
        &self,
        store_id: Uuid,
        product_id: Uuid,
        image_id: Uuid,
        model: &str,
        embedding: Vec<f32>,
    ) -> anyhow::Result<()> {
        self.store_embedding(store_id, product_id, Some(image_id), model, embedding)
    }

    async fn search(
        &self,
        store_id: Uuid,
        model: &str,
        embedding: &[f32],
        limit: usize,
    ) -> anyhow::Result<Vec<VectorHit>> {
        let query_norm = norm(embedding)?;
        let entries = self
            .entries
            .read()
            .map_err(|_| anyhow::anyhow!("vector index lock poisoned"))?;
        if uses_voting(model, embedding.len()) {
            let mut references = Vec::new();
            let mut prototypes = Vec::new();
            for ((store, product, image, m), vector) in entries.iter() {
                if *store != store_id || m != model {
                    continue;
                }
                anyhow::ensure!(
                    vector.len() == embedding.len(),
                    "model embedding dimension mismatch"
                );
                let dot = embedding
                    .iter()
                    .zip(vector)
                    .map(|(&a, &b)| f64::from(a) * f64::from(b))
                    .sum::<f64>();
                let similarity = (dot / (query_norm * norm(vector)?)).clamp(-1., 1.) as f32;
                let hit = VectorHit {
                    product_id: *product,
                    similarity,
                };
                if image.is_some() {
                    references.push(hit);
                } else {
                    prototypes.push(hit);
                }
            }
            return Ok(voting_scores(references, prototypes, limit));
        }

        let mut best: HashMap<Uuid, f32> = HashMap::new();
        for ((store, product, _, m), vector) in entries.iter() {
            if *store != store_id || m != model {
                continue;
            }
            anyhow::ensure!(
                vector.len() == embedding.len(),
                "model embedding dimension mismatch"
            );
            let dot = embedding
                .iter()
                .zip(vector)
                .map(|(&a, &b)| f64::from(a) * f64::from(b))
                .sum::<f64>();
            let similarity = (dot / (query_norm * norm(vector)?)).clamp(-1., 1.) as f32;
            best.entry(*product)
                .and_modify(|old| *old = old.max(similarity))
                .or_insert(similarity);
        }
        let mut hits: Vec<_> = best
            .into_iter()
            .map(|(product_id, similarity)| VectorHit {
                product_id,
                similarity,
            })
            .collect();
        hits.sort_by(|a, b| {
            b.similarity
                .total_cmp(&a.similarity)
                .then_with(|| a.product_id.cmp(&b.product_id))
        });
        hits.truncate(limit);
        Ok(hits)
    }
    async fn remove_product(&self, store_id: Uuid, product_id: Uuid) -> anyhow::Result<()> {
        self.entries
            .write()
            .map_err(|_| anyhow::anyhow!("vector index lock poisoned"))?
            .retain(|(store, product, _, _), _| *store != store_id || *product != product_id);
        Ok(())
    }
}
#[cfg(test)]
mod tests {
    use super::*;
    #[tokio::test]
    async fn cosine_best_reference_scope_upsert_remove_and_limit() {
        let index = InMemoryVectorIndex::default();
        let (store, other, p1, p2) = (
            Uuid::new_v4(),
            Uuid::new_v4(),
            Uuid::new_v4(),
            Uuid::new_v4(),
        );
        let image = Uuid::new_v4();
        for (s, p, i, m, v) in [
            (store, p1, image, "m", vec![0., 2.]),
            (store, p1, Uuid::new_v4(), "m", vec![4., 0.]),
            (store, p2, Uuid::new_v4(), "m", vec![1., 1.]),
            (other, p2, Uuid::new_v4(), "m", vec![1., 0.]),
            (store, p2, Uuid::new_v4(), "other", vec![1., 0.]),
        ] {
            index.upsert(s, p, i, m, v).await.unwrap();
        }
        let hits = index.search(store, "m", &[2., 0.], 10).await.unwrap();
        assert_eq!(hits.len(), 2);
        assert_eq!(
            hits[0],
            VectorHit {
                product_id: p1,
                similarity: 1.
            }
        );
        assert!((hits[1].similarity - 0.70710677).abs() < 1e-6);
        assert_eq!(
            index.search(store, "m", &[2., 0.], 1).await.unwrap().len(),
            1
        );
        index
            .upsert(store, p1, image, "m", vec![-1., 0.])
            .await
            .unwrap();
        index.remove_product(store, p1).await.unwrap();
        assert_eq!(
            index.search(store, "m", &[1., 0.], 10).await.unwrap().len(),
            1
        );
        index.remove_product(store, p2).await.unwrap();
        assert_eq!(
            index.search(other, "m", &[1., 0.], 10).await.unwrap().len(),
            1
        );
        assert_eq!(
            index
                .search(store, "other", &[1., 0.], 10)
                .await
                .unwrap()
                .len(),
            0
        );
    }
    #[tokio::test]
    async fn rejects_invalid_embeddings_and_dimension_mismatch() {
        let index = InMemoryVectorIndex::default();
        let id = Uuid::nil();
        for vector in [
            vec![],
            vec![0., 0.],
            vec![f32::NAN, 1.],
            vec![f32::INFINITY],
        ] {
            assert!(index.upsert(id, id, id, "m", vector).await.is_err());
        }
        index.upsert(id, id, id, "m", vec![1., 0.]).await.unwrap();
        assert!(index.upsert(id, id, id, "m", vec![1.]).await.is_err());
        assert!(index.search(id, "m", &[1.], 1).await.is_err());
    }

    #[test]
    fn overfetch_reserves_capacity_for_distinct_augmented_products() {
        let (fetch, votes) = search_limits(5, DEFAULT_EMBED_KNN);
        assert!(fetch >= 5 * 210);
        assert_eq!(votes, 20);
        assert_eq!(search_limits(10, 7).1, 30);
    }

    #[test]
    fn embedding_column_maps_dimensions_or_rejects() {
        assert_eq!(embedding_column(384).unwrap(), "embedding");
        assert_eq!(embedding_column(768).unwrap(), "embedding_768");
        assert_eq!(embedding_column(1152).unwrap(), "embedding_other");
        assert!(embedding_column(taphoa_recognition::edge::MAX_EMBEDDING_DIM + 1).is_err());
        assert!(embedding_column(0).is_err());
    }

    #[test]
    fn voting_caps_votes_and_falls_back_to_prototypes() {
        let (a, b) = (Uuid::from_u128(1), Uuid::from_u128(2));
        let hit = |product_id, similarity| VectorHit {
            product_id,
            similarity,
        };
        let refs = vec![hit(a, 0.9), hit(a, 0.9), hit(a, 0.9), hit(a, 0.9)];
        let out = voting_scores(refs, vec![hit(b, 0.4)], 5);
        assert_eq!(out[0].product_id, a);
        assert!((out[0].similarity - 0.9).abs() < 1e-6);
        assert_eq!(out[1].product_id, b);
    }

    #[tokio::test]
    async fn default_path_384_preserves_current_max_similarity_results() {
        let index = InMemoryVectorIndex::default();
        let store = Uuid::new_v4();
        let p = Uuid::new_v4();
        let mut v1 = vec![0.0_f32; 384];
        let mut v2 = vec![0.0_f32; 384];
        v1[0] = 1.0;
        v2[0] = 0.8;
        index
            .upsert(store, p, Uuid::new_v4(), "m", v1.clone())
            .await
            .unwrap();
        index
            .upsert(store, p, Uuid::new_v4(), "m", v2.clone())
            .await
            .unwrap();

        let mut query = vec![0.0_f32; 384];
        query[0] = 1.0;
        let hits = index.search(store, "m", &query, 5).await.unwrap();
        assert_eq!(hits.len(), 1);
        assert_eq!(hits[0].product_id, p);
        // Under current/default 384 path, max similarity is 1.0 (NOT divided by 3)
        assert_eq!(hits[0].similarity, 1.0);
    }

    #[tokio::test]
    async fn voting_rewards_three_hits_and_prototype_fallback_on_768_vectors() {
        let index = InMemoryVectorIndex::default();
        let (store, supported, singleton, fallback) = (
            Uuid::new_v4(),
            Uuid::new_v4(),
            Uuid::new_v4(),
            Uuid::new_v4(),
        );
        for score in [0.91_f32, 0.90, 0.89, 0.10] {
            let mut v = vec![0.0_f32; 768];
            v[0] = score;
            v[1] = (1. - score * score).sqrt();
            index
                .upsert(store, supported, Uuid::new_v4(), "m", v)
                .await
                .unwrap();
        }
        let mut v_single = vec![0.0_f32; 768];
        v_single[0] = 1.0;
        index
            .upsert(store, singleton, Uuid::new_v4(), "m", v_single.clone())
            .await
            .unwrap();

        index
            .upsert_prototype(store, supported, "m", v_single.clone())
            .unwrap();
        index
            .upsert_prototype(store, singleton, "m", v_single.clone())
            .unwrap();

        let mut v_fb = vec![0.0_f32; 768];
        v_fb[0] = 0.82;
        v_fb[1] = (1. - 0.82_f32.powi(2)).sqrt();
        index.upsert_prototype(store, fallback, "m", v_fb).unwrap();

        let mut query = vec![0.0_f32; 768];
        query[0] = 1.0;
        let hits = index.search(store, "m", &query, 3).await.unwrap();
        assert_eq!(
            hits.iter().map(|h| h.product_id).collect::<Vec<_>>(),
            vec![singleton, supported, fallback]
        );
        for (hit, expected) in hits.iter().zip([1.0, 0.90, 0.82]) {
            assert!((hit.similarity - expected).abs() < 1e-6);
        }
    }

    #[tokio::test]
    async fn edge_model_scores_768_by_max_reference_not_voting() {
        let (index, store, product) = (
            InMemoryVectorIndex::default(),
            Uuid::new_v4(),
            Uuid::new_v4(),
        );
        register_edge_model("edge-unit");
        let axis = |at: usize| {
            let mut v = vec![0.0_f32; 768];
            v[at] = 1.0;
            v
        };
        for at in [0, 1, 2] {
            index
                .upsert(store, product, Uuid::new_v4(), "edge-unit", axis(at))
                .await
                .unwrap();
        }
        index
            .upsert(store, product, Uuid::new_v4(), "siglip-unit", axis(0))
            .await
            .unwrap();
        for at in [1, 2] {
            index
                .upsert(store, product, Uuid::new_v4(), "siglip-unit", axis(at))
                .await
                .unwrap();
        }
        let edge = index.search(store, "edge-unit", &axis(0), 5).await.unwrap();
        assert!((edge[0].similarity - 1.0).abs() < 1e-6);
        let voted = index
            .search(store, "siglip-unit", &axis(0), 5)
            .await
            .unwrap();
        assert!((voted[0].similarity - 1.0 / 3.0).abs() < 1e-6);
    }
}
