//! Voice scan observation, top-N selection, and proposals for cart edits and catalog enrollment.

mod edit;
mod enroll;
mod observe;

use self::edit::ProposeCartEdit;
use self::enroll::EnrollFromVoice;
use self::observe::ObserveScan;
use super::{MAX_ROWS, Tool, ToolError};
use crate::ApiResult;
use serde::{Deserialize, Serialize};
use serde_json::Value;
use sqlx::{PgExecutor, PgPool};
use std::collections::HashMap;
use std::sync::Arc;
use uuid::Uuid;

pub(super) fn all() -> [Arc<dyn Tool>; 3] {
    [
        Arc::new(ObserveScan),
        Arc::new(ProposeCartEdit),
        Arc::new(EnrollFromVoice),
    ]
}

#[derive(Clone, Copy, Debug, Deserialize, Serialize, PartialEq, Eq)]
#[serde(rename_all = "snake_case")]
pub enum CartOperation {
    SwapSku,
    ChangeQty,
    RemoveFp,
    AddMissed,
    SelectTopN,
}

#[derive(Clone, Copy, Debug, Deserialize, Serialize, PartialEq, Eq)]
#[serde(rename_all = "snake_case")]
pub enum LiveCardKind {
    AskCount,
    DetectedList,
    Confirm,
}

#[derive(Clone, Debug, Deserialize, Serialize, PartialEq, Eq)]
pub struct LiveCardOption {
    pub label: String,
    pub value: String,
}

#[derive(Clone, Debug, Deserialize, Serialize, PartialEq, Eq)]
pub struct LiveCard {
    pub kind: LiveCardKind,
    pub prompt: String,
    pub options: Vec<LiveCardOption>,
    pub auto_dismiss: bool,
    pub tts_reply: String,
}

#[derive(Clone, Debug, Deserialize, Serialize, PartialEq)]
pub struct DetectionAlternative {
    pub product_id: Uuid,
    pub name: Option<String>,
    pub price: Option<i64>,
    pub confidence: f64,
}

#[derive(Clone, Debug, Deserialize, Serialize, PartialEq)]
pub struct ObservedDetection {
    pub detection_id: Uuid,
    pub proposal_id: Option<Uuid>,
    pub product_id: Option<Uuid>,
    pub name: Option<String>,
    pub price: Option<i64>,
    pub confidence: f64,
    pub match_class: String,
    pub bbox: Vec<f32>,
    pub alternatives: Vec<DetectionAlternative>,
    #[serde(skip)]
    pub position: i16,
}

#[derive(Deserialize, Serialize)]
pub struct CartEdit {
    pub scan_id: Uuid,
    pub cart_id: Option<Uuid>,
    pub cart_revision: i32,
    pub operation: CartOperation,
    pub proposal_id: Option<Uuid>,
    pub from_product_id: Option<Uuid>,
    pub to_product_id: Option<Uuid>,
    pub quantity: Option<i32>,
    pub bbox: Option<[f32; 4]>,
    pub reason: Option<String>,
    pub tts_reply: String,
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub expected_count: Option<usize>,
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub selected_detections: Option<Vec<ObservedDetection>>,
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub excluded_detections: Option<Vec<ObservedDetection>>,
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub live_card: Option<LiveCard>,
}

#[derive(Serialize, sqlx::FromRow)]
struct ProductMatch {
    product_id: Uuid,
    name: Option<String>,
}

pub async fn scan_exists(db: impl PgExecutor<'_>, store: Uuid, scan: Uuid) -> ApiResult<bool> {
    Ok(
        sqlx::query_scalar("SELECT EXISTS(SELECT 1 FROM scans WHERE store_id=$1 AND id=$2)")
            .bind(store)
            .bind(scan)
            .fetch_one(db)
            .await?,
    )
}

pub async fn import_exists(db: impl PgExecutor<'_>, store: Uuid, import: Uuid) -> ApiResult<bool> {
    Ok(sqlx::query_scalar(
        "SELECT EXISTS(SELECT 1 FROM recognition_imports WHERE store_id=$1 AND id=$2)",
    )
    .bind(store)
    .bind(import)
    .fetch_one(db)
    .await?)
}

fn sanitize_confidence(value: f64) -> f64 {
    if value.is_finite() && value >= 0.0 {
        value
    } else {
        0.0
    }
}

fn match_class_rank(match_class: &str) -> u8 {
    match match_class {
        "matched" => 2,
        "ambiguous" => 1,
        _ => 0,
    }
}

/// Orders detections by descending confidence (breaking ties deterministically by
/// match class, identified product presence, scan position, detection id, and
/// proposal id), then splits into `(selected_detections, excluded_detections)`.
pub fn rank_top_n_detections(
    detections: &[ObservedDetection],
    expected_count: usize,
) -> (Vec<ObservedDetection>, Vec<ObservedDetection>) {
    let mut ranked: Vec<ObservedDetection> = detections
        .iter()
        .cloned()
        .map(|mut detection| {
            detection.confidence = sanitize_confidence(detection.confidence);
            detection
        })
        .collect();
    ranked.sort_by(|a, b| {
        b.confidence
            .total_cmp(&a.confidence)
            .then_with(|| match_class_rank(&b.match_class).cmp(&match_class_rank(&a.match_class)))
            .then_with(|| b.product_id.is_some().cmp(&a.product_id.is_some()))
            .then_with(|| a.position.cmp(&b.position))
            .then_with(|| a.detection_id.cmp(&b.detection_id))
            .then_with(|| a.proposal_id.cmp(&b.proposal_id))
    });
    let split_at = expected_count.min(ranked.len());
    let excluded = ranked.split_off(split_at);
    (ranked, excluded)
}

#[derive(sqlx::FromRow)]
struct ObservedDetectionRow {
    detection_id: Uuid,
    proposal_id: Option<Uuid>,
    position: i16,
    bbox: Vec<f32>,
    score: f32,
    match_class: String,
    candidates: Value,
    candidate_features: Option<Value>,
    product_id: Option<Uuid>,
    product_name: Option<String>,
    product_price: Option<i64>,
}

#[derive(sqlx::FromRow)]
struct ProductInfoRow {
    id: Uuid,
    name: Option<String>,
    price: i64,
}

const OBSERVE_SCAN_SQL: &str = "SELECT
        d.id AS detection_id,
        COALESCE(o.proposal_id, d.proposal_id) AS proposal_id,
        d.position,
        d.bbox,
        d.score,
        d.match AS match_class,
        d.candidates,
        o.candidate_features,
        p.id AS product_id,
        p.name AS product_name,
        p.price AS product_price
    FROM scans s
    JOIN detections d
        ON d.store_id = s.store_id AND d.scan_id = s.id
    LEFT JOIN recognition_observations o
        ON o.store_id = s.store_id AND o.scan_id = s.id AND o.detection_id = d.id
    LEFT JOIN products p
        ON p.store_id = s.store_id
       AND NOT p.archived
       AND p.id::text = COALESCE(
           d.candidates->0->>'product_id',
           o.candidate_features->0->>'product_id'
       )
    WHERE s.store_id = $1 AND s.id = $2
    ORDER BY d.position ASC, d.id ASC
    LIMIT $3";

fn parse_candidate_list(
    candidates: &Value,
    candidate_features: Option<&Value>,
) -> Vec<DetectionAlternative> {
    let source = candidates
        .as_array()
        .filter(|arr| !arr.is_empty())
        .or_else(|| {
            candidate_features
                .and_then(Value::as_array)
                .filter(|arr| !arr.is_empty())
        });
    let Some(items) = source else {
        return Vec::new();
    };
    items
        .iter()
        .filter_map(|item| {
            let product_id = item
                .get("product_id")
                .and_then(Value::as_str)
                .and_then(|s| s.parse::<Uuid>().ok())?;
            let confidence = item
                .get("similarity")
                .or_else(|| item.get("visual_similarity"))
                .or_else(|| item.get("confidence"))
                .and_then(Value::as_f64)
                .map_or(0.0, sanitize_confidence);
            let name = item
                .get("name")
                .and_then(Value::as_str)
                .map(str::trim)
                .filter(|s| !s.is_empty())
                .map(str::to_owned);
            let price = item.get("price").and_then(Value::as_i64);
            Some(DetectionAlternative {
                product_id,
                name,
                price,
                confidence,
            })
        })
        .collect()
}

fn map_observed_rows(
    rows: Vec<ObservedDetectionRow>,
    catalog: &HashMap<Uuid, (Option<String>, i64)>,
) -> Vec<ObservedDetection> {
    rows.into_iter()
        .map(|row| {
            let mut parsed = parse_candidate_list(&row.candidates, row.candidate_features.as_ref());
            for alt in &mut parsed {
                if let Some((name, price)) = catalog.get(&alt.product_id) {
                    if alt.name.is_none() {
                        alt.name = name.clone();
                    }
                    if alt.price.is_none() {
                        alt.price = Some(*price);
                    }
                }
            }
            let is_unknown = row.match_class == "unknown";
            let (product_id, name, price, confidence, alternatives) = if is_unknown {
                let confidence = parsed
                    .first()
                    .map_or(0.0, |cand| sanitize_confidence(cand.confidence));
                (None, None, None, confidence, parsed)
            } else {
                let mut iter = parsed.into_iter();
                let top = iter.next();
                let alternatives: Vec<DetectionAlternative> = iter.collect();
                let top_product_id = row
                    .product_id
                    .or_else(|| top.as_ref().map(|c| c.product_id));
                let top_name = row
                    .product_name
                    .or_else(|| top.as_ref().and_then(|c| c.name.clone()))
                    .or_else(|| {
                        top_product_id.and_then(|id| catalog.get(&id).and_then(|(n, _)| n.clone()))
                    });
                let top_price = row
                    .product_price
                    .or_else(|| top.as_ref().and_then(|c| c.price))
                    .or_else(|| top_product_id.and_then(|id| catalog.get(&id).map(|(_, p)| *p)));
                let confidence = top.map_or_else(
                    || sanitize_confidence(f64::from(row.score)),
                    |c| sanitize_confidence(c.confidence),
                );
                (
                    top_product_id,
                    top_name,
                    top_price,
                    confidence,
                    alternatives,
                )
            };
            ObservedDetection {
                detection_id: row.detection_id,
                proposal_id: row.proposal_id,
                product_id,
                name,
                price,
                confidence,
                match_class: row.match_class,
                bbox: row.bbox,
                alternatives,
                position: row.position,
            }
        })
        .collect()
}

async fn load_scan_detections(
    db: &PgPool,
    store: Uuid,
    scan_id: Uuid,
) -> Result<Vec<ObservedDetection>, ToolError> {
    let rows: Vec<ObservedDetectionRow> = sqlx::query_as(OBSERVE_SCAN_SQL)
        .bind(store)
        .bind(scan_id)
        .bind((MAX_ROWS + 1) as i64)
        .fetch_all(db)
        .await?;
    let mut missing_ids = Vec::new();
    for row in &rows {
        for cand in parse_candidate_list(&row.candidates, row.candidate_features.as_ref()) {
            if (cand.name.is_none() || cand.price.is_none())
                && !missing_ids.contains(&cand.product_id)
            {
                missing_ids.push(cand.product_id);
            }
        }
    }
    let mut catalog = HashMap::new();
    if !missing_ids.is_empty() {
        let products: Vec<ProductInfoRow> = sqlx::query_as(
            "SELECT id, name, price FROM products
             WHERE store_id = $1 AND NOT archived AND id = ANY($2)",
        )
        .bind(store)
        .bind(&missing_ids)
        .fetch_all(db)
        .await?;
        for product in products {
            catalog.insert(product.id, (product.name, product.price));
        }
    }
    Ok(map_observed_rows(rows, &catalog))
}

#[cfg(test)]
mod tests;
