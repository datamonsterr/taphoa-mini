//! Direct Google Gemini client for voice (`VOICE_MODEL_PROVIDER=gemini`, docs checked 2026-12-09):
//! `POST {base}/v1beta/models/{model}:generateContent` with the key in `x-goog-api-key`, an
//! `inlineData` audio part and `generationConfig.responseMimeType=application/json` with
//! `responseJsonSchema`. Transcription uses the same endpoint, so this mode makes no
//! OpenRouter calls. The Gemini API has no per-request zero-data-retention switch, so
//! `VOICE_REQUIRE_ZDR` is refused in this mode (see `config.rs`).
use super::model::{
    AudioClip, MAX_RESPONSE_BYTES, MAX_TOKENS, ModelUsage, Parsed, SYSTEM_PROMPT, Transcribed,
    VoiceModel, VoiceParse, language_note, strip_fences, voice_parse_schema,
};
use crate::assistant::{Language, model::ModelError};
use anyhow::Context;
use async_trait::async_trait;
use base64::{Engine, engine::general_purpose::STANDARD};
use reqwest::header::{CONTENT_TYPE, HeaderMap, HeaderName, HeaderValue};
use serde_json::{Value, json};
use std::{fmt, time::Duration};

pub const DEFAULT_BASE_URL: &str = "https://generativelanguage.googleapis.com";
/// Gemini defaults differ from the OpenRouter slugs: the Gemini API closed
/// `gemini-2.5-flash-lite` to new keys, so direct mode uses 3.5 flash-lite instead.
pub const DEFAULT_MODELS: &str = "gemini-3.1-flash-lite,gemini-3.5-flash-lite";
pub const DEFAULT_PARSE_MODELS: &str = "gemini-3.5-flash-lite,gemini-3.1-flash-lite";
pub const DEFAULT_STT_MODEL: &str = "gemini-3.5-flash-lite";

/// Gemini model id from a configured slug: `google/gemini-2.5-flash-lite` and
/// `gemini-2.5-flash-lite` both give `gemini-2.5-flash-lite`. `None` when the id is not a plain
/// model name (the id is placed in the request path).
pub fn normalize_model(slug: &str) -> Option<String> {
    let id = slug.trim().strip_prefix("google/").unwrap_or(slug.trim());
    (!id.is_empty()
        && id.len() <= 100
        && id
            .bytes()
            .all(|b| b.is_ascii_alphanumeric() || matches!(b, b'.' | b'-' | b'_')))
    .then(|| id.to_owned())
}

#[derive(Clone, PartialEq, Eq)]
pub struct GeminiConfig {
    pub api_key: String,
}
impl fmt::Debug for GeminiConfig {
    fn fmt(&self, f: &mut fmt::Formatter<'_>) -> fmt::Result {
        f.debug_struct("GeminiConfig").finish_non_exhaustive()
    }
}
impl GeminiConfig {
    pub fn from_lookup(get: impl Fn(&str) -> Option<String>) -> anyhow::Result<Self> {
        let api_key = get("GEMINI_API_KEY")
            .map(|v| v.trim().to_owned())
            .filter(|v| !v.is_empty())
            .context("VOICE_MODEL_PROVIDER=gemini requires GEMINI_API_KEY")?;
        Ok(Self { api_key })
    }
    pub fn from_env() -> anyhow::Result<Self> {
        Self::from_lookup(|name| std::env::var(name).ok())
    }
}

fn mime_type(format: &str) -> &'static str {
    match format {
        "wav" => "audio/wav",
        "ogg" => "audio/ogg",
        _ => "audio/m4a",
    }
}

fn generation_config(schema: Value) -> Value {
    json!({
        "temperature": 0,
        "maxOutputTokens": MAX_TOKENS,
        "responseMimeType": "application/json",
        "responseJsonSchema": schema,
    })
}

fn request(system: &str, parts: Vec<Value>, schema: Value) -> Value {
    json!({
        "systemInstruction": {"parts": [{"text": system}]},
        "contents": [{"role": "user", "parts": parts}],
        "generationConfig": generation_config(schema),
    })
}

/// Request body for the audio-native call: catalog hint text, then the inline audio.
pub fn audio_request_body(clip: &AudioClip, hint: &str, language: Language) -> Value {
    request(
        SYSTEM_PROMPT,
        vec![
            json!({"text": format!("{}\n{hint}", language_note(language))}),
            json!({"inlineData": {"mimeType": mime_type(clip.format), "data": STANDARD.encode(&clip.bytes)}}),
        ],
        voice_parse_schema(),
    )
}

/// Request body for the text-only parse after transcription.
pub fn text_request_body(transcript: &str, hint: &str, language: Language) -> Value {
    request(
        SYSTEM_PROMPT,
        vec![
            json!({"text": format!("{}\n{hint}", language_note(language))}),
            json!({"text": format!("Lời nói đã chép: {}", json!(transcript))}),
        ],
        voice_parse_schema(),
    )
}

const TRANSCRIBE_PROMPT: &str = "Chép lại đúng lời nói trong đoạn âm thanh, không thêm bớt, không dịch. \
Chỉ trả về JSON đúng schema, trường transcript là lời nói. \
Khi chỉ có im lặng hoặc tiếng ồn, không có lời nói: transcript rỗng.";

/// Request body for transcription only (the STT fallback).
pub fn transcribe_request_body(clip: &AudioClip, language: Language) -> Value {
    request(
        TRANSCRIBE_PROMPT,
        vec![
            json!({"text": language_note(language)}),
            json!({"inlineData": {"mimeType": mime_type(clip.format), "data": STANDARD.encode(&clip.bytes)}}),
        ],
        json!({
            "type": "object",
            "additionalProperties": false,
            "required": ["transcript"],
            "properties": {"transcript": {"type": "string"}},
        }),
    )
}

fn usage_of(body: &Value) -> ModelUsage {
    let usage = &body["usageMetadata"];
    let n = |key: &str| {
        usage[key]
            .as_u64()
            .and_then(|n| u32::try_from(n).ok())
            .unwrap_or_default()
    };
    ModelUsage {
        input_tokens: n("promptTokenCount"),
        output_tokens: n("candidatesTokenCount").saturating_add(n("thoughtsTokenCount")),
        // Gemini does not report a cost.
        cost_usd: None,
    }
}

fn response_id(body: &Value) -> Option<String> {
    body["responseId"]
        .as_str()
        .map(str::trim)
        .filter(|id| !id.is_empty() && id.len() <= 128)
        .map(str::to_owned)
}

/// Text of the first candidate (thought parts excluded), or the reason there is none.
fn candidate_text(status: u16, body: &Value) -> Result<(String, Option<String>), ModelError> {
    if body.get("error").is_some_and(|e| !e.is_null()) {
        return Err(http_error(status, body));
    }
    let other = |message: String| ModelError::Other {
        status: Some(status),
        message,
    };
    let candidate = &body["candidates"][0];
    let finish = candidate["finishReason"]
        .as_str()
        .filter(|r| r.len() <= 64 && r.bytes().all(|b| b.is_ascii_uppercase() || b == b'_'))
        .map(str::to_ascii_lowercase);
    let text: String = candidate["content"]["parts"]
        .as_array()
        .into_iter()
        .flatten()
        .filter(|part| part["thought"] != true)
        .filter_map(|part| part["text"].as_str())
        .collect();
    if text.is_empty() {
        let reason = body["promptFeedback"]["blockReason"]
            .as_str()
            .filter(|r| r.len() <= 64 && r.bytes().all(|b| b.is_ascii_uppercase() || b == b'_'));
        return Err(other(match reason {
            Some(reason) => format!("prompt blocked: {reason}"),
            None => "model returned no content".into(),
        }));
    }
    Ok((text, finish))
}

pub fn parse_generate_response(
    requested: &str,
    status: u16,
    body: &Value,
) -> Result<Parsed, ModelError> {
    let (text, finish_reason) = candidate_text(status, body)?;
    let parse: VoiceParse =
        serde_json::from_str(strip_fences(&text)).map_err(|_| ModelError::Other {
            status: Some(status),
            message: "model returned invalid VoiceParse JSON".into(),
        })?;
    Ok(Parsed {
        model: body["modelVersion"]
            .as_str()
            .unwrap_or(requested)
            .to_owned(),
        parse,
        usage: usage_of(body),
        finish_reason,
        http_status: status,
        generation_id: response_id(body),
    })
}

pub fn parse_transcribe_response(
    requested: &str,
    status: u16,
    body: &Value,
) -> Result<Transcribed, ModelError> {
    let (text, _) = candidate_text(status, body)?;
    let value: Value = serde_json::from_str(strip_fences(&text)).unwrap_or(Value::Null);
    let transcript = value["transcript"]
        .as_str()
        .ok_or_else(|| ModelError::Other {
            status: Some(status),
            message: "transcription had no text".into(),
        })?;
    Ok(Transcribed {
        model: body["modelVersion"]
            .as_str()
            .unwrap_or(requested)
            .to_owned(),
        text: transcript.trim().to_owned(),
        usage: usage_of(body),
        generation_id: response_id(body),
    })
}

/// Same rule as the OpenRouter path: keep only a recognised operational prefix of the upstream
/// message (Gemini messages can echo request fields, project numbers or the key), truncated.
const MAX_ERROR_MESSAGE_CHARS: usize = 256;
fn safe_error_message(body: &Value) -> String {
    use std::sync::LazyLock;
    static SAFE_PREFIX: LazyLock<regex::Regex> = LazyLock::new(|| {
        regex::Regex::new(concat!(
            r"(?i)^(?:Resource has been exhausted|Quota exceeded|You exceeded your current quota",
            r"|The model is overloaded|The service is currently unavailable|Service unavailable",
            r"|Internal error encountered|Deadline expired|Rate limit(?:ed| exceeded)?",
            r"|API key (?:not valid|expired)|Invalid API key|Method doesn't allow unregistered callers",
            r"|User location is not supported|Request contains an invalid argument",
            r"|models/[A-Za-z0-9._-]+ is not found|Billing is not enabled)"
        ))
        .expect("static operational message rule")
    });
    let base = body["error"]["message"]
        .as_str()
        .and_then(|message| SAFE_PREFIX.find(message))
        .map(|matched| {
            matched
                .as_str()
                .chars()
                .take(MAX_ERROR_MESSAGE_CHARS)
                .collect::<String>()
        })
        .unwrap_or_else(|| "upstream message redacted (unrecognized diagnostic)".into());
    // `error.status` is a gRPC enum name such as RESOURCE_EXHAUSTED.
    match body["error"]["status"]
        .as_str()
        .filter(|s| s.len() <= 40 && s.bytes().all(|b| b.is_ascii_uppercase() || b == b'_'))
    {
        Some(status) => format!("{base} [{status}]"),
        None => base,
    }
}

fn http_error(status: u16, body: &Value) -> ModelError {
    let code = match &body["error"]["code"] {
        Value::Number(n) => n.as_u64().filter(|n| *n <= 999).map(|n| n.to_string()),
        _ => None,
    };
    ModelError::Upstream {
        status,
        code,
        message: safe_error_message(body),
        limit_source: None,
    }
}

// Intentionally no Debug: holds an API key.
pub struct GeminiVoice {
    client: reqwest::Client,
    base: String,
    host: String,
}
impl GeminiVoice {
    pub fn new(config: GeminiConfig, base_url: &str, timeout: Duration) -> anyhow::Result<Self> {
        let url = reqwest::Url::parse(base_url).context("Gemini URL must be HTTP(S)")?;
        anyhow::ensure!(
            matches!(url.scheme(), "http" | "https")
                && url.host_str().is_some()
                && url.username().is_empty(),
            "Gemini URL must be an HTTP(S) URL without credentials"
        );
        let mut key = HeaderValue::from_str(&config.api_key)
            .context("GEMINI_API_KEY is not a valid header value")?;
        key.set_sensitive(true);
        let mut headers = HeaderMap::new();
        headers.insert(HeaderName::from_static("x-goog-api-key"), key);
        headers.insert(CONTENT_TYPE, HeaderValue::from_static("application/json"));
        let _ = rustls::crypto::ring::default_provider().install_default();
        let client = reqwest::Client::builder()
            .default_headers(headers)
            .redirect(reqwest::redirect::Policy::none())
            .retry(reqwest::retry::never())
            .timeout(timeout)
            .build()
            .context("could not build voice HTTP client")?;
        Ok(Self {
            client,
            base: base_url.trim_end_matches('/').to_owned(),
            host: url.host_str().unwrap_or_default().to_owned(),
        })
    }
    async fn generate(&self, model: &str, body: &Value) -> Result<(u16, Value), ModelError> {
        let id = normalize_model(model).ok_or_else(|| ModelError::Other {
            status: None,
            message: "invalid Gemini model id".into(),
        })?;
        let url = format!("{}/v1beta/models/{id}:generateContent", self.base);
        let transport = |status: u16| {
            move |e: reqwest::Error| {
                if e.is_timeout() {
                    ModelError::Timeout
                } else {
                    ModelError::Unavailable {
                        status,
                        message: "model transport failed".into(),
                    }
                }
            }
        };
        let mut response = self
            .client
            .post(url)
            .json(body)
            .send()
            .await
            .map_err(transport(0))?;
        let status = response.status().as_u16();
        let too_large = || ModelError::Other {
            status: Some(status),
            message: "model response too large".into(),
        };
        if response
            .content_length()
            .is_some_and(|n| n > MAX_RESPONSE_BYTES as u64)
        {
            return Err(too_large());
        }
        let mut bytes = Vec::new();
        while let Some(chunk) = response.chunk().await.map_err(transport(status))? {
            if bytes.len() + chunk.len() > MAX_RESPONSE_BYTES {
                return Err(too_large());
            }
            bytes.extend_from_slice(&chunk);
        }
        let value: Value = serde_json::from_slice(&bytes).unwrap_or(Value::Null);
        if !(200..300).contains(&status) {
            return Err(http_error(status, &value));
        }
        Ok((status, value))
    }
}

#[async_trait]
impl VoiceModel for GeminiVoice {
    fn server_address(&self) -> &str {
        &self.host
    }
    fn provider_name(&self) -> &'static str {
        "gemini"
    }
    async fn parse_audio(
        &self,
        model: &str,
        clip: &AudioClip,
        hint: &str,
        language: Language,
    ) -> Result<Parsed, ModelError> {
        let (status, value) = self
            .generate(model, &audio_request_body(clip, hint, language))
            .await?;
        parse_generate_response(model, status, &value)
    }
    async fn transcribe(
        &self,
        model: &str,
        clip: &AudioClip,
        language: Language,
    ) -> Result<Transcribed, ModelError> {
        let (status, value) = self
            .generate(model, &transcribe_request_body(clip, language))
            .await?;
        parse_transcribe_response(model, status, &value)
    }
    async fn parse_text(
        &self,
        model: &str,
        transcript: &str,
        hint: &str,
        language: Language,
    ) -> Result<Parsed, ModelError> {
        let (status, value) = self
            .generate(model, &text_request_body(transcript, hint, language))
            .await?;
        parse_generate_response(model, status, &value)
    }
}

#[cfg(test)]
mod tests {
    use super::*;
    use axum::{Json, Router, extract::State, http::HeaderMap as AxumHeaders, http::Uri};
    use std::sync::{Arc, Mutex};

    fn clip() -> AudioClip {
        AudioClip {
            bytes: vec![1, 2, 3, 4],
            format: "m4a",
        }
    }

    fn parse_json() -> String {
        json!({"transcript":"hai gói hảo hảo","language":"vi","intent":"sale",
            "lines":[{"spoken":"hảo hảo","query":"hảo hảo","quantity":2,"unit":"gói","unit_price":null,"price_spoken":null}],
            "payment_method":"cash","customer_name":null,"confidence":0.9})
        .to_string()
    }

    fn ok_body(text: &str) -> Value {
        json!({"candidates":[{"content":{"role":"model","parts":[{"text":"hmm","thought":true},{"text":text}]},"finishReason":"STOP"}],
            "usageMetadata":{"promptTokenCount":320,"candidatesTokenCount":50,"thoughtsTokenCount":10,"totalTokenCount":380},
            "modelVersion":"gemini-2.5-flash-lite","responseId":"resp-1"})
    }

    #[test]
    fn normalizes_model_ids() {
        assert_eq!(
            normalize_model("google/gemini-3.1-flash-lite").as_deref(),
            Some("gemini-3.1-flash-lite")
        );
        assert_eq!(
            normalize_model(" gemini-2.5-flash-lite ").as_deref(),
            Some("gemini-2.5-flash-lite")
        );
        for bad in [
            "",
            "openai/whisper",
            "a b",
            "x/../y",
            "m?key=1",
            "m:generate",
        ] {
            assert_eq!(normalize_model(bad), None, "{bad}");
        }
    }

    #[test]
    fn config_requires_key_and_redacts() {
        assert!(GeminiConfig::from_lookup(|_| None).is_err());
        assert!(GeminiConfig::from_lookup(|_| Some("  ".into())).is_err());
        let c = GeminiConfig::from_lookup(|n| (n == "GEMINI_API_KEY").then(|| " k-secret ".into()))
            .unwrap();
        assert_eq!(c.api_key, "k-secret");
        assert!(!format!("{c:?}").contains("k-secret"));
    }

    #[test]
    fn audio_body_has_inline_audio_schema_and_system_instruction() {
        let body = audio_request_body(&clip(), "{\"catalog\":[]}", Language::Vi);
        assert_eq!(body["systemInstruction"]["parts"][0]["text"], SYSTEM_PROMPT);
        let parts = &body["contents"][0]["parts"];
        assert_eq!(body["contents"][0]["role"], "user");
        assert!(parts[0]["text"].as_str().unwrap().contains("catalog"));
        assert_eq!(parts[1]["inlineData"]["mimeType"], "audio/m4a");
        assert_eq!(
            parts[1]["inlineData"]["data"],
            STANDARD.encode([1u8, 2, 3, 4])
        );
        let config = &body["generationConfig"];
        assert_eq!(config["responseMimeType"], "application/json");
        assert_eq!(config["responseJsonSchema"], voice_parse_schema());
        assert_eq!(config["maxOutputTokens"], 4000);
        assert_eq!(config["temperature"], 0);
        let wav = AudioClip {
            bytes: vec![],
            format: "wav",
        };
        assert_eq!(
            audio_request_body(&wav, "{}", Language::En)["contents"][0]["parts"][1]["inlineData"]["mimeType"],
            "audio/wav"
        );
    }

    #[test]
    fn text_and_transcribe_bodies() {
        let text = text_request_body("hai chai nước mắm", "{}", Language::Vi);
        assert!(!text.to_string().contains("inlineData"));
        assert!(
            text["contents"][0]["parts"][1]["text"]
                .as_str()
                .unwrap()
                .contains("hai chai nước mắm")
        );
        let stt = transcribe_request_body(&clip(), Language::En);
        assert_eq!(
            stt["contents"][0]["parts"][1]["inlineData"]["mimeType"],
            "audio/m4a"
        );
        assert_eq!(
            stt["generationConfig"]["responseJsonSchema"]["required"][0],
            "transcript"
        );
    }

    #[test]
    fn parses_response_skipping_thoughts() {
        let body = ok_body(&format!("```json\n{}\n```", parse_json()));
        let parsed = parse_generate_response("gemini-x", 200, &body).unwrap();
        assert_eq!(parsed.parse.lines[0].query, "hảo hảo");
        assert_eq!(parsed.model, "gemini-2.5-flash-lite");
        assert_eq!(
            parsed.usage,
            ModelUsage {
                input_tokens: 320,
                output_tokens: 60,
                cost_usd: None
            }
        );
        assert_eq!(parsed.finish_reason.as_deref(), Some("stop"));
        assert_eq!(parsed.generation_id.as_deref(), Some("resp-1"));
        let t = parse_transcribe_response(
            "m",
            200,
            &ok_body(&json!({"transcript":" hai chai "}).to_string()),
        )
        .unwrap();
        assert_eq!(t.text, "hai chai");
    }

    #[test]
    fn bad_bodies_are_errors() {
        assert!(parse_generate_response("m", 200, &ok_body("not json")).is_err());
        assert!(parse_generate_response("m", 200, &json!({"candidates":[]})).is_err());
        let blocked = parse_generate_response(
            "m",
            200,
            &json!({"promptFeedback":{"blockReason":"SAFETY"}}),
        )
        .unwrap_err();
        assert!(
            matches!(&blocked, ModelError::Other { message, .. } if message.contains("SAFETY"))
        );
        assert!(
            parse_transcribe_response("m", 200, &ok_body("{\"nope\":1}")).is_err(),
            "missing transcript"
        );
    }

    #[test]
    fn error_messages_are_redacted_and_statuses_map() {
        use crate::assistant::telemetry::error_info;
        let body = json!({"error":{"code":429,"status":"RESOURCE_EXHAUSTED",
            "message":"Quota exceeded for metric project 123 key AIza-secret user text AUDIO_BASE64"}});
        let error = http_error(429, &body);
        let ModelError::Upstream {
            message,
            code,
            limit_source,
            ..
        } = &error
        else {
            panic!()
        };
        assert_eq!(message, "Quota exceeded [RESOURCE_EXHAUSTED]");
        assert_eq!(code.as_deref(), Some("429"));
        assert_eq!(*limit_source, None);
        assert_eq!(error_info(&error).0, "rate_limited");
        assert!(error.is_rate_limited() && error.retryable());
        for text in [
            "AIza-secret",
            "user text AUDIO_BASE64",
            "Invalid JSON: user text",
        ] {
            let e = http_error(400, &json!({"error":{"code":400,"message":text}}));
            let ModelError::Upstream { message, .. } = e else {
                panic!()
            };
            assert!(!message.contains("AIza") && !message.contains("user text"));
            assert!(message.chars().count() <= MAX_ERROR_MESSAGE_CHARS + 48);
        }
        assert_eq!(
            error_info(&http_error(503, &Value::Null)).0,
            "provider_error"
        );
        assert!(http_error(503, &Value::Null).retryable());
        assert!(!http_error(400, &Value::Null).retryable());
    }

    type Seen = Arc<Mutex<Vec<(String, Option<String>, Value)>>>;

    async fn serve(status: u16, reply: Value) -> (String, Seen, tokio::task::JoinHandle<()>) {
        use axum::http::StatusCode;
        let listener = tokio::net::TcpListener::bind("127.0.0.1:0").await.unwrap();
        let addr = listener.local_addr().unwrap();
        let seen: Seen = Arc::default();
        let app = Router::new()
            .fallback(
                move |State(seen): State<Seen>,
                      uri: Uri,
                      headers: AxumHeaders,
                      Json(body): Json<Value>| {
                    let reply = reply.clone();
                    async move {
                        let key = headers
                            .get("x-goog-api-key")
                            .map(|v| v.to_str().unwrap().to_owned());
                        seen.lock()
                            .unwrap()
                            .push((uri.path().to_owned(), key, body));
                        (StatusCode::from_u16(status).unwrap(), Json(reply))
                    }
                },
            )
            .with_state(seen.clone());
        let server = tokio::spawn(async move { axum::serve(listener, app).await.unwrap() });
        (format!("http://{addr}"), seen, server)
    }

    fn client(base: &str) -> GeminiVoice {
        GeminiVoice::new(
            GeminiConfig {
                api_key: "test-key".into(),
            },
            base,
            Duration::from_secs(2),
        )
        .unwrap()
    }

    #[tokio::test]
    async fn mock_server_audio_stt_and_text() {
        let (base, seen, server) = serve(200, ok_body(&parse_json())).await;
        let c = client(&base);
        assert_eq!(c.server_address(), "127.0.0.1");
        assert_eq!(c.provider_name(), "gemini");
        let parsed = c
            .parse_audio("google/gemini-3.1-flash-lite", &clip(), "{}", Language::Vi)
            .await
            .unwrap();
        assert_eq!(parsed.parse.intent, super::super::model::Intent::Sale);
        c.parse_text("gemini-2.5-flash-lite", "hai gói", "{}", Language::Vi)
            .await
            .unwrap();
        // The mock reply also carries a `transcript` field, which is all STT reads.
        let t = c
            .transcribe("gemini-2.5-flash-lite", &clip(), Language::Vi)
            .await
            .unwrap();
        assert_eq!(t.text, "hai gói hảo hảo");
        let seen = seen.lock().unwrap();
        assert_eq!(
            seen[0].0,
            "/v1beta/models/gemini-3.1-flash-lite:generateContent"
        );
        assert_eq!(seen[0].1.as_deref(), Some("test-key"));
        assert_eq!(
            seen[0].2["contents"][0]["parts"][1]["inlineData"]["data"],
            STANDARD.encode([1u8, 2, 3, 4])
        );
        assert_eq!(
            seen[1].0,
            "/v1beta/models/gemini-2.5-flash-lite:generateContent"
        );
        server.abort();
    }

    #[tokio::test]
    async fn mock_server_transcribe() {
        let (base, _, server) =
            serve(200, ok_body(&json!({"transcript":"hai chai"}).to_string())).await;
        let t = client(&base)
            .transcribe("gemini-2.5-flash-lite", &clip(), Language::Vi)
            .await
            .unwrap();
        assert_eq!(t.text, "hai chai");
        server.abort();
    }

    #[tokio::test]
    async fn mock_server_errors_keep_status_and_redact() {
        use crate::assistant::telemetry::error_info;
        for (status, category) in [
            (429, "rate_limited"),
            (503, "provider_error"),
            (403, "provider_error"),
        ] {
            let (base, _, server) = serve(
                status,
                json!({"error":{"code":status,"status":"RESOURCE_EXHAUSTED",
                    "message":"Resource has been exhausted (e.g. check quota). secret user text"}}),
            )
            .await;
            let c = client(&base);
            let error = c
                .parse_audio("gemini-x", &clip(), "private hint", Language::Vi)
                .await
                .unwrap_err();
            assert_eq!(error.http_status(), Some(status));
            assert_eq!(error_info(&error).0, category);
            let ModelError::Upstream { message, .. } = &error else {
                panic!("{error:?}")
            };
            assert!(!message.contains("secret user text"));
            assert!(
                c.parse_audio("bad/model", &clip(), "{}", Language::Vi)
                    .await
                    .is_err()
            );
            server.abort();
        }
    }

    #[tokio::test]
    async fn timeout_maps_to_timeout() {
        use tokio::io::AsyncReadExt;
        let listener = tokio::net::TcpListener::bind("127.0.0.1:0").await.unwrap();
        let port = listener.local_addr().unwrap().port();
        tokio::spawn(async move {
            let (mut socket, _) = listener.accept().await.unwrap();
            let mut buffer = vec![0u8; 8192];
            let _ = socket.read(&mut buffer).await;
            tokio::time::sleep(Duration::from_secs(5)).await;
        });
        let c = GeminiVoice::new(
            GeminiConfig {
                api_key: "k".into(),
            },
            &format!("http://127.0.0.1:{port}"),
            Duration::from_millis(200),
        )
        .unwrap();
        let error = c
            .parse_audio("gemini-x", &clip(), "{}", Language::Vi)
            .await
            .unwrap_err();
        assert_eq!(error, ModelError::Timeout);
    }

    #[tokio::test]
    async fn oversized_upstream_bodies_are_refused() {
        let (base, _, server) =
            serve(200, json!({"pad": "x".repeat(MAX_RESPONSE_BYTES + 10)})).await;
        let error = client(&base)
            .parse_audio("gemini-x", &clip(), "{}", Language::Vi)
            .await
            .unwrap_err();
        assert!(
            matches!(&error, ModelError::Other { message, .. } if message.contains("too large"))
        );
        server.abort();
    }
}
