//! One streaming OpenRouter chat completion per model attempt. Fallback belongs to the loop.
use super::{
    ChatModel, ChatRequest, ChatResponse, ModelError, UsageCost,
    openai_compat::{self, OpenAiCompat, bearer_headers, endpoint_url, model_timeout},
};
use anyhow::ensure;
use async_trait::async_trait;
use reqwest::{Url, header::HeaderValue};
use serde_json::{Value, json};
use std::time::Duration;
use tokio::sync::mpsc::UnboundedSender;

const DEFAULT_URL: &str = "https://openrouter.ai/api/v1/chat/completions";

// Intentionally no Debug: configuration contains an API key.
pub struct OpenRouterConfig {
    pub api_key: String,
    pub url: String,
    pub first_token_timeout: Duration,
    pub timeout: Duration,
}
impl OpenRouterConfig {
    /// A missing key disables the provider; malformed settings with a key fail startup.
    pub fn from_lookup(get: impl Fn(&str) -> Option<String>) -> anyhow::Result<Option<Self>> {
        let get = |name: &str| {
            get(name)
                .map(|v| v.trim().to_owned())
                .filter(|v| !v.is_empty())
        };
        let Some(api_key) = get("OPENROUTER_API_KEY") else {
            return Ok(None);
        };
        let config = Self {
            api_key,
            url: get("ASSISTANT_OPENROUTER_URL").unwrap_or_else(|| DEFAULT_URL.into()),
            first_token_timeout: model_timeout(&get, "ASSISTANT_FIRST_TOKEN_TIMEOUT_MS", 20_000)?,
            timeout: model_timeout(&get, "ASSISTANT_MODEL_TIMEOUT_MS", 60_000)?,
        };
        config.validate()?;
        Ok(Some(config))
    }
    pub fn from_env() -> anyhow::Result<Option<Self>> {
        Self::from_lookup(|name| std::env::var(name).ok())
    }
    fn validate(&self) -> anyhow::Result<Url> {
        ensure!(
            !self.api_key.trim().is_empty(),
            "OPENROUTER_API_KEY must not be blank"
        );
        ensure!(
            !self.first_token_timeout.is_zero() && !self.timeout.is_zero(),
            "assistant model timeouts must be positive"
        );
        endpoint_url(&self.url, "ASSISTANT_OPENROUTER_URL")
    }
}

pub struct OpenRouterChat {
    http: OpenAiCompat,
}
impl OpenRouterChat {
    pub fn new(config: OpenRouterConfig) -> anyhow::Result<Self> {
        let url = config.validate()?;
        let mut headers = bearer_headers(&config.api_key, "OPENROUTER_API_KEY")?;
        headers.insert("x-title", HeaderValue::from_static("taphoa-mini"));
        headers.insert(
            "http-referer",
            HeaderValue::from_static("https://taphoa-mini.app"),
        );
        let http = OpenAiCompat::new(url, headers, config.first_token_timeout, config.timeout)?;
        Ok(Self { http })
    }

    /// Available for the model-attempt span without exposing the URL or API key.
    pub fn server_address(&self) -> &str {
        self.http.server_address()
    }
}

#[async_trait]
impl ChatModel for OpenRouterChat {
    fn server_address(&self) -> &str {
        OpenRouterChat::server_address(self)
    }

    async fn chat(
        &self,
        request: &ChatRequest,
        deltas: &UnboundedSender<String>,
    ) -> Result<ChatResponse, ModelError> {
        self.http
            .chat(
                &request.model,
                request_body(request),
                deltas,
                usage_cost,
                http_error,
            )
            .await
    }
}

fn request_body(request: &ChatRequest) -> Value {
    let mut body = openai_compat::request_body(request);
    body["temperature"] = json!(0);
    body["provider"] = json!({"sort": "latency"});
    if let Some(effort) = &request.reasoning_effort {
        body["reasoning"] = json!({"effort": effort});
    }
    // OpenRouter usage accounting is automatic in the final SSE chunk (docs checked 2026-10-29).
    // Deprecated usage.include/stream_options.include_usage parameters have no effect.
    body
}
fn usage_cost(usage: &Value) -> Option<UsageCost> {
    let amount = |v: &Value| v.as_f64().filter(|n| n.is_finite() && *n >= 0.0);
    let total_usd = amount(&usage["cost"])?;
    let input = amount(&usage["cost_details"]["upstream_inference_prompt_cost"]);
    let output = amount(&usage["cost_details"]["upstream_inference_completions_cost"]);
    // Upstream costs can differ from the account charge (e.g. BYOK). Never label
    // those as account input/output components unless they reconcile with the total.
    let split = input
        .zip(output)
        .filter(|(i, o)| (i + o - total_usd).abs() <= 1e-10);
    Some(UsageCost {
        input_usd: split.map(|(i, _)| i),
        output_usd: split.map(|(_, o)| o),
        total_usd,
    })
}

fn http_error(status: u16, bytes: &[u8]) -> ModelError {
    let body: Value = serde_json::from_slice(bytes).unwrap_or(Value::Null);
    let error = &body["error"];
    let message = error["message"]
        .as_str()
        .unwrap_or("model HTTP request failed")
        .to_owned();
    let details = error.to_string().to_ascii_lowercase();
    if status == 429
        && ["per-day", "per day", "free-models-per-day"]
            .iter()
            .any(|needle| details.contains(needle))
    {
        ModelError::DailyQuota { message }
    } else {
        openai_compat::http_status_error(status, message)
    }
}

#[cfg(test)]
mod tests {
    use super::super::{
        ChatMessage, ToolCall, ToolSpec, Usage,
        openai_compat::test_support::{Mock, canned, mock},
    };
    use super::*;
    use std::time::Instant;
    use tokio::sync::mpsc;

    fn config(vars: &[(&str, &str)]) -> anyhow::Result<Option<OpenRouterConfig>> {
        OpenRouterConfig::from_lookup(|name| {
            vars.iter()
                .find(|(key, _)| *key == name)
                .map(|(_, value)| (*value).into())
        })
    }
    fn client(mock: &Mock, first: u64, total: u64) -> OpenRouterChat {
        OpenRouterChat::new(OpenRouterConfig {
            api_key: "test-key".into(),
            url: mock.url.clone(),
            first_token_timeout: Duration::from_millis(first),
            timeout: Duration::from_millis(total),
        })
        .unwrap()
    }
    fn request() -> ChatRequest {
        ChatRequest {
            model: "test/model:free".into(),
            messages: vec![ChatMessage::system("rules"), ChatMessage::user("hello")],
            tools: vec![],
            max_tokens: 123,
            reasoning_effort: None,
            tool_choice: None,
        }
    }
    fn event(value: Value) -> String {
        format!("data: {value}\r\n\r\n")
    }
    fn delta(value: Value, finish: Value) -> String {
        event(
            json!({"model":"served/model:free", "choices":[{"delta":value,"finish_reason":finish}]}),
        )
    }
    fn text() -> String {
        delta(json!({"content":"Chào"}), json!(null))
    }
    fn end() -> String {
        delta(json!({}), json!("stop")) + "data: [DONE]\r\n\r\n"
    }
    async fn run(mock: &Mock) -> (Result<ChatResponse, ModelError>, Vec<String>) {
        let (tx, mut rx) = mpsc::unbounded_channel();
        let result = client(mock, 5000, 10000).chat(&request(), &tx).await;
        let mut deltas = vec![];
        while let Ok(delta) = rx.try_recv() {
            deltas.push(delta);
        }
        (result, deltas)
    }
    #[tokio::test]
    async fn text_comments_split_lines_and_usage() {
        let usage = event(
            json!({"id":"gen-stream-1","model":"served/model:free", "choices":[{"delta":{"content":""},"finish_reason":"stop"}],"usage":{"prompt_tokens":11,"completion_tokens":7}}),
        );
        let body = format!(
            ": OPENROUTER PROCESSING\r\n\r\n{}{}{}data: [DONE]\r\n\r\n",
            text(),
            delta(json!({"content":"!"}), json!("stop")),
            usage
        );
        // One byte per body frame also splits the UTF-8 content and CRLF boundaries.
        let chunks = body.bytes().map(|byte| (0, vec![byte])).collect();
        let mock = mock(200, chunks, 0).await;
        let (response, deltas) = run(&mock).await;
        let response = response.unwrap();
        assert_eq!(deltas, ["Chào", "!"]);
        assert_eq!(response.content, "Chào!");
        assert_eq!(response.model, "served/model:free");
        assert_eq!(response.generation_id.as_deref(), Some("gen-stream-1"));
        assert_eq!(response.finish_reason, "stop");
        assert_eq!(
            response.usage,
            Usage {
                input_tokens: 11,
                output_tokens: 7,
                ..Usage::default()
            }
        );
        assert_eq!(response.http_status, 200);
        assert!(response.time_to_first_token.is_some());
        assert!(response.tool_calls.is_empty());
    }

    #[tokio::test]
    async fn paid_stream_retains_actual_cost_components_and_total() {
        let body = text()
            + &event(json!({"choices":[{"delta":{},"finish_reason":"stop"}],
            "usage":{"prompt_tokens":20,"completion_tokens":8,"cost":0.000006,
            "cost_details":{"upstream_inference_prompt_cost":0.000002,"upstream_inference_completions_cost":0.000004}}}))
            + "data: [DONE]\n\n";
        let response = run(&canned(200, body).await).await.0.unwrap();
        assert_eq!(
            response.usage.cost,
            Some(UsageCost {
                input_usd: Some(0.000002),
                output_usd: Some(0.000004),
                total_usd: 0.000006
            })
        );
    }

    #[test]
    fn accounting_missing_invalid_or_different_upstream_is_not_fabricated() {
        for value in [json!({}), json!({"cost":-1}), json!({"cost":"0.1"})] {
            assert!(usage_cost(&value).is_none());
        }
        for details in [
            json!({}),
            json!({"upstream_inference_prompt_cost":1,"upstream_inference_completions_cost":2}),
        ] {
            let cost = usage_cost(&json!({"cost":0.1,"cost_details":details})).unwrap();
            assert_eq!(cost.total_usd, 0.1);
            assert!(cost.input_usd.is_none() && cost.output_usd.is_none());
        }
        assert_eq!(usage_cost(&json!({"cost":0,"cost_details":{"upstream_inference_prompt_cost":0,"upstream_inference_completions_cost":0}})).unwrap().input_usd,Some(0.0));
    }

    #[tokio::test]
    async fn parallel_tool_calls_assemble_interleaved_fragments() {
        let body = delta(
            json!({"tool_calls":[{"index":1,"id":"b","function":{"name":"second","arguments":""}},{"index":0,"id":"a","function":{"name":"first","arguments":"{\"x\":"}}]}),
            json!(null),
        ) + &delta(
            json!({"tool_calls":[{"index":0,"function":{"arguments":"42}"}},{"index":1,"function":{"arguments":""}}]}),
            json!("tool_calls"),
        ) + "data: [DONE]\n\n";
        let mock = canned(200, body).await;
        let (response, deltas) = run(&mock).await;
        let response = response.unwrap();
        assert!(deltas.is_empty());
        assert_eq!(
            response.tool_calls,
            [
                ToolCall {
                    id: "a".into(),
                    name: "first".into(),
                    arguments: "{\"x\":42}".into()
                },
                ToolCall {
                    id: "b".into(),
                    name: "second".into(),
                    arguments: "{}".into()
                }
            ]
        );
        assert_eq!(response.finish_reason, "tool_calls");
        assert!(response.time_to_first_token.is_some());
    }

    #[tokio::test]
    async fn repeated_tool_ids_and_names_are_not_duplicated() {
        let body = delta(
            json!({"tool_calls":[{"index":0,"id":"call_a","function":{"name":"search_products","arguments":"{\"query\":"}}]}),
            json!(null),
        ) + &delta(
            json!({"tool_calls":[{"index":0,"id":"call_a","function":{"name":"search_products","arguments":"\"rice\"}"}}]}),
            json!("tool_calls"),
        ) + "data: [DONE]\n\n";
        let mock = canned(200, body).await;
        let response = run(&mock).await.0.unwrap();
        assert_eq!(
            response.tool_calls,
            [ToolCall {
                id: "call_a".into(),
                name: "search_products".into(),
                arguments: "{\"query\":\"rice\"}".into(),
            }]
        );
    }

    #[tokio::test]
    async fn missing_tool_id_is_generated_from_index() {
        let body = delta(
            json!({"tool_calls":[{"index":7,"function":{"name":"search_","arguments":"{"}}]}),
            json!(null),
        ) + &delta(
            json!({"tool_calls":[{"index":7,"function":{"name":"products","arguments":"}"}}]}),
            json!("tool_calls"),
        ) + "data: [DONE]\n\n";
        let mock = canned(200, body).await;
        let response = run(&mock).await.0.unwrap();
        assert_eq!(
            response.tool_calls,
            [ToolCall {
                id: "call_7".into(),
                name: "search_products".into(),
                arguments: "{}".into(),
            }]
        );

        // An omitted id must not hide a missing name or malformed arguments.
        for function in [
            json!({"arguments":"{}"}),
            json!({"name":"search_products","arguments":"{invalid"}),
        ] {
            let mock = canned(
                200,
                delta(
                    json!({"tool_calls":[{"index":7,"function":function}]}),
                    json!("tool_calls"),
                ) + "data: [DONE]\n\n",
            )
            .await;
            assert!(matches!(
                run(&mock).await.0,
                Err(ModelError::InvalidToolCall { .. })
            ));
        }
    }

    #[tokio::test]
    async fn tool_choice_is_omitted_without_tools() {
        let mut mock = canned(200, end()).await;
        run(&mock).await.0.unwrap();
        let (_, body) = mock.requests.recv().await.unwrap();
        assert!(body.get("tools").is_none());
        assert!(body.get("tool_choice").is_none());
    }

    #[tokio::test]
    async fn request_body_and_headers_use_openai_format() {
        let mut mock = canned(200, text() + &end()).await;
        let mut req = request();
        req.tools.push(ToolSpec {
            name: "lookup".into(),
            description: "Lookup".into(),
            parameters: json!({"type":"object"}),
        });
        req.messages.push(ChatMessage::assistant(
            None,
            vec![ToolCall {
                id: "a".into(),
                name: "lookup".into(),
                arguments: "{}".into(),
            }],
        ));
        req.messages.push(ChatMessage::tool("a", "{\"ok\":true}"));
        req.reasoning_effort = Some("low".into());
        let (tx, _rx) = mpsc::unbounded_channel();
        client(&mock, 1000, 3000).chat(&req, &tx).await.unwrap();
        let (headers, body) = mock.requests.recv().await.unwrap();
        assert_eq!(headers["authorization"], "Bearer test-key");
        assert_eq!(headers["x-title"], "taphoa-mini");
        assert_eq!(headers["http-referer"], "https://taphoa-mini.app");
        assert_eq!(headers["content-type"], "application/json");
        assert_eq!(
            body,
            json!({"model":"test/model:free","messages":[{"role":"system","content":"rules"},{"role":"user","content":"hello"},{"role":"assistant","content":null,"tool_calls":[{"id":"a","type":"function","function":{"name":"lookup","arguments":"{}"}}]},{"role":"tool","tool_call_id":"a","content":"{\"ok\":true}"}],"tools":[{"type":"function","function":{"name":"lookup","description":"Lookup","parameters":{"type":"object"}}}],"tool_choice":"auto","stream":true,"max_tokens":123,"temperature":0,"provider":{"sort":"latency"},"reasoning":{"effort":"low"}})
        );
    }
    #[tokio::test]
    async fn empty_tools_and_reasoning_are_omitted() {
        let mut mock = canned(200, end()).await;
        let response = run(&mock).await.0.unwrap();
        assert_eq!(response.time_to_first_token, None);
        let (_, body) = mock.requests.recv().await.unwrap();
        assert!(body.get("tools").is_none());
        assert!(body.get("reasoning").is_none());
        assert!(body.get("usage").is_none());
    }
    #[tokio::test]
    async fn gated_model_403_is_retryable() {
        let mock = canned(
            403,
            json!({"error":{"message":"only available on agentic harnesses"}}).to_string(),
        )
        .await;
        let error = run(&mock).await.0.unwrap_err();
        assert!(matches!(error, ModelError::Unavailable { status: 403, .. }));
        assert!(error.retryable());
    }
    #[tokio::test]
    async fn missing_model_404_is_retryable() {
        let mock = canned(
            404,
            json!({"error":{"message":"model delisted"}}).to_string(),
        )
        .await;
        let error = run(&mock).await.0.unwrap_err();
        assert!(matches!(error, ModelError::Unavailable { status: 404, .. }));
        assert!(error.retryable());
    }
    #[tokio::test]
    async fn http_status_mapping_and_daily_quota() {
        for (status, error, expected) in [
            (429, json!({"message":"Rate limit exceeded"}), "rate"),
            (
                429,
                json!({"message":"FREE-MODELS-PER-DAY limit reached"}),
                "daily",
            ),
            (
                429,
                json!({"message":"Free requests PER DAY exceeded"}),
                "daily",
            ),
            (
                429,
                json!({"message":"Limited","metadata":{"limit":"PER-DAY"}}),
                "daily",
            ),
            (
                403,
                json!({"message":"only available on agentic harnesses"}),
                "unavailable",
            ),
            (404, json!({"message":"model delisted"}), "unavailable"),
            (502, json!({"message":"bad gateway"}), "unavailable"),
            (503, json!({"message":"unavailable"}), "unavailable"),
            (408, json!({"message":"timeout"}), "unavailable"),
            (400, json!({"message":"bad request"}), "other"),
            (401, json!({"message":"unauthorized"}), "other"),
            (402, json!({"message":"credits"}), "other"),
        ] {
            let mut mock = canned(status, json!({"error":error}).to_string()).await;
            let error = run(&mock).await.0.unwrap_err();
            mock.requests.try_recv().unwrap();
            assert!(mock.requests.try_recv().is_err());
            assert_eq!(error.http_status(), Some(status));
            assert_eq!(
                error.retryable(),
                matches!(expected, "rate" | "unavailable")
            );
            assert!(
                matches!(
                    (&error, expected),
                    (ModelError::RateLimited { .. }, "rate")
                        | (ModelError::DailyQuota { .. }, "daily")
                        | (ModelError::Unavailable { .. }, "unavailable")
                        | (ModelError::Other { .. }, "other")
                ),
                "{error:?}"
            );
        }
    }
    #[tokio::test]
    async fn midstream_error_before_and_after_text() {
        for prefix in [String::new(), text()] {
            let sent = !prefix.is_empty();
            let error = event(
                json!({"error":{"code":502,"message":"upstream failed"},"choices":[{"finish_reason":"error"}]}),
            );
            let mock = canned(200, prefix + &error + "data: [DONE]\n\n").await;
            let (error, deltas) = run(&mock).await;
            assert!(matches!(error,Err(ModelError::StreamFailed{text_sent,..}) if text_sent==sent));
            assert_eq!(!deltas.is_empty(), sent);
        }
    }
    #[tokio::test]
    async fn invalid_tool_json_is_rejected() {
        let body = delta(
            json!({"tool_calls":[{"index":0,"id":"a","function":{"name":"lookup","arguments":"{oops"}}]}),
            json!("tool_calls"),
        ) + "data: [DONE]\n\n";
        let mock = canned(200, body).await;
        assert!(matches!(
            run(&mock).await.0,
            Err(ModelError::InvalidToolCall { .. })
        ));
    }
    #[tokio::test]
    async fn missing_done_or_finish_reason_is_stream_failure() {
        for body in [
            text() + &delta(json!({}), json!("stop")),
            text() + "data: [DONE]\n\n",
            String::new(),
        ] {
            let mock = canned(200, body).await;
            assert!(matches!(
                run(&mock).await.0,
                Err(ModelError::StreamFailed { .. })
            ));
        }
    }
    #[tokio::test]
    async fn malformed_sse_preserves_text_sent() {
        let mock = canned(200, text() + "data: {invalid}\n\n").await;
        assert!(matches!(
            run(&mock).await.0,
            Err(ModelError::StreamFailed {
                text_sent: true,
                ..
            })
        ));
    }
    #[tokio::test]
    async fn first_token_timeout_includes_wait_for_headers() {
        let mock = mock(200, vec![(0, end().into_bytes())], 300).await;
        let (tx, _rx) = mpsc::unbounded_channel();
        assert_eq!(
            client(&mock, 30, 1000).chat(&request(), &tx).await,
            Err(ModelError::Timeout)
        );
    }
    #[tokio::test]
    async fn heartbeat_does_not_reset_first_token_timeout() {
        let mock = mock(
            200,
            vec![
                (0, b": PROCESSING\n\n".to_vec()),
                (300, (text() + &end()).into_bytes()),
            ],
            0,
        )
        .await;
        let (tx, _rx) = mpsc::unbounded_channel();
        assert_eq!(
            client(&mock, 30, 1000).chat(&request(), &tx).await,
            Err(ModelError::Timeout)
        );
    }
    #[tokio::test]
    async fn first_token_timing_ignores_heartbeats() {
        let mock = mock(
            200,
            vec![
                (0, b": PROCESSING\n\n".to_vec()),
                (60, (text() + &end()).into_bytes()),
            ],
            0,
        )
        .await;
        let response = run(&mock).await.0.unwrap();
        assert!(response.time_to_first_token.unwrap() >= Duration::from_millis(60));
    }
    #[tokio::test]
    async fn whole_request_timeout_applies_after_first_delta() {
        let mock = mock(
            200,
            vec![(0, text().into_bytes()), (300, end().into_bytes())],
            0,
        )
        .await;
        let (tx, mut rx) = mpsc::unbounded_channel();
        let start = Instant::now();
        assert_eq!(
            client(&mock, 1000, 40).chat(&request(), &tx).await,
            Err(ModelError::Timeout)
        );
        assert_eq!(rx.try_recv().unwrap(), "Chào");
        assert!(start.elapsed() < Duration::from_millis(250));
    }
    #[tokio::test]
    async fn redirects_are_not_followed_or_retried() {
        let mut mock = canned(302, end()).await;
        assert!(matches!(
            run(&mock).await.0,
            Err(ModelError::Other {
                status: Some(302),
                ..
            })
        ));
        mock.requests.try_recv().unwrap();
        assert!(mock.requests.try_recv().is_err());
    }
    #[test]
    fn config_key_required_and_defaults() {
        assert!(config(&[]).unwrap().is_none());
        assert!(config(&[("OPENROUTER_API_KEY", " ")]).unwrap().is_none());
        let c = config(&[("OPENROUTER_API_KEY", "test")]).unwrap().unwrap();
        assert_eq!(c.url, "https://openrouter.ai/api/v1/chat/completions");
        assert_eq!(c.first_token_timeout, Duration::from_secs(20));
        assert_eq!(c.timeout, Duration::from_secs(60));
    }
    #[test]
    fn config_url_and_timeouts_are_validated() {
        for url in [
            "bad",
            "ftp://example.com/chat",
            "https://user:secret@example.com/chat",
            "https://example.com/chat#fragment",
        ] {
            assert!(
                config(&[
                    ("OPENROUTER_API_KEY", "test"),
                    ("ASSISTANT_OPENROUTER_URL", url)
                ])
                .is_err(),
                "{url}"
            );
        }
        for name in [
            "ASSISTANT_FIRST_TOKEN_TIMEOUT_MS",
            "ASSISTANT_MODEL_TIMEOUT_MS",
        ] {
            for value in ["0", "-1", "bad"] {
                assert!(config(&[("OPENROUTER_API_KEY", "test"), (name, value)]).is_err());
            }
        }
        let c = config(&[
            ("OPENROUTER_API_KEY", "test"),
            ("ASSISTANT_OPENROUTER_URL", "http://127.0.0.1:1234/chat"),
            ("ASSISTANT_FIRST_TOKEN_TIMEOUT_MS", "12"),
            ("ASSISTANT_MODEL_TIMEOUT_MS", "34"),
        ])
        .unwrap()
        .unwrap();
        assert_eq!(c.first_token_timeout, Duration::from_millis(12));
        assert_eq!(c.timeout, Duration::from_millis(34));
        assert_eq!(c.url, "http://127.0.0.1:1234/chat");
    }
}
