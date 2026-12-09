use super::super::Language;
use super::super::grounding;
use super::super::model::{ChatMessage, ChatRole, ToolCall};
use super::super::tools::ToolKind;
use super::TurnRecord;
use serde_json::Value;

const TOOL_CHARS: usize = 24_000;

/// Only current-turn tool results and user figures back a reply; model-generated read
/// arguments are requests, not evidence.
pub(super) fn unmatched_numbers(record: &TurnRecord, answer: &str) -> Vec<f64> {
    grounding::unmatched_numbers(
        &record.input,
        record
            .transcript
            .iter()
            .filter(|m| m.role == ChatRole::Tool)
            .filter_map(|m| m.content.as_deref()),
        answer,
    )
}
pub(super) fn has_ungrounded_number(record: &TurnRecord, answer: &str) -> bool {
    !unmatched_numbers(record, answer).is_empty()
}
pub(super) fn ungrounded_text(language: Language) -> &'static str {
    if language == Language::Vi {
        "Mình chưa lấy được số liệu để trả lời chính xác. Bạn thử hỏi lại nhé."
    } else {
        "I could not fetch the figures to answer accurately. Please ask again."
    }
}
/// True when a tool result holds nothing to report: no non-zero number and no non-empty text
/// below the top level (dates and echoed arguments are text, so strings do not count).
pub(super) fn data_is_empty(value: &Value) -> bool {
    match value {
        Value::Number(n) => n.as_f64().is_none_or(|v| v == 0.0),
        Value::Array(items) => items.iter().all(data_is_empty),
        Value::Object(map) => map.values().all(data_is_empty),
        _ => true,
    }
}
/// Every read tool of the turn ran fine and found nothing (a missing product, a period without
/// sales): the answer is "no data", not a failure the seller should retry.
pub(super) fn found_nothing(record: &TurnRecord) -> bool {
    let mut reads = record
        .tools
        .iter()
        .filter(|t| t.ok && t.kind == Some(ToolKind::Read))
        .peekable();
    reads.peek().is_some() && reads.all(|t| t.empty)
}
pub(super) fn no_data_text(language: Language) -> &'static str {
    if language == Language::Vi {
        "Cửa hàng của bạn chưa có số liệu cho yêu cầu này. Mình chỉ xem được dữ liệu của cửa hàng này. Bạn thử kỳ khác hoặc tên khác nhé."
    } else {
        "Your store has no data for this request. I can only see this store's data. Try another period or name."
    }
}
/// The closing text when the grounding guard drops the model's answer.
pub(super) fn guard_text(record: &TurnRecord, language: Language) -> &'static str {
    if found_nothing(record) {
        no_data_text(language)
    } else {
        ungrounded_text(language)
    }
}
/// A successful propose call ends the guard: the turn is about that action, not store figures.
pub(super) fn has_proposal(record: &TurnRecord) -> bool {
    record
        .tools
        .iter()
        .any(|t| t.ok && t.kind == Some(ToolKind::Propose))
}
fn collect_text_calls(
    value: &Value,
    out: &mut Vec<(String, Value)>,
    known: &dyn Fn(&str) -> bool,
) -> bool {
    match value {
        Value::Array(items) => items.iter().all(|v| collect_text_calls(v, out, known)),
        Value::Object(map) => {
            let Some(name) = map.get("name").and_then(Value::as_str).filter(|n| known(n)) else {
                return false;
            };
            let Some(args) = map.get("parameters").or_else(|| map.get("arguments")) else {
                return false;
            };
            out.push((name.to_owned(), args.clone()));
            true
        }
        _ => false,
    }
}
/// Some free models emit a tool call as plain text (`[[{"name":..,"parameters":{..}}]]`) instead of
/// `tool_calls`. Content that is entirely such calls to known tools becomes those calls.
pub(super) fn parse_text_tool_calls(
    content: &str,
    known: &dyn Fn(&str) -> bool,
    already: usize,
) -> Option<Vec<ToolCall>> {
    let trimmed = content.trim();
    if !(trimmed.starts_with('[') || trimmed.starts_with('{')) {
        return None;
    }
    let value: Value = serde_json::from_str(trimmed).ok()?;
    let mut found = vec![];
    if !collect_text_calls(&value, &mut found, known) || found.is_empty() {
        return None;
    }
    Some(
        found
            .into_iter()
            .enumerate()
            .map(|(i, (name, args))| ToolCall {
                id: format!("text_call_{}", already + i + 1),
                name,
                arguments: match args {
                    Value::String(raw) => raw,
                    other => other.to_string(),
                },
            })
            .collect(),
    )
}
pub(super) fn trim_tool_results(messages: &mut [ChatMessage], long: bool) {
    let mut chars: usize = messages
        .iter()
        .filter(|m| m.role == ChatRole::Tool)
        .map(|m| m.content.as_deref().unwrap_or_default().chars().count())
        .sum();
    for message in messages.iter_mut().filter(|m| m.role == ChatRole::Tool) {
        if chars <= TOOL_CHARS && !long {
            break;
        }
        if message.content.as_deref() == Some(r#"{"omitted":true}"#) {
            continue;
        }
        chars = chars.saturating_sub(
            message
                .content
                .as_deref()
                .unwrap_or_default()
                .chars()
                .count(),
        );
        message.content = Some(r#"{"omitted":true}"#.into());
        chars += r#"{"omitted":true}"#.len();
        // A long history discards its oldest tool result even when below the character cap.
        if chars <= TOOL_CHARS {
            break;
        }
    }
}
pub(super) fn error_text(code: &str, language: Language) -> &'static str {
    match (code, language) {
        ("quota", Language::Vi) => "Cửa hàng đã hết lượt trợ lý hôm nay. Bạn thử lại ngày mai nhé.",
        ("quota", Language::En) => {
            "The assistant's daily quota is used up. Please try again tomorrow."
        }
        ("timeout", Language::Vi) => "Trợ lý phản hồi quá lâu. Bạn thử lại sau nhé.",
        ("timeout", Language::En) => "The assistant timed out. Please try again later.",
        ("internal", Language::Vi) => "Không thể lưu câu trả lời. Bạn thử lại sau nhé.",
        ("internal", Language::En) => "The reply could not be saved. Please try again later.",
        (_, Language::Vi) => "Trợ lý đang không khả dụng. Bạn thử lại sau nhé.",
        (_, Language::En) => "The assistant is unavailable. Please try again later.",
    }
}
