//! Voice scan observation, top-N selection, and proposals for cart edits and catalog enrollment.
use super::{
    MAX_ROWS, Tool, ToolContext, ToolError, ToolKind, ToolOutput,
    propose::draft,
    queries::{invalid, schema},
    truncate, vnd,
};
use crate::{
    ApiResult,
    auth::{self, Action, data::pool},
    catalog::model::{BARCODE_MAX, NAME_MAX, UNIT_MAX},
};
use async_trait::async_trait;
use serde::{Deserialize, Serialize};
use serde_json::{Value, json};
use sqlx::{PgExecutor, PgPool};
use std::{collections::HashMap, sync::Arc};
use uuid::Uuid;

struct ObserveScan;
struct ProposeCartEdit;
struct EnrollFromVoice;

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

#[derive(Deserialize)]
#[serde(deny_unknown_fields)]
struct ObserveScanArgs {
    scan_id: Uuid,
    expected_count: Option<usize>,
}

#[derive(Deserialize)]
#[serde(deny_unknown_fields)]
struct CartArgs {
    scan_id: Uuid,
    operation: CartOperation,
    cart_id: Option<Uuid>,
    #[serde(default)]
    cart_revision: i32,
    proposal_id: Option<Uuid>,
    detection_id: Option<Uuid>,
    target_query: Option<String>,
    product_id: Option<Uuid>,
    product_query: Option<String>,
    quantity: Option<i32>,
    expected_count: Option<usize>,
    bbox: Option<[f32; 4]>,
    reason: Option<String>,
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

#[derive(Deserialize)]
#[serde(deny_unknown_fields)]
struct EnrollArgs {
    name: String,
    price: i64,
    #[serde(default = "default_unit")]
    unit: String,
    barcode: Option<String>,
    recognition_import_id: Option<Uuid>,
}

fn default_unit() -> String {
    "cái".into()
}

#[derive(Serialize, sqlx::FromRow)]
struct ProductMatch {
    product_id: Uuid,
    name: Option<String>,
}

#[derive(Serialize, sqlx::FromRow)]
struct DetectionMatch {
    proposal_id: Uuid,
    detection_id: Option<Uuid>,
    product_id: Option<Uuid>,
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

fn count_quick_options() -> Vec<LiveCardOption> {
    ["1", "2", "3", "4", "5+"]
        .into_iter()
        .map(|label| LiveCardOption {
            label: label.into(),
            value: label.into(),
        })
        .collect()
}

fn confirm_live_card(tts_reply: &str) -> LiveCard {
    LiveCard {
        kind: LiveCardKind::Confirm,
        prompt: tts_reply.into(),
        options: vec![
            LiveCardOption {
                label: "Xác nhận".into(),
                value: "confirm".into(),
            },
            LiveCardOption {
                label: "Hủy".into(),
                value: "cancel".into(),
            },
        ],
        auto_dismiss: true,
        tts_reply: tts_reply.into(),
    }
}

fn summarize_item_names(detections: &[ObservedDetection]) -> String {
    let names: Vec<&str> = detections
        .iter()
        .filter_map(|d| d.name.as_deref().map(str::trim).filter(|s| !s.is_empty()))
        .collect();
    match names.len() {
        0 => String::new(),
        1..=3 => names.join(", "),
        n => format!("{}, và {} món khác", names[..3].join(", "), n - 3),
    }
}

fn build_observe_live_card(
    detections: &[ObservedDetection],
    expected_count: Option<usize>,
    selected: Option<&[ObservedDetection]>,
) -> LiveCard {
    if expected_count.is_some() {
        let chosen = selected.unwrap_or(&[]);
        let names = summarize_item_names(chosen);
        let tts_reply = if chosen.is_empty() {
            "Chưa có sản phẩm nào phù hợp để chọn.".into()
        } else if names.is_empty() {
            format!("Đã chọn {} món có độ tin cậy cao nhất.", chosen.len())
        } else {
            format!("Mình chọn {} món: {names}.", chosen.len())
        };
        let prompt = if chosen.is_empty() {
            "Chưa có sản phẩm nào được chọn".into()
        } else {
            format!("Đã chọn top {} món", chosen.len())
        };
        return LiveCard {
            kind: LiveCardKind::DetectedList,
            prompt,
            options: vec![
                LiveCardOption {
                    label: "Xác nhận".into(),
                    value: "confirm".into(),
                },
                LiveCardOption {
                    label: "Chọn lại".into(),
                    value: "recount".into(),
                },
            ],
            auto_dismiss: true,
            tts_reply,
        };
    }

    let needs_count = detections.is_empty()
        || detections.len() > 1
        || detections.iter().any(|d| d.match_class != "matched");
    if needs_count {
        let names = summarize_item_names(detections);
        let tts_reply = if detections.is_empty() {
            "Mình chưa nhận ra món nào. Trên quầy có mấy món vậy?".into()
        } else if names.is_empty() {
            format!(
                "Mình thấy {} món nhưng chưa rõ tên. Trên quầy có mấy món vậy?",
                detections.len()
            )
        } else {
            format!("Mình thấy {names}. Có tổng cộng mấy món vậy?")
        };
        let prompt = if detections.is_empty() {
            "Chưa nhận ra món nào. Có mấy món?".into()
        } else {
            "Trên quầy có mấy sản phẩm?".into()
        };
        return LiveCard {
            kind: LiveCardKind::AskCount,
            prompt,
            options: count_quick_options(),
            auto_dismiss: true,
            tts_reply,
        };
    }

    let item = &detections[0];
    let tts_reply = match (item.name.as_deref(), item.price) {
        (Some(name), Some(price)) => {
            let amount = vnd(price);
            let amount = amount.trim_end_matches(" ₫");
            format!("Mình thấy 1 {name}, giá {amount} đồng.")
        }
        (Some(name), None) => format!("Mình thấy 1 {name}."),
        _ => "Mình thấy 1 sản phẩm.".into(),
    };
    LiveCard {
        kind: LiveCardKind::DetectedList,
        prompt: item
            .name
            .clone()
            .unwrap_or_else(|| "Đã nhận diện 1 sản phẩm".into()),
        options: count_quick_options(),
        auto_dismiss: true,
        tts_reply,
    }
}

fn build_observe_output(
    scan_id: Uuid,
    detections: Vec<ObservedDetection>,
    expected_count: Option<usize>,
) -> ToolOutput {
    let (ranked, _) = rank_top_n_detections(&detections, detections.len());
    let (ranked, truncated) = truncate(ranked);
    let selection = expected_count.map(|count| rank_top_n_detections(&ranked, count));
    let live_card = build_observe_live_card(
        &ranked,
        expected_count,
        selection.as_ref().map(|(sel, _)| sel.as_slice()),
    );
    let summary_vi = match (&selection, expected_count) {
        (Some((selected, _)), Some(expected)) => format!(
            "Lượt quét: chọn top {}/{} phát hiện (yêu cầu {expected})",
            selected.len(),
            ranked.len()
        ),
        _ => format!("Lượt quét có {} phát hiện", ranked.len()),
    };
    let mut data = json!({
        "scan_id": scan_id,
        "detection_count": ranked.len(),
        "detections": ranked,
        "live_card": live_card,
        "tts_reply": live_card.tts_reply,
    });
    if let (Some((selected, excluded)), Some(expected)) = (selection, expected_count) {
        data["expected_count"] = json!(expected);
        data["selected_count"] = json!(selected.len());
        data["selected_detections"] = json!(selected);
        data["excluded_detections"] = json!(excluded);
    }
    let mut output = ToolOutput::new(data, summary_vi);
    output.rows = ranked.len();
    output.truncated = truncated;
    output
}

fn clarification<T: Serialize>(candidates: Vec<T>, tts: &str) -> ToolOutput {
    let (candidates, truncated) = truncate(candidates);
    let live_card = LiveCard {
        kind: LiveCardKind::AskCount,
        prompt: tts.into(),
        options: count_quick_options(),
        auto_dismiss: true,
        tts_reply: tts.into(),
    };
    let mut output = ToolOutput::new(
        json!({
            "status":"needs_clarification",
            "candidates":candidates,
            "tts_reply":tts,
            "live_card":live_card,
        }),
        tts,
    );
    output.rows = candidates.len();
    output.truncated = truncated;
    output
}

#[async_trait]
impl Tool for ObserveScan {
    fn name(&self) -> &'static str {
        "observe_scan"
    }
    fn kind(&self) -> ToolKind {
        ToolKind::Read
    }
    fn requires(&self) -> Option<Action> {
        Some(Action::Sell)
    }
    fn description_vi(&self) -> &'static str {
        "Quan sát các sản phẩm được nhận diện trong lượt quét camera hiện tại, sắp xếp theo độ tin cậy giảm dần; có thể lọc top-N món khi biết số lượng thực tế."
    }
    fn label_vi(&self) -> &'static str {
        "Đang xem kết quả quét camera…"
    }
    fn parameters(&self) -> Value {
        schema(
            json!({
                "scan_id": {"type":"string","format":"uuid","description":"Mã lượt quét camera hiện tại."},
                "expected_count": {"type":"integer","minimum":1,"maximum":MAX_ROWS,"description":"Số lượng sản phẩm thực tế người dùng báo để lọc top-N độ tin cậy cao nhất."}
            }),
            &["scan_id"],
        )
    }
    async fn run(&self, ctx: &ToolContext, args: Value) -> Result<ToolOutput, ToolError> {
        if !auth::can(&ctx.actor, Action::Sell) {
            return Err(ToolError::Denied);
        }
        let args: ObserveScanArgs = serde_json::from_value(args).map_err(|error| {
            invalid(format!("Tham số quan sát lượt quét không hợp lệ: {error}"))
        })?;
        if args
            .expected_count
            .is_some_and(|count| count == 0 || count > MAX_ROWS)
        {
            return Err(invalid("Số lượng sản phẩm kỳ vọng phải từ 1 đến 50"));
        }
        let db = pool(&ctx.state)?;
        let store = ctx.actor.store_id;
        if !scan_exists(db, store, args.scan_id).await? {
            return Err(ToolError::NotFound("Không tìm thấy lượt quét".into()));
        }
        let detections = load_scan_detections(db, store, args.scan_id).await?;
        Ok(build_observe_output(
            args.scan_id,
            detections,
            args.expected_count,
        ))
    }
}

async fn detections(
    db: &PgPool,
    store: Uuid,
    args: &CartArgs,
) -> Result<Vec<DetectionMatch>, ToolError> {
    let query = if args.proposal_id.is_none() && args.detection_id.is_none() {
        args.target_query
            .as_deref()
            .map(str::trim)
            .filter(|q| !q.is_empty())
    } else {
        None
    };
    if args.proposal_id.is_none() && args.detection_id.is_none() && query.is_none() {
        return Err(invalid("Cần chọn sản phẩm đã nhận diện để sửa"));
    }
    Ok(sqlx::query_as(
        "SELECT o.proposal_id, o.detection_id, p.id AS product_id, p.name
         FROM recognition_observations o
         LEFT JOIN detections d ON d.store_id=o.store_id AND d.scan_id=o.scan_id AND d.id=o.detection_id
         LEFT JOIN products p ON p.store_id=o.store_id AND p.id::text=CASE
             WHEN d.match='matched' THEN d.candidates->0->>'product_id'
             WHEN d.id IS NULL AND o.presentation='accept' THEN o.candidate_features->0->>'product_id'
         END
         WHERE o.store_id=$1 AND o.scan_id=$2
           AND ($3::uuid IS NULL OR o.proposal_id=$3)
           AND ($4::uuid IS NULL OR o.detection_id=$4)
           AND ($5::text IS NULL OR strpos(immutable_unaccent(lower(p.name)),immutable_unaccent(lower($5)))>0)
         ORDER BY d.position, o.proposal_id LIMIT $6",
    )
    .bind(store).bind(args.scan_id).bind(args.proposal_id).bind(args.detection_id).bind(query)
    .bind((MAX_ROWS + 1) as i64).fetch_all(db).await?)
}

async fn products(
    db: &PgPool,
    store: Uuid,
    args: &CartArgs,
) -> Result<Vec<ProductMatch>, ToolError> {
    let query = args
        .product_query
        .as_deref()
        .map(str::trim)
        .filter(|q| !q.is_empty());
    if args.product_id.is_none() && query.is_none() {
        return Err(invalid("Cần tên hoặc mã sản phẩm trong danh mục"));
    }
    Ok(sqlx::query_as(
        "SELECT id AS product_id, name FROM products
         WHERE store_id=$1 AND NOT archived AND
             CASE WHEN $2::uuid IS NOT NULL THEN id=$2
                  ELSE strpos(immutable_unaccent(lower(name)),immutable_unaccent(lower($3)))>0 END
         ORDER BY name, id LIMIT $4",
    )
    .bind(store)
    .bind(args.product_id)
    .bind(query)
    .bind((MAX_ROWS + 1) as i64)
    .fetch_all(db)
    .await?)
}

#[async_trait]
impl Tool for ProposeCartEdit {
    fn name(&self) -> &'static str {
        "propose_cart_edit"
    }
    fn kind(&self) -> ToolKind {
        ToolKind::Propose
    }
    fn requires(&self) -> Option<Action> {
        Some(Action::Sell)
    }
    fn description_vi(&self) -> &'static str {
        "Đề xuất sửa giỏ theo lượt quét: đổi sản phẩm, sửa số lượng, xóa món nhận nhầm, thêm món bị sót hoặc giữ top-N món độ tin cậy cao nhất. Dùng mã lượt quét hiện tại và chờ cửa hàng xác nhận."
    }
    fn label_vi(&self) -> &'static str {
        "Đang soạn đề xuất sửa giỏ…"
    }
    fn parameters(&self) -> Value {
        let uuid = json!({"type":"string","format":"uuid"});
        let mut parameters = schema(
            json!({
                "scan_id":uuid,
                "operation":{"type":"string","enum":["swap_sku","change_qty","remove_fp","add_missed","select_top_n"]},
                "cart_id":uuid,
                "cart_revision":{"type":"integer","minimum":0,"maximum":i32::MAX,"default":0},
                "proposal_id":{"type":"string","format":"uuid","description":"Mã đề xuất nhận diện của món cần sửa."},
                "detection_id":{"type":"string","format":"uuid","description":"Mã phát hiện nếu chưa có mã đề xuất nhận diện."},
                "target_query":{"type":"string","minLength":1,"description":"Tên món đã nhận diện nếu chưa có mã đề xuất hay mã phát hiện."},
                "product_id":{"type":"string","format":"uuid","description":"Mã sản phẩm thay thế hoặc thêm vào."},
                "product_query":{"type":"string","minLength":1,"description":"Tên sản phẩm thay thế hoặc thêm vào nếu chưa biết mã."},
                "quantity":{"type":"integer","minimum":1,"maximum":i32::MAX,"description":"Bắt buộc khi sửa số lượng. Khi thêm món, mặc định là 1."},
                "expected_count":{"type":"integer","minimum":1,"maximum":MAX_ROWS,"description":"Bắt buộc khi operation là select_top_n: số món thực tế cần giữ theo độ tin cậy cao nhất."},
                "bbox":{"type":"array","minItems":4,"maxItems":4,"items":{"type":"number","minimum":0,"maximum":1},"description":"Vùng món bị sót [x, y, chiều rộng, chiều cao] theo tỷ lệ ảnh."},
                "reason":{"type":"string"}
            }),
            &["scan_id", "operation"],
        );
        parameters["allOf"] = json!([
            {"if": {"properties": {"operation": {"const": "change_qty"}}}, "then": {"required": ["quantity"]}},
            {"if": {"properties": {"operation": {"const": "select_top_n"}}}, "then": {"required": ["expected_count"]}}
        ]);
        parameters
    }
    async fn run(&self, ctx: &ToolContext, args: Value) -> Result<ToolOutput, ToolError> {
        if !auth::can(&ctx.actor, Action::Sell) {
            return Err(ToolError::Denied);
        }
        let args: CartArgs = serde_json::from_value(args)
            .map_err(|error| invalid(format!("Thông tin sửa giỏ không hợp lệ: {error}")))?;
        let quantity = match (args.operation, args.quantity) {
            (CartOperation::ChangeQty, None) => return Err(invalid("Cần số lượng mới")),
            (CartOperation::AddMissed, None) => Some(1),
            (_, quantity) => quantity,
        };
        if matches!(args.operation, CartOperation::SelectTopN)
            && !args
                .expected_count
                .is_some_and(|count| (1..=MAX_ROWS).contains(&count))
        {
            return Err(invalid(
                "Cần số lượng sản phẩm từ 1 đến 50 cho select_top_n",
            ));
        }
        if args.cart_revision < 0 || quantity.is_some_and(|q| q < 1) {
            return Err(invalid("Phiên bản giỏ hoặc số lượng không hợp lệ"));
        }
        if let Some([x, y, width, height]) = args.bbox
            && (!matches!(args.operation, CartOperation::AddMissed)
                || x < 0.0
                || y < 0.0
                || width <= 0.0
                || height <= 0.0
                || x + width > 1.0
                || y + height > 1.0)
        {
            return Err(invalid("Vùng ảnh của món bị sót không hợp lệ"));
        }
        let db = pool(&ctx.state)?;
        let store = ctx.actor.store_id;
        if !scan_exists(db, store, args.scan_id).await? {
            return Err(ToolError::NotFound("Không tìm thấy lượt quét".into()));
        }
        if matches!(args.operation, CartOperation::SelectTopN) {
            let expected = args.expected_count.expect("validated select_top_n");
            let all_detections = load_scan_detections(db, store, args.scan_id).await?;
            let (selected, excluded) = rank_top_n_detections(&all_detections, expected);
            if selected.is_empty() {
                return Err(ToolError::NotFound(
                    "Không tìm thấy sản phẩm đã nhận diện trong lượt quét".into(),
                ));
            }
            let names = summarize_item_names(&selected);
            let tts_reply = if names.is_empty() {
                format!("Giữ {} món có độ tin cậy cao nhất.", selected.len())
            } else {
                format!("Giữ {} món: {names}.", selected.len())
            };
            let live_card = confirm_live_card(&tts_reply);
            let edit = CartEdit {
                scan_id: args.scan_id,
                cart_id: args.cart_id,
                cart_revision: args.cart_revision,
                operation: args.operation,
                proposal_id: None,
                from_product_id: None,
                to_product_id: None,
                quantity: None,
                bbox: None,
                reason: args.reason,
                tts_reply,
                expected_count: Some(expected),
                selected_detections: Some(selected),
                excluded_detections: Some(excluded),
                live_card: Some(live_card),
            };
            return draft(ctx, "cart_edit", json!(edit), edit.tts_reply).await;
        }
        let adding = matches!(args.operation, CartOperation::AddMissed);
        let target = if !adding
            || args.proposal_id.is_some()
            || args.detection_id.is_some()
            || args.target_query.is_some()
        {
            let mut matches = detections(db, store, &args).await?;
            if matches.len() > 1 {
                return Ok(clarification(
                    matches,
                    "Bạn muốn sửa món nào trong lượt quét?",
                ));
            }
            Some(matches.pop().ok_or_else(|| {
                ToolError::NotFound("Không tìm thấy món cần sửa trong lượt quét".into())
            })?)
        } else {
            None
        };
        let (to_product_id, tts_reply) = match args.operation {
            CartOperation::SwapSku | CartOperation::AddMissed => {
                let mut matches = products(db, store, &args).await?;
                if matches.len() > 1 {
                    return Ok(clarification(
                        matches,
                        "Bạn muốn chọn sản phẩm nào trong danh mục?",
                    ));
                }
                let product = matches.pop().ok_or_else(|| {
                    ToolError::NotFound("Không tìm thấy sản phẩm trong danh mục".into())
                })?;
                let name = product
                    .name
                    .as_deref()
                    .filter(|s| !s.trim().is_empty())
                    .unwrap_or("sản phẩm đã chọn");
                let tts = if !adding {
                    format!("Đổi thành {name}.")
                } else if let Some(count) = quantity.filter(|q| *q > 1) {
                    format!("Thêm {count} {name} vào giỏ.")
                } else {
                    format!("Thêm {name} vào giỏ.")
                };
                (Some(product.product_id), tts)
            }
            CartOperation::ChangeQty => (
                None,
                format!(
                    "Đổi số lượng thành {}.",
                    quantity.expect("validated change_qty")
                ),
            ),
            CartOperation::RemoveFp => (None, "Xóa sản phẩm nhận nhầm.".into()),
            CartOperation::SelectTopN => unreachable!("handled above"),
        };
        let live_card = confirm_live_card(&tts_reply);
        let edit = CartEdit {
            scan_id: args.scan_id,
            cart_id: args.cart_id,
            cart_revision: args.cart_revision,
            operation: args.operation,
            proposal_id: target.as_ref().map(|t| t.proposal_id),
            from_product_id: target.filter(|_| !adding).and_then(|t| t.product_id),
            to_product_id,
            quantity,
            bbox: args.bbox,
            reason: args.reason,
            tts_reply,
            expected_count: None,
            selected_detections: None,
            excluded_detections: None,
            live_card: Some(live_card),
        };
        draft(ctx, "cart_edit", json!(edit), edit.tts_reply).await
    }
}

#[async_trait]
impl Tool for EnrollFromVoice {
    fn name(&self) -> &'static str {
        "enroll_from_voice_instruction"
    }
    fn kind(&self) -> ToolKind {
        ToolKind::Propose
    }
    fn requires(&self) -> Option<Action> {
        Some(Action::EnrollProduct)
    }
    fn description_vi(&self) -> &'static str {
        "Soạn đề xuất thêm sản phẩm từ lời nói. Lấy tên, giá bán bằng đồng, đơn vị và mã vạch nếu có. Dùng mã nhập video nếu đã có. Hỏi lại khi thiếu tên hoặc giá."
    }
    fn label_vi(&self) -> &'static str {
        "Đang soạn đề xuất thêm sản phẩm…"
    }
    fn parameters(&self) -> Value {
        schema(
            json!({
                "name":{"type":"string","minLength":1,"maxLength":NAME_MAX},
                "price":{"type":"integer","minimum":1,"description":"Giá bán bằng đồng."},
                "unit":{"type":"string","minLength":1,"maxLength":UNIT_MAX,"default":"cái"},
                "barcode":{"type":"string","maxLength":BARCODE_MAX},
                "recognition_import_id":{"type":"string","format":"uuid"}
            }),
            &["name", "price"],
        )
    }
    async fn run(&self, ctx: &ToolContext, args: Value) -> Result<ToolOutput, ToolError> {
        if !auth::can(&ctx.actor, Action::EnrollProduct) {
            return Err(ToolError::Denied);
        }
        let args: EnrollArgs = serde_json::from_value(args)
            .map_err(|error| invalid(format!("Thông tin sản phẩm không hợp lệ: {error}")))?;
        let name = args.name.trim();
        let unit = args.unit.trim();
        let barcode = args
            .barcode
            .as_deref()
            .map(str::trim)
            .filter(|s| !s.is_empty());
        if name.is_empty()
            || name.chars().count() > NAME_MAX
            || args.price <= 0
            || unit.is_empty()
            || unit.chars().count() > UNIT_MAX
            || barcode.is_some_and(|s| s.chars().count() > BARCODE_MAX)
        {
            return Err(invalid(
                "Tên, giá, đơn vị hoặc mã vạch sản phẩm không hợp lệ",
            ));
        }
        let db = pool(&ctx.state)?;
        let store = ctx.actor.store_id;
        if let Some(import) = args.recognition_import_id
            && !import_exists(db, store, import).await?
        {
            return Err(ToolError::NotFound(
                "Không tìm thấy video nhập sản phẩm".into(),
            ));
        }
        let duplicate: Option<ProductMatch> = sqlx::query_as(
            "SELECT id AS product_id, name FROM products
             WHERE store_id=$1 AND NOT archived
               AND similarity(immutable_unaccent(lower(name)),immutable_unaccent(lower($2)))>=0.85
             ORDER BY similarity(immutable_unaccent(lower(name)),immutable_unaccent(lower($2))) DESC, id
             LIMIT 1",
        )
        .bind(store).bind(name).fetch_optional(db).await?;
        let price = vnd(args.price);
        let amount = price.trim_end_matches(" ₫");
        let mut tts = format!("Thêm sản phẩm {name}, giá {amount} đồng mỗi {unit}.");
        if let Some(existing_name) = duplicate.as_ref().and_then(|p| p.name.as_deref()) {
            tts.push_str(&format!(" Danh mục đã có {existing_name}."));
        }
        draft(
            ctx,
            "voice_enroll",
            json!({
                "name":name, "price":args.price, "unit":unit, "barcode":barcode,
                "recognition_import_id":args.recognition_import_id, "tts_reply":tts,
                "possible_duplicate":duplicate,
            }),
            tts,
        )
        .await
    }
}

#[cfg(test)]
mod tests {
    use super::*;
    use crate::{
        AppState,
        assistant::{Language, tools::Registry},
        auth::{Actor, Role},
    };
    use chrono::NaiveDate;

    fn actor(role: Role, can_enroll: bool) -> Actor {
        Actor {
            member_id: Uuid::new_v4(),
            store_id: Uuid::new_v4(),
            clerk_user_id: "user_test".into(),
            clerk_session_id: "sess_test".into(),
            role,
            can_enroll,
        }
    }

    fn context(actor: Actor) -> ToolContext {
        ToolContext {
            state: AppState::default(),
            actor,
            today: NaiveDate::from_ymd_opt(2026, 12, 4).unwrap(),
            language: Language::Vi,
            thread_id: Uuid::new_v4(),
            message_id: Uuid::new_v4(),
            trace_id: None,
        }
    }

    fn det(
        detection_id: Uuid,
        proposal_id: Option<Uuid>,
        product_id: Option<Uuid>,
        name: Option<&str>,
        confidence: f64,
        match_class: &str,
        position: i16,
    ) -> ObservedDetection {
        ObservedDetection {
            detection_id,
            proposal_id,
            product_id,
            name: name.map(str::to_owned),
            price: product_id.map(|_| 10_000),
            confidence,
            match_class: match_class.into(),
            bbox: vec![0.1, 0.2, 0.3, 0.4],
            alternatives: Vec::new(),
            position,
        }
    }

    #[test]
    fn observe_scan_schema_and_metadata_match_contract() {
        let tool = ObserveScan;
        assert_eq!(tool.name(), "observe_scan");
        assert_eq!(tool.kind(), ToolKind::Read);
        assert_eq!(tool.requires(), Some(Action::Sell));
        let schema = tool.parameters();
        assert_eq!(schema["type"], "object");
        assert_eq!(schema["additionalProperties"], false);
        assert_eq!(schema["required"], json!(["scan_id"]));
        assert_eq!(schema["properties"]["scan_id"]["format"], "uuid");
        assert_eq!(schema["properties"]["expected_count"]["type"], "integer");
        assert_eq!(schema["properties"]["expected_count"]["minimum"], 1);
        assert_eq!(schema["properties"]["expected_count"]["maximum"], MAX_ROWS);
    }

    #[test]
    fn propose_cart_edit_schema_includes_select_top_n_and_expected_count() {
        let tool = ProposeCartEdit;
        assert_eq!(tool.kind(), ToolKind::Propose);
        assert_eq!(tool.requires(), Some(Action::Sell));
        let schema = tool.parameters();
        let ops = schema["properties"]["operation"]["enum"]
            .as_array()
            .unwrap();
        assert!(ops.contains(&json!("select_top_n")));
        assert_eq!(schema["properties"]["expected_count"]["minimum"], 1);
        assert_eq!(schema["properties"]["expected_count"]["maximum"], MAX_ROWS);
        let rules = schema["allOf"].as_array().unwrap();
        assert!(rules.iter().any(|rule| {
            rule["if"]["properties"]["operation"]["const"] == "select_top_n"
                && rule["then"]["required"] == json!(["expected_count"])
        }));
    }

    #[test]
    fn rank_top_n_detections_orders_by_confidence_and_handles_bounds() {
        let p1 = Uuid::from_u128(1);
        let p2 = Uuid::from_u128(2);
        let p3 = Uuid::from_u128(3);
        let d_low = det(
            Uuid::from_u128(10),
            None,
            Some(p1),
            Some("A"),
            0.55,
            "matched",
            0,
        );
        let d_high = det(
            Uuid::from_u128(11),
            None,
            Some(p2),
            Some("B"),
            0.94,
            "matched",
            1,
        );
        let d_mid = det(
            Uuid::from_u128(12),
            None,
            Some(p3),
            Some("C"),
            0.78,
            "ambiguous",
            2,
        );
        let d_nan = det(
            Uuid::from_u128(13),
            None,
            None,
            None,
            f64::NAN,
            "unknown",
            3,
        );

        let input = vec![d_low.clone(), d_high.clone(), d_mid.clone(), d_nan.clone()];

        let (selected, excluded) = rank_top_n_detections(&input, 2);
        assert_eq!(selected.len(), 2);
        assert_eq!(excluded.len(), 2);
        assert_eq!(selected[0].detection_id, d_high.detection_id);
        assert_eq!(selected[1].detection_id, d_mid.detection_id);
        assert_eq!(excluded[0].detection_id, d_low.detection_id);
        assert_eq!(excluded[1].detection_id, d_nan.detection_id);
        assert_eq!(excluded[1].confidence, 0.0);

        let (zero_sel, zero_exc) = rank_top_n_detections(&input, 0);
        assert!(zero_sel.is_empty());
        assert_eq!(zero_exc.len(), 4);

        let (over_sel, over_exc) = rank_top_n_detections(&input, 10);
        assert_eq!(over_sel.len(), 4);
        assert!(over_exc.is_empty());

        let (empty_sel, empty_exc) = rank_top_n_detections(&[], 3);
        assert!(empty_sel.is_empty());
        assert!(empty_exc.is_empty());
    }

    #[test]
    fn rank_top_n_detections_tie_breaking_is_deterministic() {
        let p1 = Uuid::from_u128(101);
        let p2 = Uuid::from_u128(102);
        let d_ambig_first = det(
            Uuid::from_u128(1),
            Some(Uuid::from_u128(10)),
            Some(p1),
            Some("Ambig"),
            0.85,
            "ambiguous",
            0,
        );
        let d_matched_later_pos = det(
            Uuid::from_u128(3),
            Some(Uuid::from_u128(12)),
            Some(p2),
            Some("Matched pos 2"),
            0.85,
            "matched",
            2,
        );
        let d_matched_earlier_pos = det(
            Uuid::from_u128(2),
            Some(Uuid::from_u128(11)),
            Some(p1),
            Some("Matched pos 1"),
            0.85,
            "matched",
            1,
        );
        let d_matched_same_pos_higher_id = det(
            Uuid::from_u128(9),
            Some(Uuid::from_u128(13)),
            Some(p2),
            Some("Matched pos 1 id 9"),
            0.85,
            "matched",
            1,
        );

        let (selected, excluded) = rank_top_n_detections(
            &[
                d_ambig_first.clone(),
                d_matched_later_pos.clone(),
                d_matched_same_pos_higher_id.clone(),
                d_matched_earlier_pos.clone(),
            ],
            2,
        );
        assert_eq!(selected[0].detection_id, d_matched_earlier_pos.detection_id);
        assert_eq!(
            selected[1].detection_id,
            d_matched_same_pos_higher_id.detection_id
        );
        assert_eq!(excluded[0].detection_id, d_matched_later_pos.detection_id);
        assert_eq!(excluded[1].detection_id, d_ambig_first.detection_id);
    }

    #[test]
    fn map_observed_rows_and_build_observe_output_populate_fields_and_live_card() {
        let scan_id = Uuid::new_v4();
        let prod_a = Uuid::from_u128(201);
        let prod_b = Uuid::from_u128(202);
        let prod_alt = Uuid::from_u128(203);
        let catalog = HashMap::from([
            (prod_a, (Some("Coca-Cola 330ml".into()), 10_000)),
            (prod_b, (Some("Mì Hảo Hảo".into()), 5_000)),
            (prod_alt, (Some("Pepsi 330ml".into()), 10_000)),
        ]);

        let rows = vec![
            ObservedDetectionRow {
                detection_id: Uuid::from_u128(301),
                proposal_id: Some(Uuid::from_u128(401)),
                position: 0,
                bbox: vec![0.1, 0.1, 0.2, 0.3],
                score: 0.91,
                match_class: "ambiguous".into(),
                candidates: json!([
                    {"product_id": prod_b, "similarity": 0.72},
                    {"product_id": prod_alt, "similarity": 0.68}
                ]),
                candidate_features: None,
                product_id: Some(prod_b),
                product_name: Some("Mì Hảo Hảo".into()),
                product_price: Some(5_000),
            },
            ObservedDetectionRow {
                detection_id: Uuid::from_u128(302),
                proposal_id: Some(Uuid::from_u128(402)),
                position: 1,
                bbox: vec![0.4, 0.2, 0.2, 0.3],
                score: 0.88,
                match_class: "matched".into(),
                candidates: json!([]),
                candidate_features: Some(json!([
                    {"product_id": prod_a, "visual_similarity": 0.96}
                ])),
                product_id: None,
                product_name: None,
                product_price: None,
            },
            ObservedDetectionRow {
                detection_id: Uuid::from_u128(303),
                proposal_id: None,
                position: 2,
                bbox: vec![0.7, 0.2, 0.2, 0.2],
                score: 0.40,
                match_class: "unknown".into(),
                candidates: json!([{"product_id": prod_alt, "similarity": 0.31}]),
                candidate_features: None,
                product_id: None,
                product_name: None,
                product_price: None,
            },
        ];

        let detections = map_observed_rows(rows, &catalog);
        let ask_out = build_observe_output(scan_id, detections.clone(), None);
        assert_eq!(ask_out.rows, 3);
        assert_eq!(ask_out.data["detection_count"], 3);
        let returned = ask_out.data["detections"].as_array().unwrap();
        // Ordered descending by confidence: 0.96 > 0.72 > 0.31
        assert_eq!(returned[0]["product_id"], json!(prod_a));
        assert_eq!(returned[0]["name"], "Coca-Cola 330ml");
        assert_eq!(returned[0]["price"], 10_000);
        assert_eq!(returned[0]["confidence"], 0.96);
        assert_eq!(returned[1]["product_id"], json!(prod_b));
        assert_eq!(
            returned[1]["alternatives"][0]["product_id"],
            json!(prod_alt)
        );
        assert_eq!(returned[1]["alternatives"][0]["name"], "Pepsi 330ml");
        assert!(returned[2]["product_id"].is_null());
        assert_eq!(returned[2]["match_class"], "unknown");
        assert_eq!(returned[2]["alternatives"].as_array().unwrap().len(), 1);

        let ask_card = &ask_out.data["live_card"];
        assert_eq!(ask_card["kind"], "ask_count");
        assert_eq!(ask_card["auto_dismiss"], true);
        assert!(!ask_card["prompt"].as_str().unwrap().is_empty());
        assert!(!ask_card["tts_reply"].as_str().unwrap().is_empty());
        let opts = ask_card["options"].as_array().unwrap();
        let values: Vec<&str> = opts.iter().map(|o| o["value"].as_str().unwrap()).collect();
        assert_eq!(values, ["1", "2", "3", "4", "5+"]);

        let top_out = build_observe_output(scan_id, detections, Some(2));
        assert_eq!(top_out.data["expected_count"], 2);
        assert_eq!(top_out.data["selected_count"], 2);
        assert_eq!(
            top_out.data["selected_detections"]
                .as_array()
                .unwrap()
                .len(),
            2
        );
        assert_eq!(
            top_out.data["excluded_detections"]
                .as_array()
                .unwrap()
                .len(),
            1
        );
        assert_eq!(top_out.data["live_card"]["kind"], "detected_list");
        assert_eq!(top_out.data["live_card"]["auto_dismiss"], true);
        let confirm_card = confirm_live_card("Giữ 2 món.");
        assert_eq!(confirm_card.kind, LiveCardKind::Confirm);
        assert!(confirm_card.auto_dismiss);
        assert_eq!(confirm_card.options[0].value, "confirm");
        assert_eq!(confirm_card.options[1].value, "cancel");
    }

    #[tokio::test]
    async fn observe_scan_and_select_top_n_enforce_rbac_validation_and_store_scope() {
        assert!(OBSERVE_SCAN_SQL.contains("s.store_id = $1"));
        assert!(OBSERVE_SCAN_SQL.contains("d.store_id = s.store_id"));
        assert!(OBSERVE_SCAN_SQL.contains("o.store_id = s.store_id"));
        assert!(OBSERVE_SCAN_SQL.contains("p.store_id = s.store_id"));

        let registry = Registry::standard();
        for role in [Role::Seller, Role::Lead] {
            let specs = registry.specs_for(&actor(role, false));
            assert!(specs.iter().any(|s| s.name == "observe_scan"));
            assert!(specs.iter().any(|s| s.name == "propose_cart_edit"));
        }

        // Seller without can_enroll is denied enrollment, while observe_scan is allowed to proceed
        // past RBAC to argument validation.
        let seller_ctx = context(actor(Role::Seller, false));
        assert_eq!(
            registry
                .run(
                    &seller_ctx,
                    "enroll_from_voice_instruction",
                    json!({"name": "Nước", "price": 5000})
                )
                .await
                .unwrap_err(),
            ToolError::Denied
        );
        for bad in [
            json!({}),
            json!({"scan_id": Uuid::new_v4(), "expected_count": 0}),
            json!({"scan_id": Uuid::new_v4(), "expected_count": MAX_ROWS + 1}),
            json!({"scan_id": Uuid::new_v4(), "extra": true}),
        ] {
            assert!(
                matches!(
                    registry.run(&seller_ctx, "observe_scan", bad.clone()).await,
                    Err(ToolError::InvalidArguments(_))
                ),
                "expected invalid arguments for {bad}"
            );
        }
        for bad_edit in [
            json!({"scan_id": Uuid::new_v4(), "operation": "select_top_n"}),
            json!({"scan_id": Uuid::new_v4(), "operation": "select_top_n", "expected_count": 0}),
            json!({"scan_id": Uuid::new_v4(), "operation": "select_top_n", "expected_count": MAX_ROWS + 1}),
        ] {
            assert!(
                matches!(
                    registry
                        .run(&seller_ctx, "propose_cart_edit", bad_edit.clone())
                        .await,
                    Err(ToolError::InvalidArguments(_))
                ),
                "expected invalid arguments for {bad_edit}"
            );
        }

        // Valid arguments reach DB pool (no pool in unit test AppState -> Failed, not Denied/InvalidArguments).
        assert!(matches!(
            registry
                .run(
                    &seller_ctx,
                    "observe_scan",
                    json!({"scan_id": Uuid::new_v4(), "expected_count": 2})
                )
                .await,
            Err(ToolError::Failed(_))
        ));
    }
}
