//! Voice proposals for scan corrections and catalog enrollment.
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
use std::sync::Arc;
use uuid::Uuid;

struct ProposeCartEdit;
struct EnrollFromVoice;

pub(super) fn all() -> [Arc<dyn Tool>; 2] {
    [Arc::new(ProposeCartEdit), Arc::new(EnrollFromVoice)]
}

#[derive(Clone, Copy, Deserialize, Serialize)]
#[serde(rename_all = "snake_case")]
pub enum CartOperation {
    SwapSku,
    ChangeQty,
    RemoveFp,
    AddMissed,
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

fn clarification<T: Serialize>(candidates: Vec<T>, tts: &str) -> ToolOutput {
    let (candidates, truncated) = truncate(candidates);
    let mut output = ToolOutput::new(
        json!({"status":"needs_clarification","candidates":candidates,"tts_reply":tts}),
        tts,
    );
    output.rows = candidates.len();
    output.truncated = truncated;
    output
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
        "Đề xuất sửa giỏ theo lượt quét: đổi sản phẩm, sửa số lượng, xóa món nhận nhầm hoặc thêm món bị sót. Dùng mã lượt quét hiện tại và chờ cửa hàng xác nhận."
    }
    fn label_vi(&self) -> &'static str {
        "Đang soạn đề xuất sửa giỏ…"
    }
    fn parameters(&self) -> Value {
        let uuid = json!({"type":"string","format":"uuid"});
        let mut parameters = schema(
            json!({
                "scan_id":uuid,
                "operation":{"type":"string","enum":["swap_sku","change_qty","remove_fp","add_missed"]},
                "cart_id":uuid,
                "cart_revision":{"type":"integer","minimum":0,"maximum":i32::MAX,"default":0},
                "proposal_id":{"type":"string","format":"uuid","description":"Mã đề xuất nhận diện của món cần sửa."},
                "detection_id":{"type":"string","format":"uuid","description":"Mã phát hiện nếu chưa có mã đề xuất nhận diện."},
                "target_query":{"type":"string","minLength":1,"description":"Tên món đã nhận diện nếu chưa có mã đề xuất hay mã phát hiện."},
                "product_id":{"type":"string","format":"uuid","description":"Mã sản phẩm thay thế hoặc thêm vào."},
                "product_query":{"type":"string","minLength":1,"description":"Tên sản phẩm thay thế hoặc thêm vào nếu chưa biết mã."},
                "quantity":{"type":"integer","minimum":1,"maximum":i32::MAX,"description":"Bắt buộc khi sửa số lượng. Khi thêm món, mặc định là 1."},
                "bbox":{"type":"array","minItems":4,"maxItems":4,"items":{"type":"number","minimum":0,"maximum":1},"description":"Vùng món bị sót [x, y, chiều rộng, chiều cao] theo tỷ lệ ảnh."},
                "reason":{"type":"string"}
            }),
            &["scan_id", "operation"],
        );
        parameters["if"] = json!({"properties":{"operation":{"const":"change_qty"}}});
        parameters["then"] = json!({"required":["quantity"]});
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
        };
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
