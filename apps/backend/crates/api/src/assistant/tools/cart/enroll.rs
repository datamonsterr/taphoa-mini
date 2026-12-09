use super::super::Tool;
use super::super::ToolContext;
use super::super::ToolError;
use super::super::ToolKind;
use super::super::ToolOutput;
use super::super::propose::draft;
use super::super::queries::{invalid, schema};
use super::super::vnd;
use super::ProductMatch;
use super::import_exists;
use crate::auth;
use crate::auth::Action;
use crate::auth::data::pool;
use crate::catalog::model::{BARCODE_MAX, NAME_MAX, UNIT_MAX};
use async_trait::async_trait;
use serde::Deserialize;
use serde_json::{Value, json};
use uuid::Uuid;

pub(super) struct EnrollFromVoice;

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
