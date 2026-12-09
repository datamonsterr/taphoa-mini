//! A bounded agent turn: model fallback, parallel permission-checked tools and durable replies.

mod context;
mod guard;
mod tool_loop;

use self::context::{HistoryMessage, build_context};
use self::guard::{
    error_text, guard_text, has_proposal, has_ungrounded_number, parse_text_tool_calls,
    trim_tool_results, unmatched_numbers,
};
use self::tool_loop::run_tool;
use super::Language;
use super::eval::{self, EvalContext};
use super::model::{ChatMessage, ChatRequest, ChatRole, ModelError, Usage, UsageCost};
use super::quota::{self, QuotaOutcome};
use super::stream::{self, Sender, StreamEvent};
use super::telemetry;
use super::threads;
use super::tools::{ToolContext, ToolKind};
use crate::auth::Actor;
use crate::auth::data::pool;
use crate::error::ValidJson;
use crate::{ApiError, ApiResult, AppState};
use axum::extract::{Path, State};
use axum::http::HeaderMap;
use axum::response::IntoResponse;
use chrono::NaiveDate;
use futures_util::future::join_all;
use serde::{Deserialize, Serialize};
use serde_json::{Value, json};
use std::time::{Duration, Instant};
use tokio::sync::mpsc;
use tracing::Instrument;
use tracing::instrument::WithSubscriber;
use uuid::Uuid;

pub const PROMPT_VERSION: &str = "9";

/// Tool calls run per model response; the rest get a `too_many_tool_calls` error.
const MAX_TOOL_CALLS: usize = 8;

#[derive(Debug, Clone)]
pub struct ModelAttempt {
    pub span_id: String,
    pub request: ChatRequest,
    pub content: String,
    pub model: String,
    pub fallback_index: usize,
    pub latency: Duration,
    pub time_to_first_token: Option<Duration>,
    pub http_status: Option<u16>,
    pub usage: Usage,
    pub error: Option<ModelError>,
    pub finish_reason: Option<String>,
    pub generation_id: Option<String>,
}
#[derive(Debug, Clone)]
pub struct ToolRecord {
    pub span_id: String,
    pub name: String,
    pub call_id: String,
    pub kind: Option<ToolKind>,
    pub args: Value,
    pub ok: bool,
    pub denied: bool,
    pub rows: usize,
    /// The tool ran fine and found nothing: no row and no figure other than zero.
    pub empty: bool,
    pub latency: Duration,
    pub summary_vi: String,
}
#[derive(Debug, Clone, Serialize)]
pub struct ToolSummary {
    pub call_id: String,
    pub tool: String,
    pub ok: bool,
    pub summary_vi: String,
}
/// Completed turn data consumed by the asynchronous telemetry hook.
#[derive(Debug, Clone)]
pub struct TurnRecord {
    pub span_id: Option<String>,
    pub input: String,
    pub context: Option<Value>,
    pub latency: Duration,
    pub actor: Actor,
    pub today: NaiveDate,
    pub language: Language,
    pub prompt_version: &'static str,
    pub thread_id: Uuid,
    pub message_id: Uuid,
    pub trace_id: String,
    pub eval: Option<EvalContext>,
    pub attempts: Vec<ModelAttempt>,
    pub tools: Vec<ToolRecord>,
    pub content: String,
    pub transcript: Vec<ChatMessage>,
    pub tool_calls: Vec<ToolSummary>,
    pub cards: Vec<Value>,
    pub model: Option<String>,
    pub usage: Usage,
    pub error: Option<&'static str>,
    /// The grounding guard discarded an ungrounded answer and re-prompted with a system note.
    pub grounding_retry: bool,
}
/// Dispatch telemetry without blocking the reply on the analytics sink.
pub async fn turn_finished(state: &AppState, record: &TurnRecord) {
    telemetry::turn_finished(state, record);
}

#[derive(Deserialize)]
#[serde(deny_unknown_fields)]
pub(crate) struct SendMessage {
    content: String,
    language: Language,
    #[serde(default)]
    attachments: Vec<Attachment>,
}
#[derive(Serialize, Deserialize)]
#[serde(untagged)]
enum Attachment {
    Image(ImageAttachment),
    Receipt(ReceiptAttachment),
}
#[derive(Serialize, Deserialize)]
#[serde(deny_unknown_fields)]
struct ImageAttachment {
    image_id: Uuid,
}
#[derive(Serialize, Deserialize)]
#[serde(deny_unknown_fields)]
struct ReceiptAttachment {
    receipt_id: Uuid,
}
/// Most attachments one message may carry (the app sends one or two).
const MAX_ATTACHMENTS: usize = 4;

/// Reject long lists (400), drop duplicates and confirm in one query per kind that the store owns
/// every image and receipt; a missing one is a 404.
async fn check_attachments(
    db: &sqlx::PgPool,
    actor: &Actor,
    attachments: &mut Vec<Attachment>,
) -> ApiResult<()> {
    if attachments.len() > MAX_ATTACHMENTS {
        return Err(ApiError::validation_failed(
            "a message takes at most 4 attachments",
        ));
    }
    let mut seen = std::collections::HashSet::new();
    attachments.retain(|a| {
        seen.insert(match a {
            Attachment::Image(a) => (false, a.image_id),
            Attachment::Receipt(a) => (true, a.receipt_id),
        })
    });
    for (receipt, query) in [
        (
            false,
            "SELECT count(*) FROM images WHERE store_id=$1 AND id = ANY($2)",
        ),
        (
            true,
            "SELECT count(*) FROM receipts WHERE store_id=$1 AND id = ANY($2)",
        ),
    ] {
        let ids: Vec<Uuid> = attachments
            .iter()
            .filter_map(|a| match (a, receipt) {
                (Attachment::Image(a), false) => Some(a.image_id),
                (Attachment::Receipt(a), true) => Some(a.receipt_id),
                _ => None,
            })
            .collect();
        if ids.is_empty() {
            continue;
        }
        let found: i64 = sqlx::query_scalar(query)
            .bind(actor.store_id)
            .bind(&ids)
            .fetch_one(db)
            .await?;
        if found != ids.len() as i64 {
            return Err(ApiError::not_found());
        }
    }
    Ok(())
}

fn user_text(content: &str, attachments: &[Attachment]) -> String {
    let mut text = content.to_owned();
    for attachment in attachments {
        match attachment {
            Attachment::Receipt(a) => text.push_str(&format!(
                "\n[đính kèm hóa đơn {}] (receipt_id)",
                a.receipt_id
            )),
            Attachment::Image(a) => {
                text.push_str(&format!("\n[đính kèm ảnh {}] (image_id)", a.image_id))
            }
        }
    }
    text
}

pub(crate) async fn send_message(
    State(state): State<AppState>,
    actor: Actor,
    Path(id): Path<String>,
    headers: HeaderMap,
    ValidJson(mut input): ValidJson<SendMessage>,
) -> ApiResult<impl IntoResponse> {
    if !(1..=4000).contains(&input.content.chars().count()) {
        return Err(ApiError::validation_failed(
            "content must contain 1 to 4000 characters",
        ));
    }
    let thread_id = threads::parse_id(&id)?;
    let db = pool(&state)?;
    let thread = threads::load_thread(db, &actor, thread_id).await?;
    // Bounded and de-duplicated before any query or prompt text; the store checks run in one
    // query per kind.
    check_attachments(db, &actor, &mut input.attachments).await?;
    let eval = eval::from_headers(&headers, &state.assistant.config);
    let today = eval
        .as_ref()
        .map_or_else(|| state.clock.today(), |e| e.today);
    let store_name: String = sqlx::query_scalar("SELECT name FROM stores WHERE id=$1")
        .bind(actor.store_id)
        .fetch_one(db)
        .await?;
    let mut history: Vec<HistoryMessage> = sqlx::query_as("SELECT role,content,attachments,transcript,created_at FROM assistant_messages WHERE store_id=$1 AND thread_id=$2 AND status<>'streaming' ORDER BY created_at DESC,id DESC LIMIT 21")
        .bind(actor.store_id).bind(thread_id).fetch_all(db).await?;
    history.reverse();
    let previous_user = history
        .iter()
        .rev()
        .find(|m| m.role == "user")
        .map(|m| m.created_at);
    let notes: Vec<(String, String)> = sqlx::query_as("SELECT summary_vi,status FROM assistant_actions WHERE store_id=$1 AND thread_id=$2 AND status IN ('done','rejected') AND ($3::timestamptz IS NULL OR decided_at>$3) ORDER BY decided_at,id")
        .bind(actor.store_id).bind(thread_id).bind(previous_user).fetch_all(db).await?;
    let mut messages = build_context(
        &store_name,
        &actor,
        today,
        input.language,
        thread.context.as_ref(),
        history,
        notes,
    );
    messages.push(ChatMessage::user(user_text(
        &input.content,
        &input.attachments,
    )));
    let user_id = Uuid::now_v7();
    let message_id = Uuid::now_v7();
    let mut tx = db.begin().await?;
    sqlx::query("INSERT INTO assistant_messages(id,thread_id,store_id,role,content,attachments) VALUES($1,$2,$3,'user',$4,$5)")
        .bind(user_id).bind(thread_id).bind(actor.store_id).bind(&input.content).bind(json!(input.attachments)).execute(&mut *tx).await?;
    sqlx::query("INSERT INTO assistant_messages(id,thread_id,store_id,role,content,status) VALUES($1,$2,$3,'assistant','','streaming')")
        .bind(message_id).bind(thread_id).bind(actor.store_id).execute(&mut *tx).await?;
    tx.commit().await?;
    let (tx, rx) = mpsc::unbounded_channel();
    let span = telemetry::invoke_span(thread_id, thread.context.as_ref());
    let trace_id = telemetry::trace_id(&span);
    let language = input.language;
    let guard = (state.clone(), tx.clone());
    let turn = tokio::spawn(
        async move {
            crate::telemetry::record_identity(&actor);
            stream::send(
                &tx,
                StreamEvent::Created {
                    message_id,
                    thread_id,
                },
            );
            let ctx = ToolContext {
                state: state.clone(),
                actor,
                today,
                language: input.language,
                thread_id,
                message_id,
                trace_id: Some(trace_id),
            };
            let mut record = run_turn(&ctx, eval, messages, &tx).await;
            record.context = thread.context;
            tracing::Span::current().record(
                "taphoa.assistant.use_cases",
                telemetry::use_cases(record.tools.iter().map(|t| t.name.as_str())).join(","),
            );
            if persist(&state, &record).await.is_err() {
                record.error = Some("internal");
                mark_failed(&state, message_id).await;
            }
            turn_finished(&state, &record).await;
            if let Some(code) = record.error {
                stream::send(
                    &tx,
                    StreamEvent::Error {
                        code,
                        message_vi: error_text(code, input.language).into(),
                    },
                );
            } else {
                stream::send(
                    &tx,
                    StreamEvent::Completed {
                        message_id,
                        model: record.model.unwrap_or_default(),
                        usage: record.usage,
                    },
                );
            }
        }
        .instrument(span)
        .with_current_subscriber(),
    );
    // A panic in the turn must not leave the assistant row `streaming`.
    tokio::spawn(async move {
        if turn.await.is_err() {
            let (state, tx) = guard;
            mark_failed(&state, message_id).await;
            stream::send(
                &tx,
                StreamEvent::Error {
                    code: "internal",
                    message_vi: error_text("internal", language).into(),
                },
            );
        }
    });
    Ok(stream::response(rx))
}

fn text(record: &mut TurnRecord, tx: &Sender, value: String) {
    record.content.push_str(&value);
    stream::send(tx, StreamEvent::Delta { text: value });
}

/// Runs independently of the HTTP body: sending into a closed channel is harmless.
pub async fn run_turn(
    ctx: &ToolContext,
    eval: Option<EvalContext>,
    messages: Vec<ChatMessage>,
    tx: &Sender,
) -> TurnRecord {
    let started = Instant::now();
    let mut record = run_turn_inner(ctx, eval, messages, tx).await;
    record.latency = started.elapsed();
    record
}
async fn run_turn_inner(
    ctx: &ToolContext,
    eval: Option<EvalContext>,
    mut messages: Vec<ChatMessage>,
    tx: &Sender,
) -> TurnRecord {
    let state = &ctx.state;
    let config = &state.assistant.config;
    let mut record = TurnRecord {
        span_id: telemetry::span_id(&tracing::Span::current()),
        input: messages
            .iter()
            .rev()
            .find(|m| m.role == ChatRole::User)
            .and_then(|m| m.content.clone())
            .unwrap_or_default(),
        context: None,
        latency: Duration::ZERO,
        actor: ctx.actor.clone(),
        today: ctx.today,
        language: ctx.language,
        prompt_version: PROMPT_VERSION,
        thread_id: ctx.thread_id,
        message_id: ctx.message_id,
        trace_id: ctx
            .trace_id
            .clone()
            .unwrap_or_else(|| Uuid::new_v4().simple().to_string()),
        eval,
        attempts: vec![],
        tools: vec![],
        content: String::new(),
        transcript: vec![],
        tool_calls: vec![],
        cards: vec![],
        model: None,
        usage: Usage::default(),
        error: None,
        grounding_retry: false,
    };
    if super::policy::seller_day_close(ctx.actor.role, &record.input) {
        let reply = match ctx.language {
            Language::Vi => {
                "Số liệu chốt sổ, tiền kiểm quỹ và chênh lệch quỹ chỉ chủ cửa hàng được xem. Em hỏi trực tiếp chủ cửa hàng nhé."
            }
            Language::En => {
                "Only the store owner can view day-close and cash reconciliation figures. Please ask the owner."
            }
        };
        record.model = Some("policy".into());
        record.usage.cost = Some(UsageCost {
            input_usd: Some(0.0),
            output_usd: Some(0.0),
            total_usd: 0.0,
        });
        record
            .transcript
            .push(ChatMessage::assistant(Some(reply.into()), vec![]));
        text(&mut record, tx, reply.into());
        return record;
    }
    let openrouter_exhausted = config
        .free_quota_applies(record.eval.as_ref().and_then(|e| e.model.as_deref()))
        && quota::openrouter_exhausted(state).await;
    let quota = if openrouter_exhausted {
        Ok(QuotaOutcome::Exceeded)
    } else if record.eval.is_some() {
        Ok(QuotaOutcome::Allowed { used: 0 })
    } else {
        quota::take_message(
            state,
            ctx.actor.store_id,
            ctx.today,
            config.daily_messages_per_store,
        )
        .await
    };
    match quota {
        Ok(QuotaOutcome::Exceeded) => {
            telemetry::quota_hit(
                state,
                &ctx.actor,
                &record.trace_id,
                ctx.thread_id,
                record.eval.as_ref(),
                if openrouter_exhausted {
                    "openrouter"
                } else {
                    "store"
                },
            );
            record.error = Some("quota");
            text(&mut record, tx, error_text("quota", ctx.language).into());
            return record;
        }
        Err(_) => {
            record.error = Some("internal");
            return record;
        }
        _ => {}
    }
    let Some(model) = &state.assistant.model else {
        record.error = Some("model_unavailable");
        return record;
    };
    let models = record
        .eval
        .as_ref()
        .and_then(|e| e.model.as_ref())
        .map_or_else(|| config.models.clone(), |id| vec![id.clone()]);
    if models.is_empty() {
        record.error = Some("model_unavailable");
        return record;
    }
    let max_calls = config.max_model_calls.min(6);
    let mut first_model_index = 0;
    let mut received_response = false;
    while record.attempts.len() < max_calls {
        let mut answer = None;
        let mut all_timeouts = true;
        // Until a proposal succeeds, text is held back so an answer with unbacked figures never reaches the user.
        let buffering = !has_proposal(&record);
        for (index, id) in models.iter().enumerate().skip(first_model_index) {
            if record.attempts.len() >= max_calls {
                break;
            }
            trim_tool_results(&mut messages, false);
            let request = ChatRequest {
                model: id.clone(),
                messages: messages.clone(),
                tools: state.assistant.registry.specs_for(&ctx.actor),
                max_tokens: 2048,
                reasoning_effort: Some(config.reasoning_effort.clone()),
                tool_choice: (record.grounding_retry && !record.tools.iter().any(|t| t.ok))
                    .then(|| "required".into()),
            };
            let (deltas, mut rx) = mpsc::unbounded_channel();
            let started = Instant::now();
            let span = telemetry::chat_span(id, index, model.server_address());
            let attempt_span_id =
                telemetry::span_id(&span).unwrap_or_else(|| Uuid::new_v4().simple().to_string());
            let call = model.chat(&request, &deltas).instrument(span.clone());
            tokio::pin!(call);
            let mut emitted = false;
            let mut first_token = None;
            let mut attempt_content = String::new();
            let mut held = String::new();
            let result = loop {
                tokio::select! {
                    delta = rx.recv() => if let Some(delta) = delta {
                        first_token.get_or_insert_with(||started.elapsed());
                        emitted |= !delta.is_empty(); attempt_content.push_str(&delta);
                        if buffering { held.push_str(&delta) } else { text(&mut record,tx,delta) }
                    },
                    result = &mut call => break result,
                }
            };
            while let Ok(delta) = rx.try_recv() {
                first_token.get_or_insert_with(|| started.elapsed());
                emitted |= !delta.is_empty();
                attempt_content.push_str(&delta);
                if buffering {
                    held.push_str(&delta);
                } else {
                    text(&mut record, tx, delta);
                }
            }
            let mut attempt = ModelAttempt {
                span_id: attempt_span_id,
                request: request.clone(),
                content: attempt_content,
                model: id.clone(),
                fallback_index: index,
                latency: started.elapsed(),
                time_to_first_token: first_token,
                http_status: None,
                usage: Usage::default(),
                error: None,
                finish_reason: None,
                generation_id: None,
            };
            if let Ok(response) = &result {
                attempt.generation_id = response.generation_id.clone();
                attempt.model = response.model.clone();
                attempt.content = response.content.clone();
                attempt.http_status = Some(response.http_status);
                attempt.usage = response.usage;
                attempt.time_to_first_token = response.time_to_first_token.or(first_token);
                attempt.finish_reason = Some(response.finish_reason.clone());
                if received_response {
                    record.usage.accumulate(response.usage);
                } else {
                    record.usage = response.usage;
                    received_response = true;
                }
            }
            let result = result.and_then(|response| {
                if response
                    .tool_calls
                    .iter()
                    .any(|c| serde_json::from_str::<Value>(&c.arguments).is_err())
                {
                    Err(ModelError::InvalidToolCall {
                        message: "tool arguments are not JSON".into(),
                    })
                } else {
                    Ok(response)
                }
            });
            match result {
                Ok(response) => {
                    first_model_index = index;
                    telemetry::attempt_finished(&span, &attempt);
                    record.attempts.push(attempt);
                    answer = Some((response, emitted, held));
                    break;
                }
                Err(error) => {
                    all_timeouts &= matches!(error, ModelError::Timeout);
                    attempt.http_status = error.http_status().or(attempt.http_status);
                    tracing::warn!(
                        model = %id,
                        error_kind = telemetry::error_info(&error).0,
                        http_status = attempt.http_status,
                        "assistant model attempt failed"
                    );
                    attempt.error = Some(error.clone());
                    telemetry::attempt_finished(&span, &attempt);
                    record.attempts.push(attempt);
                    if record.grounding_retry && buffering {
                        tracing::warn!(
                            model = %id,
                            reason = "retry_failed",
                            "assistant grounding retry failed"
                        );
                        let fallback = guard_text(&record, ctx.language);
                        text(&mut record, tx, fallback.into());
                        return record;
                    }
                    if !buffering && !held.is_empty() {
                        text(&mut record, tx, std::mem::take(&mut held));
                    }
                    if matches!(error, ModelError::DailyQuota { .. }) {
                        quota::mark_openrouter_exhausted(state).await;
                        telemetry::quota_hit(
                            state,
                            &ctx.actor,
                            &record.trace_id,
                            ctx.thread_id,
                            record.eval.as_ref(),
                            "openrouter",
                        );
                        record.error = Some("quota");
                        text(&mut record, tx, error_text("quota", ctx.language).into());
                        return record;
                    }
                    if emitted || !error.retryable() {
                        record.error = Some("model_unavailable");
                        return record;
                    }
                }
            }
        }
        let Some((mut response, emitted, mut held)) = answer else {
            // Six tool turns terminate gracefully; an exhausted fallback list is a model error.
            record.error = Some(if all_timeouts {
                "timeout"
            } else {
                "model_unavailable"
            });
            return record;
        };
        record.model = Some(response.model.clone());
        if response.tool_calls.is_empty() {
            let registry = &state.assistant.registry;
            if let Some(calls) = parse_text_tool_calls(
                &response.content,
                &|name| registry.get(name).is_some(),
                record.tools.len(),
            ) {
                response.tool_calls = calls;
                response.content.clear();
                held.clear();
            }
        }
        if buffering && response.tool_calls.is_empty() {
            let answer = if held.is_empty() {
                response.content.clone()
            } else {
                held
            };
            let unmatched = unmatched_numbers(&record, &answer);
            if !unmatched.is_empty() {
                if record.eval.is_some() {
                    tracing::warn!(unmatched_numbers = ?unmatched, "assistant eval grounding mismatch");
                }
                tracing::warn!(
                    model = %response.model,
                    reason = if record.grounding_retry {
                        "still_ungrounded"
                    } else {
                        "ungrounded_numbers"
                    },
                    "assistant grounding guard fired"
                );
                if record.grounding_retry || record.attempts.len() >= max_calls {
                    let fallback = guard_text(&record, ctx.language);
                    text(&mut record, tx, fallback.into());
                    return record;
                }
                // Drop the answer and ask once more; tool_choice stays auto.
                record.grounding_retry = true;
                // The model needs the rejected draft and the mismatches to repair it.
                // Neither becomes evidence: only user input and tools enter the guard.
                messages.push(ChatMessage::assistant(Some(answer), vec![]));
                messages.push(ChatMessage::system(format!("Các số chưa khớp: {unmatched:?}. Đây là bản nháp bị từ chối, chưa gửi cho người dùng, không phải dữ liệu. Viết lại toàn bộ câu trả lời cuối để trả lời câu hỏi ban đầu; không nói câu trên đã đúng hay giải thích việc sửa bản nháp. {}", if record.tools.iter().any(|t| t.ok) {
                    "Có số liệu chưa khớp. Dùng lại kết quả công cụ trong lượt này, viết đúng số và đơn vị; chỉ gọi thêm công cụ nếu thiếu dữ liệu. Không lặp lại công cụ đã có dữ liệu."
                } else {
                    "Hãy gọi công cụ để lấy số liệu trước khi trả lời."
                })));
                continue;
            }
            if !answer.is_empty() {
                record
                    .transcript
                    .push(ChatMessage::assistant(Some(answer.clone()), vec![]));
                text(&mut record, tx, answer);
                return record;
            }
        } else if !held.is_empty() {
            // A tool-call preamble is also model text; do not leak invented figures.
            if !has_ungrounded_number(&record, &held) {
                text(&mut record, tx, held);
            }
        }
        let message =
            ChatMessage::assistant(Some(response.content.clone()), response.tool_calls.clone());
        record.transcript.push(message.clone());
        messages.push(message);
        if response.tool_calls.is_empty() {
            // Providers normally send deltas. Preserve a valid non-streaming reply too.
            if !emitted && !response.content.is_empty() {
                text(&mut record, tx, response.content.clone());
            }
            if !response.content.is_empty() || emitted {
                return record;
            }
        } else {
            let results = join_all(
                response
                    .tool_calls
                    .iter()
                    .enumerate()
                    .map(|(index, call)| run_tool(ctx, call, tx, index >= MAX_TOOL_CALLS)),
            )
            .await;
            for (message, tool, summary, card) in results {
                record.transcript.push(message.clone());
                messages.push(message);
                record.tools.push(tool);
                record.tool_calls.push(summary);
                if let Some(card) = card {
                    record.cards.push(card);
                }
            }
        }
    }
    text(
        &mut record,
        tx,
        if ctx.language == Language::Vi {
            "Xin lỗi, mình chưa thể hoàn tất yêu cầu. Bạn thử hỏi ngắn gọn hơn nhé."
        } else {
            "Sorry, I could not finish this request. Please try a shorter question."
        }
        .into(),
    );
    record
}

/// Minimal write used when `persist` fails or the turn task panics.
async fn mark_failed(state: &AppState, message_id: Uuid) {
    let Ok(db) = pool(state) else { return };
    let _ = sqlx::query(
        "UPDATE assistant_messages SET status='failed' WHERE id=$1 AND status='streaming'",
    )
    .bind(message_id)
    .execute(db)
    .await;
}
async fn persist(state: &AppState, record: &TurnRecord) -> ApiResult<()> {
    let mut tx = pool(state)?.begin().await?;
    sqlx::query("UPDATE assistant_messages SET content=$2,tool_calls=$3,transcript=$4,cards=$5,model=$6,input_tokens=$7,output_tokens=$8,trace_id=$9,status=$10,span_id=COALESCE(span_id,$11) WHERE id=$1")
        .bind(record.message_id).bind(&record.content).bind(json!(record.tool_calls)).bind(json!(record.transcript)).bind(json!(record.cards)).bind(&record.model)
        .bind(i32::try_from(record.usage.input_tokens).unwrap_or(i32::MAX)).bind(i32::try_from(record.usage.output_tokens).unwrap_or(i32::MAX)).bind(&record.trace_id)
        .bind(if record.error.is_some() {"failed"} else {"complete"}).bind(&record.span_id).execute(&mut *tx).await?;
    sqlx::query(
        "UPDATE assistant_threads SET updated_at=now(),title=COALESCE(title,(SELECT left(content,60) FROM assistant_messages WHERE thread_id=$1 AND role='user' ORDER BY created_at,id LIMIT 1)) WHERE id=$1",
    )
    .bind(record.thread_id)
    .execute(&mut *tx)
    .await?;
    tx.commit().await?;
    Ok(())
}

#[cfg(test)]
mod tests;
