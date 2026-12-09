use super::super::Language;
use super::super::model::{ChatMessage, ChatRole};
use super::user_text;
use super::{Attachment, guard::trim_tool_results};
use crate::auth::{Actor, Role};
use chrono::{DateTime, Datelike};
use chrono::{NaiveDate, Utc, Weekday};
use serde_json::Value;

const VI: &str = include_str!("../prompts/system.vi.md");
const EN: &str = include_str!("../prompts/system.en.md");
const CONTEXT_MESSAGES: usize = 20;

#[derive(sqlx::FromRow)]
pub(super) struct HistoryMessage {
    pub(super) role: String,
    pub(super) content: String,
    pub(super) attachments: Value,
    pub(super) transcript: Value,
    pub(super) created_at: DateTime<Utc>,
}
pub(super) fn render_prompt(
    store: &str,
    role: Role,
    today: NaiveDate,
    language: Language,
    context: Option<&Value>,
) -> String {
    let weekday = match today.weekday() {
        Weekday::Mon => "Thứ Hai",
        Weekday::Tue => "Thứ Ba",
        Weekday::Wed => "Thứ Tư",
        Weekday::Thu => "Thứ Năm",
        Weekday::Fri => "Thứ Sáu",
        Weekday::Sat => "Thứ Bảy",
        Weekday::Sun => "Chủ nhật",
    };
    let date = format!(
        "{today} ({})",
        if language == Language::Vi {
            weekday.to_owned()
        } else {
            today.format("%A").to_string()
        }
    );
    let role = match (role, language) {
        (Role::Lead, Language::Vi) => "Chủ cửa hàng",
        (Role::Seller, Language::Vi) => "Người bán",
        (Role::Lead, Language::En) => "Store owner",
        (Role::Seller, Language::En) => "Seller",
    };
    let screen = context.and_then(|c| c["screen"].as_str()).unwrap_or("chat");
    // Substitute template segments once, so braces in store data are left alone.
    let template = if language == Language::Vi { VI } else { EN };
    let vars = [
        ("{store_name}", store),
        ("{role}", role),
        ("{today}", date.as_str()),
        ("{language}", language.as_str()),
        ("{screen}", screen),
    ];
    let mut out = String::new();
    let mut rest = template;
    while let Some((index, key, value)) = vars
        .iter()
        .filter_map(|(key, value)| rest.find(key).map(|i| (i, *key, *value)))
        .min_by_key(|(i, _, _)| *i)
    {
        out.push_str(&rest[..index]);
        out.push_str(value);
        rest = &rest[index + key.len()..];
    }
    out.push_str(rest);
    if let Some(yesterday) = today.pred_opt() {
        out.push_str(&format!("\nHôm qua (yesterday): {yesterday}."));
    }
    for days in [30, 60] {
        if let Some(from) = today.checked_sub_days(chrono::Days::new(days - 1)) {
            out.push_str(&format!(
                "\n{days} ngày gần nhất / last {days} days (inclusive): {from}..{today}."
            ));
        }
    }
    for key in ["receipt_id", "image_id"] {
        if let Some(id) = context.and_then(|c| c[key].as_str()) {
            let label = if key == "image_id" {
                "ảnh"
            } else {
                "hóa đơn"
            };
            out.push_str(&format!("\n[đính kèm {label} {id}] ({key})"));
        }
    }
    out
}
pub(super) fn build_context(
    store: &str,
    actor: &Actor,
    today: NaiveDate,
    language: Language,
    context: Option<&Value>,
    history: Vec<HistoryMessage>,
    notes: Vec<(String, String)>,
) -> Vec<ChatMessage> {
    let mut messages = vec![ChatMessage::system(render_prompt(
        store, actor.role, today, language, context,
    ))];
    let drop = history.len().saturating_sub(CONTEXT_MESSAGES);
    let long = drop > 0;
    for row in history.into_iter().skip(drop) {
        if row.role == "user" {
            let attachments =
                serde_json::from_value::<Vec<Attachment>>(row.attachments).unwrap_or_default();
            messages.push(ChatMessage::user(user_text(&row.content, &attachments)));
        } else {
            let transcript =
                serde_json::from_value::<Vec<ChatMessage>>(row.transcript).unwrap_or_default();
            // Final text is stored in content. Replay the tool exchange without duplicating it.
            messages.extend(
                transcript
                    .into_iter()
                    .filter(|m| {
                        m.role == ChatRole::Tool
                            || (m.role == ChatRole::Assistant && !m.tool_calls.is_empty())
                    })
                    .map(mark_previous_turn),
            );
            if !row.content.is_empty() {
                messages.push(ChatMessage::assistant(Some(row.content), vec![]));
            }
        }
    }
    trim_tool_results(&mut messages, long);
    if !notes.is_empty() {
        let note = notes
            .iter()
            .map(|(summary, status)| {
                format!(
                    "Ghi chú hệ thống: đề xuất {summary} {}.",
                    if status == "done" {
                        "đã được xác nhận"
                    } else {
                        "bị từ chối"
                    }
                )
            })
            .collect::<Vec<_>>()
            .join("\n");
        messages.push(ChatMessage::system(note));
    }
    messages
}
/// Tool results replayed from earlier turns are labelled old so the model fetches fresh numbers.
pub(super) fn mark_previous_turn(mut message: ChatMessage) -> ChatMessage {
    if message.role == ChatRole::Tool {
        let raw = message.content.take().unwrap_or_default();
        let data = if serde_json::from_str::<Value>(&raw).is_ok() {
            raw
        } else {
            Value::String(raw).to_string()
        };
        message.content = Some(format!(r#"{{"from_previous_turn":true,"data":{data}}}"#));
    }
    message
}
