//! One streaming Z.AI chat completion per model attempt.
use super::{
    ChatModel, ChatRequest, ChatResponse, ModelError,
    openai_compat::{self, OpenAiCompat, bearer_headers, endpoint_url, model_timeout},
};
use anyhow::{Context, ensure};
use async_trait::async_trait;
use reqwest::Url;
use serde_json::{Value, json};
use std::{net::IpAddr, time::Duration};
use tokio::sync::mpsc::UnboundedSender;

const DEFAULT_URL: &str = "https://api.z.ai/api/paas/v4/chat/completions";
const KEY_VAR: &str = "ZAI_API_KEY";
const URL_VAR: &str = "ASSISTANT_ZAI_URL";

// Intentionally no Debug: configuration contains an API key.
pub struct ZaiConfig {
    pub api_key: String,
    pub url: String,
    pub first_token_timeout: Duration,
    pub timeout: Duration,
}

impl ZaiConfig {
    pub fn from_lookup(get: impl Fn(&str) -> Option<String>) -> anyhow::Result<Self> {
        let get = |name: &str| {
            get(name)
                .map(|value| value.trim().to_owned())
                .filter(|value| !value.is_empty())
        };
        let config = Self {
            api_key: get(KEY_VAR)
                .context("ZAI_API_KEY is required for ASSISTANT_MODEL_PROVIDER=zai")?,
            url: get(URL_VAR).unwrap_or_else(|| DEFAULT_URL.into()),
            first_token_timeout: model_timeout(&get, "ASSISTANT_FIRST_TOKEN_TIMEOUT_MS", 20_000)?,
            timeout: model_timeout(&get, "ASSISTANT_MODEL_TIMEOUT_MS", 60_000)?,
        };
        config.validate()?;
        Ok(config)
    }

    pub fn from_env() -> anyhow::Result<Self> {
        Self::from_lookup(|name| std::env::var(name).ok())
    }

    fn validate(&self) -> anyhow::Result<Url> {
        ensure!(
            !self.api_key.trim().is_empty(),
            "ZAI_API_KEY must not be blank"
        );
        ensure!(
            !self.first_token_timeout.is_zero() && !self.timeout.is_zero(),
            "assistant model timeouts must be positive"
        );
        let url = endpoint_url(&self.url, URL_VAR)?;
        ensure!(
            url.scheme() == "https" || is_loopback_host(&url),
            "{URL_VAR} must use https:// for non-loopback hosts"
        );
        Ok(url)
    }
}

fn is_loopback_host(url: &Url) -> bool {
    let host = url
        .host_str()
        .unwrap_or("")
        .trim_start_matches('[')
        .trim_end_matches(']');
    host.trim_end_matches('.').eq_ignore_ascii_case("localhost")
        || host.parse::<IpAddr>().is_ok_and(|ip| match ip {
            IpAddr::V4(ip) => ip.is_loopback(),
            IpAddr::V6(ip) => {
                ip.is_loopback() || ip.to_ipv4_mapped().is_some_and(|ip| ip.is_loopback())
            }
        })
}

pub struct ZaiChat {
    http: OpenAiCompat,
    api_key: String,
}

impl ZaiChat {
    pub fn new(config: ZaiConfig) -> anyhow::Result<Self> {
        let url = config.validate()?;
        let headers = bearer_headers(&config.api_key, KEY_VAR)?;
        let http = OpenAiCompat::new(url, headers, config.first_token_timeout, config.timeout)?;
        Ok(Self {
            http,
            api_key: config.api_key,
        })
    }
}

#[async_trait]
impl ChatModel for ZaiChat {
    fn server_address(&self) -> &str {
        self.http.server_address()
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
                |_| None,
                |status, bytes| http_error(status, bytes, &self.api_key),
            )
            .await
    }
}

fn request_body(request: &ChatRequest) -> Value {
    let mut body = openai_compat::request_body(request);
    if !request.tools.is_empty() {
        // Z.AI rejects `tool_choice: "required"` (error 1210); always send "auto".
        body["tool_choice"] = json!("auto");
    }
    if let Some(effort) = &request.reasoning_effort {
        body["thinking"] = json!({"type": "enabled"});
        body["reasoning_effort"] = json!(match effort.as_str() {
            "max" | "xhigh" => "max",
            "high" => "high",
            _ => "low",
        });
    }
    body
}

fn http_error(status: u16, bytes: &[u8], api_key: &str) -> ModelError {
    let body: Value = serde_json::from_slice(bytes).unwrap_or(Value::Null);
    let message = body["error"]["message"]
        .as_str()
        .map(str::trim)
        .filter(|message| !message.is_empty() && !message.contains(api_key))
        .filter(|message| {
            // Keep bounded diagnostics from the error envelope. Discard possible reflected
            // headers, credentials and control characters instead of logging the raw body.
            if message.len() > 256
                || message.contains([':', '='])
                || message.chars().any(char::is_control)
            {
                return false;
            }
            let text = message.to_ascii_lowercase();
            !["authorization", "bearer", "x-api-key", "api_key"]
                .iter()
                .any(|part| text.contains(part))
        })
        .unwrap_or("model HTTP request failed")
        .to_owned();
    openai_compat::http_status_error(status, message)
}

#[cfg(test)]
mod tests {
    use super::super::{
        ChatMessage, ToolCall, ToolSpec, Usage,
        openai_compat::test_support::{Mock, canned, mock},
    };
    use super::*;
    use tokio::sync::mpsc;

    const TEST_KEY: &str = "fixture-key";
    const DONE: &str = "data: {\"choices\":[{\"finish_reason\":\"stop\"}]}\n\ndata: [DONE]\n\n";

    fn config(vars: &[(&str, &str)]) -> anyhow::Result<ZaiConfig> {
        ZaiConfig::from_lookup(|name| {
            vars.iter()
                .find(|(key, _)| *key == name)
                .map(|(_, value)| (*value).into())
        })
    }

    fn client(mock: &Mock, first_ms: u64, total_ms: u64) -> ZaiChat {
        ZaiChat::new(
            config(&[
                ("ZAI_API_KEY", TEST_KEY),
                ("ASSISTANT_ZAI_URL", &mock.url),
                ("ASSISTANT_FIRST_TOKEN_TIMEOUT_MS", &first_ms.to_string()),
                ("ASSISTANT_MODEL_TIMEOUT_MS", &total_ms.to_string()),
            ])
            .unwrap(),
        )
        .unwrap()
    }

    fn request() -> ChatRequest {
        ChatRequest {
            model: "glm-5.3-flash".into(),
            messages: vec![ChatMessage::user("hello")],
            tools: Vec::new(),
            max_tokens: 96,
            reasoning_effort: None,
            tool_choice: None,
        }
    }

    #[test]
    fn config_requires_key_and_validates_url_and_timeouts() {
        for vars in [&[][..], &[("ZAI_API_KEY", "  ")][..]] {
            let error = config(vars).err().unwrap();
            assert!(error.to_string().contains("ZAI_API_KEY"));
        }
        let vars = ("ZAI_API_KEY", TEST_KEY);
        let parsed = config(&[vars]).unwrap();
        assert_eq!(parsed.url, "https://api.z.ai/api/paas/v4/chat/completions");
        assert_eq!(parsed.first_token_timeout, Duration::from_millis(20_000));
        assert_eq!(parsed.timeout, Duration::from_millis(60_000));
        assert_eq!(ZaiChat::new(parsed).unwrap().server_address(), "api.z.ai");

        for url in [
            "not-a-url",
            "ftp://example.com/chat",
            "http://",
            "http://api.z.ai/api/paas/v4/chat/completions",
            "http://example.com/chat",
            "https://example.com/chat#fragment",
            "https://user:credential@example.com/chat",
            "https://user@example.com/chat",
        ] {
            let error = config(&[vars, ("ASSISTANT_ZAI_URL", url)]).err().unwrap();
            assert!(error.to_string().contains("ASSISTANT_ZAI_URL"));
            assert!(!error.to_string().contains(url));
        }
        for url in [
            "https://api.z.ai/api/paas/v4/chat/completions",
            "http://127.0.0.1:1234/chat",
            "http://localhost:1234/chat",
            "http://[::1]:1234/chat",
        ] {
            let parsed = config(&[vars, ("ASSISTANT_ZAI_URL", url)]).unwrap();
            assert_eq!(parsed.url, url);
            assert!(ZaiChat::new(parsed).is_ok(), "{url}");
        }
        for name in [
            "ASSISTANT_FIRST_TOKEN_TIMEOUT_MS",
            "ASSISTANT_MODEL_TIMEOUT_MS",
        ] {
            for value in ["0", "-1", "soon"] {
                let error = config(&[vars, (name, value)]).err().unwrap();
                assert!(error.to_string().contains(name));
            }
        }
        let custom = config(&[
            vars,
            ("ASSISTANT_ZAI_URL", "http://127.0.0.1:1234/chat"),
            ("ASSISTANT_FIRST_TOKEN_TIMEOUT_MS", "12"),
            ("ASSISTANT_MODEL_TIMEOUT_MS", "34"),
        ])
        .unwrap();
        assert_eq!(custom.url, "http://127.0.0.1:1234/chat");
        assert_eq!(custom.first_token_timeout, Duration::from_millis(12));
        assert_eq!(custom.timeout, Duration::from_millis(34));
    }

    #[tokio::test]
    async fn request_uses_only_zai_headers_and_fields() {
        let mut mock = canned(200, DONE.into()).await;
        let client = client(&mock, 1000, 3000);
        assert_eq!(client.server_address(), "127.0.0.1");
        let (tx, _rx) = mpsc::unbounded_channel();
        let mut req = request();
        req.messages.push(ChatMessage::assistant(
            None,
            vec![ToolCall {
                id: "a".into(),
                name: "lookup".into(),
                arguments: "{}".into(),
            }],
        ));
        req.messages.push(ChatMessage::tool("a", "{\"ok\":true}"));
        req.tools.push(ToolSpec {
            name: "lookup".into(),
            description: "Lookup".into(),
            parameters: json!({"type":"object"}),
        });
        req.reasoning_effort = Some("xhigh".into());
        client.chat(&req, &tx).await.unwrap();
        let (headers, body) = mock.requests.try_recv().unwrap();
        assert_eq!(
            headers["authorization"],
            format!("Bearer {TEST_KEY}").as_str()
        );
        assert_eq!(headers["content-type"], "application/json");
        assert!(!headers.contains_key("x-title"));
        assert!(!headers.contains_key("http-referer"));
        assert_eq!(
            body,
            json!({
                "model":"glm-5.3-flash","stream":true,"max_tokens":96,
                "messages":[
                    {"role":"user","content":"hello"},
                    {"role":"assistant","content":null,"tool_calls":[
                        {"id":"a","type":"function","function":{"name":"lookup","arguments":"{}"}}
                    ]},
                    {"role":"tool","content":"{\"ok\":true}","tool_call_id":"a"}
                ],
                "tools":[{"type":"function","function":{
                    "name":"lookup","description":"Lookup","parameters":{"type":"object"}
                }}],
                "tool_choice":"auto","thinking":{"type":"enabled"},"reasoning_effort":"max"
            })
        );

        req.tool_choice = Some("required".into());
        for (effort, expected) in [
            ("max", "max"),
            ("high", "high"),
            ("medium", "low"),
            ("low", "low"),
            ("minimal", "low"),
            ("none", "low"),
        ] {
            req.reasoning_effort = Some(effort.into());
            client.chat(&req, &tx).await.unwrap();
            let (_, body) = mock.requests.try_recv().unwrap();
            assert_eq!(body["thinking"], json!({"type":"enabled"}));
            assert_eq!(body["reasoning_effort"], expected, "{effort}");
            assert_eq!(body["tool_choice"], "auto");
        }

        req.tools.clear();
        req.reasoning_effort = None;
        client.chat(&req, &tx).await.unwrap();
        let (_, body) = mock.requests.try_recv().unwrap();
        for field in ["tools", "tool_choice", "thinking", "reasoning_effort"] {
            assert!(body.get(field).is_none(), "{field}");
        }
    }

    fn event(delta: Value, reason: Value) -> String {
        format!(
            "data: {}\r\n\r\n",
            json!({"choices":[{"delta":delta,"finish_reason":reason}]})
        )
    }

    #[tokio::test]
    async fn streams_text_and_interleaved_tools_without_reasoning_or_cost() {
        let body = event(json!({"reasoning_content":"private"}), Value::Null)
            + &event(
                json!({"content":"Chào","tool_calls":[
                    {"index":1,"id":"b","function":{"name":"second","arguments":"{"}},
                    {"index":0,"id":"a","function":{"name":"first","arguments":"{\"x\":"}}
                ]}),
                Value::Null,
            )
            + &event(
                json!({"content":"!","tool_calls":[
                    {"index":0,"function":{"arguments":"42}"}},
                    {"index":1,"function":{"arguments":"}"}}
                ]}),
                json!("tool_calls"),
            )
            + "data: {\"choices\":[],\"usage\":{\"prompt_tokens\":11,\"completion_tokens\":7,\"cost\":0.5}}\n\n"
            + "data: [DONE]\n\n";
        let mock = canned(200, body).await;
        let (tx, mut rx) = mpsc::unbounded_channel();
        let response = client(&mock, 1000, 3000)
            .chat(&request(), &tx)
            .await
            .unwrap();
        assert_eq!(rx.try_recv().unwrap(), "Chào");
        assert_eq!(rx.try_recv().unwrap(), "!");
        assert!(rx.try_recv().is_err());
        assert_eq!(response.content, "Chào!");
        assert_eq!(response.finish_reason, "tool_calls");
        assert_eq!(
            response.usage,
            Usage {
                input_tokens: 11,
                output_tokens: 7,
                cost: None
            }
        );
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
                },
            ]
        );
        assert!(response.time_to_first_token.is_some());
    }

    #[tokio::test]
    async fn maps_statuses_without_retries_or_redirects() {
        for (status, expected) in [
            (400, "other"),
            (401, "other"),
            (402, "other"),
            (403, "unavailable"),
            (404, "unavailable"),
            (408, "unavailable"),
            (429, "rate"),
            (500, "unavailable"),
            (502, "unavailable"),
            (503, "unavailable"),
            (307, "other"),
        ] {
            let message = if status == 429 {
                "Rate limit exceeded per day"
            } else {
                "Provider error"
            };
            let mut mock = canned(
                status,
                json!({"error":{"code":"1113","message":message}}).to_string(),
            )
            .await;
            let (tx, _rx) = mpsc::unbounded_channel();
            let error = client(&mock, 1000, 3000)
                .chat(&request(), &tx)
                .await
                .unwrap_err();
            assert_eq!(error.http_status(), Some(status));
            assert_eq!(error.retryable(), expected != "other");
            assert!(matches!(
                (&error, expected),
                (ModelError::Other { .. }, "other")
                    | (ModelError::RateLimited { .. }, "rate")
                    | (ModelError::Unavailable { .. }, "unavailable")
            ));
            assert!(error.to_string().ends_with(message));
            mock.requests.try_recv().unwrap();
            assert!(mock.requests.try_recv().is_err());
        }
    }

    #[tokio::test]
    async fn http_errors_never_expose_keys_or_headers() {
        for body in [
            json!({"error":{"message":format!("Invalid key {TEST_KEY}")}}).to_string(),
            json!({"error":{"message":"aUtHoRiZaTiOn: bEaReR other-fixture"}}).to_string(),
            json!({"error":{"message":"Invalid bEaReR other-fixture"}}).to_string(),
            json!({"error":{"message":"Reflected headers\nX-Other: fixture-value"}}).to_string(),
            json!({"error":{"message":"X-Other: fixture-value"}}).to_string(),
            format!("Bearer {TEST_KEY}"),
        ] {
            let mock = canned(401, body).await;
            let (tx, _rx) = mpsc::unbounded_channel();
            let error = client(&mock, 1000, 3000)
                .chat(&request(), &tx)
                .await
                .unwrap_err();
            assert_eq!(
                error,
                ModelError::Other {
                    status: Some(401),
                    message: "model HTTP request failed".into()
                }
            );
        }
    }

    #[tokio::test]
    async fn transport_error_omits_request_context() {
        let listener = tokio::net::TcpListener::bind("127.0.0.1:0").await.unwrap();
        let url = format!(
            "http://{}/chat?test={TEST_KEY}",
            listener.local_addr().unwrap()
        );
        let disconnect = tokio::spawn(async move {
            let (socket, _) = listener.accept().await.unwrap();
            drop(socket);
        });
        let client = ZaiChat::new(
            config(&[("ZAI_API_KEY", TEST_KEY), ("ASSISTANT_ZAI_URL", &url)]).unwrap(),
        )
        .unwrap();
        let (tx, _rx) = mpsc::unbounded_channel();
        let error = client.chat(&request(), &tx).await.unwrap_err();
        disconnect.await.unwrap();
        assert_eq!(
            error,
            ModelError::StreamFailed {
                message: "model transport failed".into(),
                text_sent: false
            }
        );
    }

    #[tokio::test]
    async fn stream_errors_only_count_visible_text_and_discard_error_details() {
        let private = event(json!({"reasoning_content":"private"}), Value::Null);
        let failure = format!(
            "data: {}\n\n",
            json!({"error":{"message":format!("Authorization: Bearer {TEST_KEY}")}})
        );
        for text in [false, true] {
            let mut body = private.clone();
            if text {
                body += &event(json!({"content":"visible"}), Value::Null);
            }
            body += &failure;
            let mock = canned(200, body).await;
            let (tx, mut rx) = mpsc::unbounded_channel();
            let error = client(&mock, 1000, 3000)
                .chat(&request(), &tx)
                .await
                .unwrap_err();
            assert_eq!(
                error,
                ModelError::StreamFailed {
                    message: "provider failed during streaming".into(),
                    text_sent: text
                }
            );
            if text {
                assert_eq!(rx.try_recv().unwrap(), "visible");
            }
            assert!(rx.try_recv().is_err());
        }
    }

    #[tokio::test]
    async fn network_error_finish_reason_fails_stream_and_preserves_text_sent() {
        let private = event(json!({"reasoning_content":"private"}), Value::Null);
        let failure = event(json!({}), json!("network_error"));
        for text in [false, true] {
            let mut body = private.clone();
            if text {
                body += &event(json!({"content":"visible"}), Value::Null);
            }
            body += &failure;
            let mock = canned(200, body).await;
            let (tx, mut rx) = mpsc::unbounded_channel();
            let error = client(&mock, 1000, 3000)
                .chat(&request(), &tx)
                .await
                .unwrap_err();
            assert_eq!(
                error,
                ModelError::StreamFailed {
                    message: "provider failed during streaming".into(),
                    text_sent: text
                }
            );
            if text {
                assert_eq!(rx.try_recv().unwrap(), "visible");
            }
            assert!(rx.try_recv().is_err());
        }
    }

    #[tokio::test]
    async fn first_token_deadline_ignores_reasoning_and_total_deadline_covers_stream() {
        let visible = event(json!({"content":"visible"}), Value::Null);
        let private = event(json!({"reasoning_content":"private"}), Value::Null);
        for (first, total, initial, expected_delta) in [
            (100, 2000, private, None),
            (1000, 150, visible, Some("visible")),
        ] {
            let mock = mock(
                200,
                vec![(0, initial.into_bytes()), (500, DONE.as_bytes().to_vec())],
                0,
            )
            .await;
            let (tx, mut rx) = mpsc::unbounded_channel();
            assert_eq!(
                client(&mock, first, total).chat(&request(), &tx).await,
                Err(ModelError::Timeout)
            );
            assert_eq!(rx.try_recv().ok().as_deref(), expected_delta);
        }
    }
}
