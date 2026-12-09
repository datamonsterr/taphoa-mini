use super::super::model::{ChatMessage, ToolCall};
use super::super::stream::{self, Sender, StreamEvent};
use super::super::telemetry;
use super::super::tools::{ToolContext, ToolError};
use super::ToolSummary;
use super::{ToolRecord, guard::data_is_empty};
use serde_json::{Value, json};
use std::time::Instant;
use tracing::Instrument;
use uuid::Uuid;

pub(super) async fn run_tool(
    ctx: &ToolContext,
    call: &ToolCall,
    tx: &Sender,
    over_limit: bool,
) -> (ChatMessage, ToolRecord, ToolSummary, Option<Value>) {
    let kind = ctx
        .state
        .assistant
        .registry
        .get(&call.name)
        .map(|t| t.kind());
    let span = telemetry::tool_span(&call.name, &call.id, kind);
    run_tool_inner(ctx, call, tx, over_limit)
        .instrument(span)
        .await
}
async fn run_tool_inner(
    ctx: &ToolContext,
    call: &ToolCall,
    tx: &Sender,
    over_limit: bool,
) -> (ChatMessage, ToolRecord, ToolSummary, Option<Value>) {
    let registry = &ctx.state.assistant.registry;
    let tool = registry.get(&call.name);
    stream::send(
        tx,
        StreamEvent::ToolStarted {
            call_id: call.id.clone(),
            tool: call.name.clone(),
            label_vi: tool.as_ref().map_or("Đang xử lý…", |t| t.label_vi()).into(),
        },
    );
    let args: Value = serde_json::from_str(&call.arguments).unwrap_or(Value::Null);
    let started = Instant::now();
    // Calls past the cap are answered with an error so the transcript stays paired.
    let result = if over_limit {
        None
    } else {
        Some(
            tokio::time::timeout(
                ctx.state.assistant.config.tool_timeout,
                registry.run(ctx, &call.name, args.clone()),
            )
            .await,
        )
    };
    let mut denied = false;
    let (ok, data, summary_vi, rows, card) = match result {
        Some(Ok(Ok(output))) => {
            if let Some(action) = output.action {
                stream::send(tx, StreamEvent::Action(action));
            }
            if let Some(card) = &output.card {
                stream::send(tx, StreamEvent::Card(card.clone()));
            }
            (
                true,
                output.data,
                output.summary_vi,
                output.rows,
                output.card,
            )
        }
        error => {
            let (code, message) = match error {
                None => (
                    "too_many_tool_calls",
                    "Quá nhiều lệnh công cụ trong một lượt.",
                ),
                Some(Err(_)) => ("timeout", "Công cụ phản hồi quá lâu. Bạn thử lại sau nhé."),
                Some(Ok(Err(ToolError::Denied))) => {
                    denied = true;
                    ("denied", "Bạn không có quyền dùng công cụ này.")
                }
                Some(Ok(Err(ToolError::InvalidArguments(_)))) => {
                    ("invalid_arguments", "Tham số công cụ không hợp lệ.")
                }
                Some(Ok(Err(ToolError::NotFound(_)))) => {
                    ("not_found", "Không tìm thấy công cụ hoặc dữ liệu.")
                }
                _ => ("failed", "Không thể đọc dữ liệu lúc này."),
            };
            (
                false,
                json!({"error":code,"message":message}),
                message.into(),
                0,
                None,
            )
        }
    };
    stream::send(
        tx,
        StreamEvent::ToolFinished {
            call_id: call.id.clone(),
            tool: call.name.clone(),
            ok,
            summary_vi: summary_vi.clone(),
        },
    );
    let span = tracing::Span::current();
    span.record("taphoa.tool.ok", ok);
    span.record("taphoa.tool.rows", rows as i64);
    span.record("taphoa.tool.denied", denied);
    let empty = ok && data_is_empty(&data);
    let record = ToolRecord {
        span_id: telemetry::span_id(&span).unwrap_or_else(|| Uuid::new_v4().simple().to_string()),
        name: call.name.clone(),
        call_id: call.id.clone(),
        kind: tool.map(|t| t.kind()),
        args,
        ok,
        denied,
        rows,
        empty,
        latency: started.elapsed(),
        summary_vi: summary_vi.clone(),
    };
    (
        ChatMessage::tool(&call.id, data.to_string()),
        record,
        ToolSummary {
            call_id: call.id.clone(),
            tool: call.name.clone(),
            ok,
            summary_vi,
        },
        card,
    )
}
