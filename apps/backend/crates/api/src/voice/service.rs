//! One utterance: quota, catalog hint, model chain, rules and match, customer, stored row,
//! telemetry. The audio lives only in the request and is dropped with it.
use super::{
    VoiceState, audio, draft,
    model::{AudioClip, Intent, Parsed, VoiceModel, VoiceParse},
    quota::{self, QuotaOutcome},
    speech,
    telemetry::{self, CallRecord, Counts},
};
use crate::{
    ApiError, ApiResult, AppState,
    assistant::{Language, model::ModelError, telemetry as assistant},
    auth::Actor,
};
use axum::http::StatusCode;
use chrono::{DateTime, Utc};
use serde_json::{Value, json};
use std::time::Instant;
use tracing::Instrument;
use uuid::Uuid;

#[derive(Debug, Clone, Copy, PartialEq, Eq)]
pub enum Mode {
    Sale,
    Transcribe,
}
impl Mode {
    pub fn as_str(self) -> &'static str {
        match self {
            Self::Sale => "sale",
            Self::Transcribe => "transcribe",
        }
    }
}

pub struct Request {
    pub id: Uuid,
    pub mode: Mode,
    pub language: Language,
    pub entry: String,
    pub clip: AudioClip,
    pub audio_seconds: Option<f64>,
    /// The member opted in to keep this clip for the golden set (donate=true).
    pub donate: bool,
    /// Eval runs pin the chain to one slug (`X-Taphoa-Eval-Model`, only when eval headers are on).
    pub model_override: Option<String>,
    /// Handler start, so `latency_ms` includes reading the upload.
    pub started: Instant,
}

pub fn unavailable() -> ApiError {
    ApiError::new(
        StatusCode::SERVICE_UNAVAILABLE,
        "voice_unavailable",
        "voice understanding is unavailable",
    )
}
fn no_speech() -> ApiError {
    ApiError::new(
        StatusCode::UNPROCESSABLE_ENTITY,
        "no_speech",
        "nothing was heard",
    )
}
fn db(error: sqlx::Error) -> ApiError {
    crate::error::log_sqlx_error!(error, &error, "voice utterance query failed");
    ApiError::internal()
}

/// Pause before the single retry of a rate-limited last slug.
const RATE_LIMIT_PAUSE: std::time::Duration = std::time::Duration::from_millis(300);

/// Whether to retry the same slug once: it is the last in the chain, rate limited, not yet
/// retried, and the deadline leaves room for the pause and a call.
fn retry_last(
    error: &ModelError,
    index: usize,
    len: usize,
    retried: &mut bool,
    deadline: Instant,
) -> bool {
    let ok = error.is_rate_limited()
        && index + 1 == len
        && !*retried
        && Instant::now() + RATE_LIMIT_PAUSE * 2 < deadline;
    *retried |= ok;
    ok
}

async fn speech_verdict(clip: &AudioClip, max_seconds: f64) -> speech::Verdict {
    let Some(format) = audio::detect(&clip.bytes) else {
        return speech::Verdict::Unknown;
    };
    let bytes = clip.bytes.clone();
    tokio::task::spawn_blocking(move || speech::check_within(&bytes, format, max_seconds))
        .await
        .unwrap_or(speech::Verdict::Unknown)
}

struct ChainOk {
    parsed: Parsed,
    stt_fallback: bool,
}

async fn attempt<T>(
    model: &dyn VoiceModel,
    slug: &str,
    // (call kind, fallback index, utterance deadline)
    site: (&'static str, usize, Instant),
    calls: &mut Vec<CallRecord>,
    run: impl std::future::Future<Output = Result<T, ModelError>>,
    describe: impl Fn(
        &T,
    ) -> (
        Option<String>,
        crate::voice::model::ModelUsage,
        Option<String>,
        Option<u16>,
        Option<String>,
    ),
) -> Result<T, ModelError> {
    let (kind, index, deadline) = site;
    let span = telemetry::model_call_span(
        slug,
        kind,
        index,
        model.server_address(),
        model.provider_name(),
    );
    let started = Instant::now();
    let result = match tokio::time::timeout_at(deadline.into(), run.instrument(span.clone())).await
    {
        Ok(result) => result,
        Err(_) => Err(ModelError::Timeout),
    };
    let latency = started.elapsed();
    let mut record = CallRecord {
        kind,
        model: slug.to_owned(),
        response_model: None,
        fallback_index: index,
        usage: Default::default(),
        latency,
        http_status: None,
        finish_reason: None,
        error: None,
        span_id: assistant::span_id(&span),
        generation_id: None,
        provider: model.provider_name(),
    };
    match &result {
        Ok(value) => {
            let (response_model, usage, finish, status, generation_id) = describe(value);
            record.generation_id = generation_id;
            record.response_model = response_model;
            record.usage = usage;
            record.finish_reason = finish;
            record.http_status = status.or(Some(200));
        }
        Err(error) => {
            record.http_status = error.http_status();
            record.error = Some(error.clone());
        }
    }
    telemetry::call_finished(&span, &record);
    calls.push(record);
    result
}

fn describe_parsed(
    p: &Parsed,
) -> (
    Option<String>,
    super::model::ModelUsage,
    Option<String>,
    Option<u16>,
    Option<String>,
) {
    (
        Some(p.model.clone()),
        p.usage,
        p.finish_reason.clone(),
        Some(p.http_status),
        p.generation_id.clone(),
    )
}

/// Audio-native model per slug, then STT plus a text parse (voice.md "Architecture").
async fn run_chain(
    voice: &VoiceState,
    model: &dyn VoiceModel,
    req: &Request,
    hint: &str,
    calls: &mut Vec<CallRecord>,
) -> Option<ChainOk> {
    let cfg = &voice.config;
    let deadline = req.started + cfg.total_timeout;
    let expired = || Instant::now() >= deadline;
    let models: Vec<String> = req
        .model_override
        .clone()
        .map_or_else(|| cfg.models.clone(), |m| vec![m]);
    // A 429 moves on to the next slug; if the last slug is the one rate limited, one short retry
    // of it is made while the deadline allows.
    let mut index = 0;
    let mut retried = false;
    while index < models.len() {
        let slug = &models[index];
        if expired() {
            return None;
        }
        let result = attempt(
            model,
            slug,
            ("audio", index, deadline),
            calls,
            model.parse_audio(slug, &req.clip, hint, req.language),
            describe_parsed,
        )
        .await;
        match result {
            Ok(parsed) => {
                return Some(ChainOk {
                    parsed,
                    stt_fallback: false,
                });
            }
            Err(error) => {
                telemetry::model_failed(slug, "audio", &error);
                if retry_last(&error, index, models.len(), &mut retried, deadline) {
                    tokio::time::sleep(RATE_LIMIT_PAUSE).await;
                    continue;
                }
            }
        }
        index += 1;
    }
    let stt_index = models.len();
    if expired() {
        return None;
    }
    let transcript = attempt(
        model,
        &cfg.stt_model,
        ("stt", stt_index, deadline),
        calls,
        model.transcribe(&cfg.stt_model, &req.clip, req.language),
        |t| {
            (
                Some(t.model.clone()),
                t.usage,
                None,
                Some(200),
                t.generation_id.clone(),
            )
        },
    )
    .await
    .map_err(|error| telemetry::model_failed(&cfg.stt_model, "stt", &error))
    .ok()?;
    let text = transcript.text.trim().to_owned();
    if text.is_empty() {
        let parse = VoiceParse {
            intent: Intent::None,
            ..VoiceParse::default()
        };
        return Some(ChainOk {
            parsed: Parsed {
                model: transcript.model,
                parse,
                usage: transcript.usage,
                finish_reason: None,
                http_status: 200,
                generation_id: transcript.generation_id.clone(),
            },
            stt_fallback: true,
        });
    }
    let transcript_only = |model_name: String| ChainOk {
        parsed: Parsed {
            model: model_name,
            parse: VoiceParse {
                transcript: text.clone(),
                language: req.language.as_str().into(),
                intent: Intent::Chat,
                confidence: 0.5,
                ..VoiceParse::default()
            },
            usage: Default::default(),
            finish_reason: None,
            http_status: 200,
            generation_id: None,
        },
        stt_fallback: true,
    };
    if req.mode == Mode::Transcribe {
        return Some(transcript_only(transcript.model));
    }
    let parse_models: Vec<String> = req
        .model_override
        .clone()
        .map_or_else(|| cfg.parse_models.clone(), |m| vec![m]);
    let mut offset = 0;
    let mut retried = false;
    while offset < parse_models.len() {
        let slug = &parse_models[offset];
        if expired() {
            return None;
        }
        let result = attempt(
            model,
            slug,
            ("text", stt_index + 1 + offset, deadline),
            calls,
            model.parse_text(slug, &text, hint, req.language),
            describe_parsed,
        )
        .await;
        match result {
            Ok(mut parsed) => {
                if parsed.parse.transcript.trim().is_empty() {
                    parsed.parse.transcript = text.clone();
                }
                return Some(ChainOk {
                    parsed,
                    stt_fallback: true,
                });
            }
            Err(error) => {
                telemetry::model_failed(slug, "text", &error);
                if retry_last(&error, offset, parse_models.len(), &mut retried, deadline) {
                    tokio::time::sleep(RATE_LIMIT_PAUSE).await;
                    continue;
                }
            }
        }
        offset += 1;
    }
    None
}

/// With the member's opt-in, keep the clip for the golden set under `voice/<store>/<uuid>.<ext>`
/// and record a durable deletion entry before attempting the upload.
async fn donate_clip(state: &AppState, actor: &Actor, req: &Request, pool: &sqlx::PgPool) {
    let Some(storage) = state.storage.as_deref().filter(|_| req.donate) else {
        return;
    };
    let format = req.clip.format;
    let key = format!("voice/{}/{}.{}", actor.store_id, req.id, format);
    let content_type = match format {
        "m4a" => "audio/mp4",
        "wav" => "audio/wav",
        _ => "audio/ogg",
    };
    // Record the key's owner before writing: even an interrupted or ambiguous put is
    // discoverable by retention. Missing objects are safe to delete on a later pass.
    let recorded = sqlx::query("INSERT INTO voice_donations (utterance_id, store_id, created_at) SELECT id, store_id, created_at FROM voice_utterances WHERE id=$1 AND store_id=$2 ON CONFLICT DO NOTHING")
        .bind(req.id).bind(actor.store_id).execute(pool).await;
    if !matches!(recorded, Ok(ref result) if result.rows_affected() == 1) {
        tracing::warn!("donated voice clip could not be registered for deletion");
        return;
    }
    let marked =
        sqlx::query("UPDATE voice_utterances SET donated=true WHERE id=$1 AND store_id=$2")
            .bind(req.id)
            .bind(actor.store_id)
            .execute(pool)
            .await;
    if !matches!(marked, Ok(ref result) if result.rows_affected() == 1) {
        tracing::warn!("donated voice clip could not be marked");
        return;
    }
    if let Err(error) = storage
        .put(&key, content_type, req.clip.bytes.clone())
        .await
    {
        tracing::warn!(error = %error, "donated voice clip was not stored; retention will retry deletion");
    }
}

pub async fn create(
    state: &AppState,
    actor: &Actor,
    req: Request,
) -> ApiResult<(StatusCode, Value)> {
    let span = telemetry::utterance_span(req.id, req.mode.as_str(), &req.entry);
    span.in_scope(|| crate::telemetry::record_identity(actor));
    let result = run(state, actor, &req, &span)
        .instrument(span.clone())
        .await;
    if let Err(error) = &result {
        telemetry::failed(&span, error.code);
    }
    result
}

async fn run(
    state: &AppState,
    actor: &Actor,
    req: &Request,
    span: &tracing::Span,
) -> ApiResult<(StatusCode, Value)> {
    let voice = &state.voice;
    let model = voice.model.clone().ok_or_else(unavailable)?;
    let pool = crate::auth::data::pool(state)?;
    if let QuotaOutcome::Exceeded = quota::take(
        state,
        actor.store_id,
        voice.config.daily_utterances_per_store,
    )
    .await?
    {
        return Err(quota::exceeded());
    }
    // The unit is spent from here on; a server fault (503, failed write) gives it back.
    let result = process(state, actor, req, span, model, pool).await;
    if result.as_ref().is_err_and(|e| e.status.is_server_error()) {
        quota::refund(state, actor.store_id).await;
    }
    result
}

async fn process(
    state: &AppState,
    actor: &Actor,
    req: &Request,
    span: &tracing::Span,
    model: std::sync::Arc<dyn VoiceModel>,
    pool: &sqlx::PgPool,
) -> ApiResult<(StatusCode, Value)> {
    let voice = &state.voice;
    // Speech gate: silence or steady noise never reaches a model (it would invent a sale from
    // the catalog hint). The unit stays spent; there is no model cost.
    let max_seconds = f64::from(voice.config.max_seconds) + super::DURATION_SLACK_SECONDS;
    let verdict = speech_verdict(&req.clip, max_seconds).await;
    if verdict == speech::Verdict::TooLong {
        // The header said the clip was short; the decoded audio is not. The unit stays spent.
        return Err(ApiError::bad_request(
            "audio_too_long",
            "audio is longer than the allowed duration",
        ));
    }
    if verdict == speech::Verdict::Silent {
        telemetry::utterance_finished(
            span,
            req.audio_seconds,
            None,
            false,
            "none",
            Counts::default(),
            req.started.elapsed().as_millis() as u64,
        );
        return Err(no_speech());
    }
    let hint = voice
        .hints
        .get(pool, actor.store_id, voice.config.hint_ttl)
        .await
        .map_err(db)?;
    let trace = assistant::trace_id(span);
    let mut calls = Vec::new();
    let chain = run_chain(voice, model.as_ref(), req, &hint, &mut calls).await;
    telemetry::generations(state, actor, req.id, &trace, &calls);
    let Some(ChainOk {
        parsed,
        stt_fallback,
    }) = chain
    else {
        return Err(unavailable());
    };
    let Parsed {
        model: answered,
        parse,
        ..
    } = parsed;
    let transcript = parse.transcript.trim().to_owned();
    let finish = |intent: &str, counts: Counts, model: Option<&str>| {
        telemetry::utterance_finished(
            span,
            req.audio_seconds,
            model,
            stt_fallback,
            intent,
            counts,
            req.started.elapsed().as_millis() as u64,
        );
    };
    // A transcript denser than human speech is invented, whatever the clip's energy was.
    let invented = speech::implausible_rate(&transcript, req.audio_seconds);
    if parse.intent == Intent::None || transcript.is_empty() || invented {
        finish("none", Counts::default(), Some(&answered));
        return Err(no_speech());
    }
    let mut draft_out = None;
    if req.mode == Mode::Sale && parse.intent == Intent::Sale {
        draft_out = draft::build(state, actor, &parse).await?;
        if draft_out.is_none() {
            // The model heard a sale but named nothing sellable.
            finish("none", Counts::default(), Some(&answered));
            return Err(no_speech());
        }
    }
    let counts = draft_out
        .as_ref()
        .map_or_else(Counts::default, |d| d.counts);
    let latency_ms = req.started.elapsed().as_millis() as u64;
    let language = match parse.language.as_str() {
        "en" => "en",
        "vi" => "vi",
        _ => req.language.as_str(),
    };
    let parsed_json = serde_json::to_value(&parse).map_err(|_| ApiError::internal())?;
    let created_at: DateTime<Utc> = sqlx::query_scalar(
        "INSERT INTO voice_utterances(id,store_id,member,mode,language,entry,intent,transcript,parsed,draft,model,stt_fallback,latency_ms)
         VALUES($1,$2,$3,$4,$5,$6,$7,$8,$9,$10,$11,$12,$13) RETURNING created_at",
    )
    .bind(req.id)
    .bind(actor.store_id)
    .bind(actor.member_id)
    .bind(req.mode.as_str())
    .bind(language)
    .bind(&req.entry)
    .bind(parse.intent.as_str())
    .bind(&transcript)
    .bind(&parsed_json)
    .bind(draft_out.as_ref().map(|d| &d.stored))
    .bind(&answered)
    .bind(stt_fallback)
    .bind(i32::try_from(latency_ms).unwrap_or(i32::MAX))
    .fetch_one(pool)
    .await
    .map_err(db)?;
    donate_clip(state, actor, req, pool).await;
    finish(parse.intent.as_str(), counts, Some(&answered));
    if draft_out.is_some() {
        telemetry::drafted(state, actor, &trace, counts, latency_ms, stt_fallback);
    }
    let mut body = json!({
        "id": req.id,
        "mode": req.mode.as_str(),
        "transcript": transcript,
        "language": language,
        "intent": parse.intent.as_str(),
        "confidence": if parse.confidence.is_finite() { parse.confidence.clamp(0.0, 1.0) } else { 0.0 },
        "model": answered,
        "stt_fallback": stt_fallback,
        "latency_ms": latency_ms,
        "created_at": created_at,
    });
    if let Some(d) = draft_out {
        body["sale_draft"] = d.api;
    }
    Ok((StatusCode::CREATED, body))
}

#[cfg(test)]
mod tests {
    use super::*;
    use crate::voice::{
        VoiceConfig,
        scripted::{ScriptedVoiceModel, Step},
    };
    use std::sync::{Arc, Mutex};

    #[derive(Clone, Default)]
    struct Captured(Arc<Mutex<Vec<u8>>>);
    impl std::io::Write for Captured {
        fn write(&mut self, bytes: &[u8]) -> std::io::Result<usize> {
            self.0.lock().unwrap().extend_from_slice(bytes);
            Ok(bytes.len())
        }
        fn flush(&mut self) -> std::io::Result<()> {
            Ok(())
        }
    }
    impl<'a> tracing_subscriber::fmt::MakeWriter<'a> for Captured {
        type Writer = Self;
        fn make_writer(&'a self) -> Self {
            self.clone()
        }
    }

    #[tokio::test(flavor = "current_thread")]
    async fn failed_chain_logs_status_router_code_and_safe_message() {
        let captured = Captured::default();
        let subscriber = tracing_subscriber::fmt()
            .with_ansi(false)
            .without_time()
            .with_writer(captured.clone())
            .finish();
        let _guard = tracing::subscriber::set_default(subscriber);
        let failure = ModelError::Upstream {
            status: 402,
            code: Some("402".into()),
            message: "This request requires at least $0.50 in balance for audio".into(),
            limit_source: Some("openrouter_key_limit".into()),
        };
        let model = ScriptedVoiceModel::new([
            Step::error(failure.clone()),
            Step::error(failure),
            Step::error(ModelError::Timeout),
        ]);
        let voice = VoiceState {
            config: Arc::new(VoiceConfig::default()),
            ..Default::default()
        };
        let req = Request {
            id: Uuid::now_v7(),
            mode: Mode::Sale,
            language: crate::assistant::Language::Vi,
            entry: "chat".into(),
            clip: AudioClip {
                bytes: b"private audio".to_vec(),
                format: "m4a",
            },
            audio_seconds: Some(2.0),
            donate: false,
            model_override: None,
            started: Instant::now(),
        };
        let mut calls = Vec::new();
        assert!(
            run_chain(&voice, &model, &req, "private user text", &mut calls)
                .await
                .is_none()
        );
        assert_eq!(calls.len(), 3);
        assert_eq!(model.remaining(), 0);
        let logs = String::from_utf8(captured.0.lock().unwrap().clone()).unwrap();
        for field in [
            "voice_call=\"audio\"",
            "voice_call=\"stt\"",
            "http_status=Some(402)",
            "openrouter_code=Some(\"402\")",
            "error=\"spend_limit\"",
            "limit_source=Some(\"openrouter_key_limit\")",
            "This request requires at least $0.50 in balance for audio",
            "error=\"timeout\"",
            "http_status=None",
        ] {
            assert!(logs.contains(field), "missing {field}: {logs}");
        }
        assert!(!logs.contains("private"));
    }

    #[test]
    fn router_rate_limit_code_keeps_the_existing_bounded_retry() {
        let error = ModelError::Upstream {
            status: 503,
            code: Some("429".into()),
            message: "Rate limit exceeded".into(),
            limit_source: None,
        };
        let deadline = Instant::now() + std::time::Duration::from_secs(2);
        let mut retried = false;
        assert!(!retry_last(&error, 0, 2, &mut retried, deadline));
        assert!(retry_last(&error, 1, 2, &mut retried, deadline));
        assert!(!retry_last(&error, 1, 2, &mut retried, deadline));
        assert!(!retry_last(&error, 1, 2, &mut false, Instant::now()));
    }
}
