use super::super::MAX_ROWS;
use super::super::Tool;
use super::super::ToolContext;
use super::super::ToolError;
use super::super::ToolKind;
use super::super::ToolOutput;
use super::super::queries::{invalid, schema};
use super::super::truncate;
use super::super::vnd;
use super::LiveCard;
use super::LiveCardKind;
use super::LiveCardOption;
use super::ObservedDetection;
use super::load_scan_detections;
use super::rank_top_n_detections;
use super::scan_exists;
use crate::auth;
use crate::auth::Action;
use crate::auth::data::pool;
use async_trait::async_trait;
use serde::{Deserialize, Serialize};
use serde_json::{Value, json};
use uuid::Uuid;

pub(super) struct ObserveScan;

#[derive(Deserialize)]
#[serde(deny_unknown_fields)]
struct ObserveScanArgs {
    scan_id: Uuid,
    expected_count: Option<usize>,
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

pub(super) fn confirm_live_card(tts_reply: &str) -> LiveCard {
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

pub(super) fn summarize_item_names(detections: &[ObservedDetection]) -> String {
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

pub(super) fn build_observe_output(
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

pub(super) fn clarification<T: Serialize>(candidates: Vec<T>, tts: &str) -> ToolOutput {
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
