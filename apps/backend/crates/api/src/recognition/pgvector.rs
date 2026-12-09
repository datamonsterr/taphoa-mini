//! Postgres adapter of [`VectorIndex`] over the pgvector `product_embeddings`
//! table (architecture §5.3, data-model §3.3). Search returns max cosine similarity (384-d
//! legacy and edge-card embedders) or top-three reference voting (SigLIP2 768-d retrieval v2),
//! scoped by model identity and dimension.
use super::service::{ScanCatalog, scan_catalog_sql};
use crate::vector::{
    ScanSearch, VectorHit, VectorIndex, embed_knn, embedding_column, search_limits, uses_voting,
};
use async_trait::async_trait;
use pgvector::Vector;
use sqlx::PgPool;
use uuid::Uuid;

/// Over-fetch rows from the nearest-neighbor scan so per-product grouping stays
/// meaningful when a product has several reference embeddings (docs §3.3).
const OVERFETCH: usize = 8;
const OVERFETCH_FLOOR: usize = 32;

/// Shared by checkout and catalog duplicate detection. The distance-ordered,
/// bounded reference CTE retains the HNSW access path; prototypes are few per
/// store and scored directly. No kind filter: crop and cutout both contribute.
/// Parameters: query vector, store, model, reference overfetch, product limit.
/// Scans use the same scoring through `scan_search_products` (migration 1901); the parity
/// test `scan_search_function_matches_search_sql` in tests/recognition_vector.rs pins both.
pub const SEARCH_SQL: &str = "WITH nearest AS MATERIALIZED (
    SELECT e.product_id, e.embedding <=> $1::vector AS distance
    FROM product_embeddings e
    WHERE e.store_id = $2 AND e.model = $3 AND e.embedding IS NOT NULL
      AND EXISTS (SELECT 1 FROM products p
                  WHERE p.id = e.product_id AND p.store_id = $2 AND NOT p.archived)
    ORDER BY e.embedding <=> $1::vector
    LIMIT $4
), scores AS (
    SELECT product_id, 1 - distance AS similarity FROM nearest
    UNION ALL
    SELECT proto.product_id, 1 - (proto.embedding <=> $1::vector) AS similarity
    FROM product_prototypes proto
    JOIN products p ON p.id = proto.product_id
    WHERE proto.store_id = $2 AND proto.model = $3 AND proto.embedding IS NOT NULL
      AND p.store_id = $2 AND NOT p.archived
)
SELECT product_id, max(similarity)::real AS similarity
FROM scores
GROUP BY product_id
ORDER BY similarity DESC, product_id
LIMIT $5";

/// Distance-ordered bounded CTE for 768-d retrieval v2 with kNN voting. Cap each product
/// at three votes before the neighborhood limit so augmented references cannot monopolize it.
/// Missing votes contribute zero.
/// Parameters: query, store, model, reference overfetch, product limit, voting budget.
pub const SEARCH_SQL_768: &str =
    "SELECT product_id, similarity FROM scan_search_products_768($1::vector, $2, $3, $4, $5, $6)";

// One statement, one exchange: the scoring lives in `scan_search_products` (migration
// 1901, same SQL as `SEARCH_SQL`), whose function-level SET supplies the HNSW iterative
// scan settings that a transaction with SET LOCAL would otherwise need. The correlated
// LATERAL keeps the bounded HNSW access path; all detections share one pool connection.
const BATCH_SEARCH_384: &str = "SELECT q.ordinality, hit.product_id, hit.similarity
    FROM unnest($3::vector[]) WITH ORDINALITY AS q(embedding, ordinality)
    CROSS JOIN LATERAL scan_search_products(q.embedding, $1, $2, $4, $5) AS hit";
/// Edge-card embedders: max(reference, prototype) cosine over `embedding_768` (migration 2308).
/// Parameters: query, store, model, reference overfetch, product limit.
pub const SEARCH_SQL_768_MAX: &str =
    "SELECT product_id, similarity FROM scan_search_products_768_max($1::vector, $2, $3, $4, $5)";
const BATCH_SEARCH_768_MAX: &str = "SELECT q.ordinality, hit.product_id, hit.similarity
    FROM unnest($3::vector[]) WITH ORDINALITY AS q(embedding, ordinality)
    CROSS JOIN LATERAL scan_search_products_768_max(q.embedding, $1, $2, $4, $5) AS hit";
const BATCH_SEARCH_768: &str = "SELECT q.ordinality, hit.product_id, hit.similarity
    FROM unnest($3::vector[]) WITH ORDINALITY AS q(embedding, ordinality)
    CROSS JOIN LATERAL scan_search_products_768(q.embedding, $1, $2, $4, $5, $6) AS hit";

const BATCH_SEARCH_OTHER: &str = "SELECT q.ordinality, hit.product_id, hit.similarity
    FROM unnest($3::vector[]) WITH ORDINALITY AS q(embedding, ordinality)
    CROSS JOIN LATERAL scan_search_products_other(q.embedding, $1, $2, $4, $5) AS hit";

pub struct PgVectorIndex {
    pool: PgPool,
}
impl PgVectorIndex {
    pub fn new(pool: PgPool) -> Self {
        Self { pool }
    }
}

/// Same validity rules as `InMemoryVectorIndex`, plus the supported column dimensions.
fn validate(embedding: &[f32]) -> anyhow::Result<()> {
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
    embedding_column(embedding.len())?;
    Ok(())
}

#[async_trait]
impl VectorIndex for PgVectorIndex {
    async fn upsert(
        &self,
        store_id: Uuid,
        product_id: Uuid,
        image_id: Uuid,
        model: &str,
        embedding: Vec<f32>,
    ) -> anyhow::Result<()> {
        validate(&embedding)?;
        let column = embedding_column(embedding.len())?;
        sqlx::query(sqlx::AssertSqlSafe(format!(
            "INSERT INTO product_embeddings (store_id, product_id, image_id, model, {column})
             VALUES ($1, $2, $3, $4, $5)
             ON CONFLICT (store_id, product_id, image_id, model, kind)
             DO UPDATE SET {column} = EXCLUDED.{column}"
        )))
        .bind(store_id)
        .bind(product_id)
        .bind(image_id)
        .bind(model)
        .bind(Vector::from(embedding))
        .execute(&self.pool)
        .await?;
        Ok(())
    }

    async fn search(
        &self,
        store_id: Uuid,
        model: &str,
        embedding: &[f32],
        limit: usize,
    ) -> anyhow::Result<Vec<VectorHit>> {
        Ok(self
            .search_batch(store_id, model, &[embedding], limit)
            .await?
            .pop()
            .unwrap_or_default())
    }

    async fn search_batch(
        &self,
        store_id: Uuid,
        model: &str,
        embeddings: &[&[f32]],
        limit: usize,
    ) -> anyhow::Result<Vec<Vec<VectorHit>>> {
        if embeddings.is_empty() {
            return Ok(Vec::new());
        }
        let batch = SearchBatch::new(model, embeddings, limit)?;
        let sql = sqlx::AssertSqlSafe(format!(
            "{} ORDER BY q.ordinality, hit.similarity DESC, hit.product_id",
            batch.sql()
        ));
        let query = sqlx::query_as(sql)
            .bind(store_id)
            .bind(model)
            .bind(batch.vectors)
            .bind(batch.fetch)
            .bind(batch.limit);
        let query = match batch.votes {
            Some(votes) => query.bind(votes),
            None => query,
        };
        let rows: Vec<(i64, Uuid, f32)> = query.fetch_all(&self.pool).await?;
        let mut hits = vec![Vec::new(); embeddings.len()];
        for (ordinality, product_id, similarity) in rows {
            hits[(ordinality - 1) as usize].push(VectorHit {
                product_id,
                similarity,
            });
        }
        Ok(hits)
    }

    async fn search_for_scan(
        &self,
        _pool: &PgPool,
        store_id: Uuid,
        model: &str,
        embeddings: &[&[f32]],
        limit: usize,
    ) -> anyhow::Result<ScanSearch> {
        let batch = SearchBatch::new(model, embeddings, limit)?;
        let sql = scan_catalog_sql(batch.sql());
        let query = sqlx::query_as::<_, ScanCatalog>(sql)
            .bind(store_id)
            .bind(model)
            .bind(batch.vectors)
            .bind(batch.fetch)
            .bind(batch.limit);
        let query = match batch.votes {
            Some(votes) => query.bind(votes),
            None => query,
        };
        Ok(query
            .fetch_one(&self.pool)
            .await?
            .into_search(embeddings.len()))
    }

    async fn remove_product(&self, store_id: Uuid, product_id: Uuid) -> anyhow::Result<()> {
        let mut tx = self.pool.begin().await?;
        sqlx::query("DELETE FROM product_embeddings WHERE store_id = $1 AND product_id = $2")
            .bind(store_id)
            .bind(product_id)
            .execute(&mut *tx)
            .await?;
        sqlx::query("DELETE FROM product_prototypes WHERE store_id = $1 AND product_id = $2")
            .bind(store_id)
            .bind(product_id)
            .execute(&mut *tx)
            .await?;
        tx.commit().await?;
        Ok(())
    }
}

struct SearchBatch {
    dim: usize,
    voting: bool,
    vectors: Vec<Vector>,
    fetch: i64,
    limit: i64,
    votes: Option<i64>,
}

impl SearchBatch {
    fn new(model: &str, embeddings: &[&[f32]], limit: usize) -> anyhow::Result<Self> {
        let dim = embeddings.first().map_or(384, |embedding| embedding.len());
        for embedding in embeddings {
            validate(embedding)?;
            anyhow::ensure!(embedding.len() == dim, "mixed embedding dimensions");
        }
        let fetch = limit.saturating_mul(OVERFETCH).max(OVERFETCH_FLOOR);
        let voting = uses_voting(model, dim);
        let (fetch, votes) = if voting {
            let (fetch, votes) = search_limits(limit, embed_knn());
            (fetch, Some(i64::try_from(votes).unwrap_or(i64::MAX)))
        } else {
            (fetch, None)
        };
        Ok(Self {
            dim,
            voting,
            vectors: embeddings
                .iter()
                .map(|embedding| Vector::from(embedding.to_vec()))
                .collect(),
            fetch: i64::try_from(fetch).unwrap_or(i64::MAX),
            limit: i64::try_from(limit).unwrap_or(i64::MAX),
            votes,
        })
    }

    fn sql(&self) -> &'static str {
        match self.dim {
            384 => BATCH_SEARCH_384,
            768 if self.voting => BATCH_SEARCH_768,
            768 => BATCH_SEARCH_768_MAX,
            _ => BATCH_SEARCH_OTHER,
        }
    }
}
