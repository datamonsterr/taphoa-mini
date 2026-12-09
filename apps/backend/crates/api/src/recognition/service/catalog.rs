use super::super::gallery_cache::{GalleryHit, StoreGallery};
use super::super::reranker::{self, RerankerWeights};
use crate::recognition::classify::GalleryAcceptance;
use crate::vector::{ScanSearch, VectorHit};
use serde::Deserialize;
use sqlx::PgPool;
use std::collections::{HashMap, HashSet};
use uuid::Uuid;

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
pub(super) struct ScanProduct {
    pub(super) id: Uuid,
    #[serde(flatten)]
    #[sqlx(flatten)]
    pub(super) info: ProductInfo,
}

#[derive(Deserialize)]
struct ScanHit {
    ordinality: usize,
    product_id: Uuid,
    similarity: f32,
}

#[derive(sqlx::FromRow)]
pub(crate) struct ScanCatalog {
    pub epoch: i64,
    pub serving_gallery: bool,
    pub policy_id: Option<i64>,
    #[sqlx(json(nullable))]
    pub(super) weights: Option<RerankerWeights>,
    pub(super) gates: Option<serde_json::Value>,
    pub(super) bandit_config: Option<serde_json::Value>,
    #[sqlx(json)]
    pub(super) products: Vec<ScanProduct>,
    #[sqlx(json)]
    hits: Vec<ScanHit>,
    #[sqlx(skip)]
    pub(in crate::recognition) gallery_acceptance: HashMap<Uuid, GalleryAcceptance>,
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
