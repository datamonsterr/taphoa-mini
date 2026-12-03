//! HTTP transport and streaming parser for OpenAI-compatible chat completions.
use super::{ChatRequest, ChatResponse, ModelError, ToolCall, Usage, UsageCost};
use anyhow::{Context, ensure};
use reqwest::{
    Url,
    header::{AUTHORIZATION, CONTENT_TYPE, HeaderMap, HeaderValue},
};
use serde_json::{Value, json};
use std::{collections::BTreeMap, time::Duration};
use tokio::{
    sync::mpsc::UnboundedSender,
    time::{Instant, timeout, timeout_at},
};

const MAX_EVENT_BYTES: usize = 1024 * 1024;

pub(super) fn model_timeout(
    get: &impl Fn(&str) -> Option<String>,
    name: &str,
    default: u64,
) -> anyhow::Result<Duration> {
    let ms = get(name)
        .map_or(Ok(default), |value| value.parse::<u64>())
        .ok()
        .filter(|ms| *ms > 0)
        .with_context(|| format!("{name} must be a positive integer"))?;
    Ok(Duration::from_millis(ms))
}

pub(super) fn endpoint_url(endpoint: &str, name: &str) -> anyhow::Result<Url> {
    let url = Url::parse(endpoint)
        .ok()
        .with_context(|| format!("{name} must be an HTTP(S) URL"))?;
    ensure!(
        matches!(url.scheme(), "http" | "https")
            && url.host_str().is_some()
            && url.username().is_empty()
            && url.password().is_none()
            && url.fragment().is_none(),
        "{name} must be an HTTP(S) URL without credentials or a fragment"
    );
    Ok(url)
}

pub(super) fn bearer_headers(api_key: &str, name: &str) -> anyhow::Result<HeaderMap> {
    let mut authorization = HeaderValue::from_str(&format!("Bearer {api_key}"))
        .ok()
        .with_context(|| format!("{name} is not a valid header value"))?;
    authorization.set_sensitive(true);
    let mut headers = HeaderMap::new();
    headers.insert(AUTHORIZATION, authorization);
    headers.insert(CONTENT_TYPE, HeaderValue::from_static("application/json"));
    Ok(headers)
}

pub(super) struct OpenAiCompat {
    client: reqwest::Client,
    url: Url,
    first_token_timeout: Duration,
    timeout: Duration,
}

impl OpenAiCompat {
    pub(super) fn new(
        url: Url,
        headers: HeaderMap,
        first_token_timeout: Duration,
        timeout: Duration,
    ) -> anyhow::Result<Self> {
        let _ = rustls::crypto::ring::default_provider().install_default();
        let mut builder = reqwest::Client::builder()
            .default_headers(headers)
            .redirect(reqwest::redirect::Policy::none())
            .retry(reqwest::retry::never())
            .timeout(timeout);
        if url.scheme() == "http" {
            builder = builder.no_proxy();
        }
        let client = builder
            .build()
            .ok()
            .context("could not build assistant HTTP client")?;
        Ok(Self {
            client,
            url,
            first_token_timeout,
            timeout,
        })
    }

    pub(super) fn server_address(&self) -> &str {
        self.url.host_str().unwrap_or_default()
    }

    pub(super) async fn chat(
        &self,
        model: &str,
        body: Value,
        deltas: &UnboundedSender<String>,
        usage_cost: fn(&Value) -> Option<UsageCost>,
        http_error: impl FnOnce(u16, &[u8]) -> ModelError + Send,
    ) -> Result<ChatResponse, ModelError> {
        timeout(
            self.timeout,
            self.complete(model, body, deltas, usage_cost, http_error),
        )
        .await
        .map_err(|_| ModelError::Timeout)?
    }

    async fn complete(
        &self,
        model: &str,
        body: Value,
        deltas: &UnboundedSender<String>,
        usage_cost: fn(&Value) -> Option<UsageCost>,
        http_error: impl FnOnce(u16, &[u8]) -> ModelError + Send,
    ) -> Result<ChatResponse, ModelError> {
        let started = Instant::now();
        let first_deadline = started + self.first_token_timeout;
        let mut response = timeout_at(
            first_deadline,
            self.client.post(self.url.clone()).json(&body).send(),
        )
        .await
        .map_err(|_| ModelError::Timeout)?
        .map_err(|error| transport(error, false))?;
        let status = response.status().as_u16();
        if !response.status().is_success() {
            let mut bytes = Vec::new();
            while let Some(chunk) = response
                .chunk()
                .await
                .map_err(|error| transport(error, false))?
            {
                if bytes.len().saturating_add(chunk.len()) > MAX_EVENT_BYTES {
                    break;
                }
                bytes.extend_from_slice(&chunk);
            }
            return Err(http_error(status, &bytes));
        }
        let mut parsed = Completion::new(model.to_owned(), status);
        let mut sse = SseBuffer::default();
        loop {
            let chunk = if parsed.response.time_to_first_token.is_none() {
                timeout_at(first_deadline, response.chunk())
                    .await
                    .map_err(|_| ModelError::Timeout)?
            } else {
                response.chunk().await
            }
            .map_err(|error| transport(error, parsed.text_sent))?;
            let Some(chunk) = chunk else {
                return Err(parsed.failed("stream ended before [DONE]"));
            };
            for byte in chunk {
                if let Some(event) = sse.push(byte).map_err(|message| parsed.failed(message))?
                    && parsed.event(&event, deltas, started, usage_cost)?
                {
                    return parsed.finish();
                }
            }
        }
    }
}

pub(super) fn request_body(request: &ChatRequest) -> Value {
    let messages: Vec<_> = request
        .messages
        .iter()
        .map(|message| {
            let mut value = json!({"role": message.role, "content": message.content});
            if !message.tool_calls.is_empty() {
                let calls: Vec<_> = message
                    .tool_calls
                    .iter()
                    .map(|call| {
                        json!({
                            "id": call.id,
                            "type": "function",
                            "function": {"name": call.name, "arguments": call.arguments},
                        })
                    })
                    .collect();
                value["tool_calls"] = json!(calls);
            }
            if let Some(id) = &message.tool_call_id {
                value["tool_call_id"] = json!(id);
            }
            value
        })
        .collect();
    let mut body = json!({
        "model": request.model,
        "messages": messages,
        "stream": true,
        "max_tokens": request.max_tokens,
    });
    if !request.tools.is_empty() {
        let tools: Vec<_> = request
            .tools
            .iter()
            .map(|tool| {
                json!({
                    "type": "function",
                    "function": {
                        "name": tool.name,
                        "description": tool.description,
                        "parameters": tool.parameters,
                    },
                })
            })
            .collect();
        body["tools"] = json!(tools);
        body["tool_choice"] = json!(request.tool_choice.as_deref().unwrap_or("auto"));
    }
    body
}

fn transport(error: reqwest::Error, text_sent: bool) -> ModelError {
    if error.is_timeout() {
        ModelError::Timeout
    } else {
        ModelError::StreamFailed {
            message: "model transport failed".into(),
            text_sent,
        }
    }
}

pub(super) fn http_status_error(status: u16, message: String) -> ModelError {
    match status {
        429 => ModelError::RateLimited { status, message },
        403 | 404 | 408 | 500..=599 => ModelError::Unavailable { status, message },
        _ => ModelError::Other {
            status: Some(status),
            message,
        },
    }
}

/// Buffer bytes until complete lines, so split UTF-8 codepoints and CRLF are safe. Each SSE
/// event may have multiple data fields; comments and unknown fields do not contribute data.
#[derive(Default)]
struct SseBuffer {
    line: Vec<u8>,
    data: String,
}
impl SseBuffer {
    fn push(&mut self, byte: u8) -> Result<Option<String>, &'static str> {
        if self.line.len() + self.data.len() >= MAX_EVENT_BYTES {
            return Err("SSE event too large");
        }
        if byte != b'\n' {
            self.line.push(byte);
            return Ok(None);
        }
        let line = std::mem::take(&mut self.line);
        let line = std::str::from_utf8(&line).map_err(|_| "invalid SSE encoding")?;
        let line = line.strip_suffix('\r').unwrap_or(line);
        if line.is_empty() {
            if self.data.is_empty() {
                return Ok(None);
            }
            self.data.pop(); // Last data field's newline is not part of the payload.
            return Ok(Some(std::mem::take(&mut self.data)));
        }
        if let Some(data) = line.strip_prefix("data:") {
            self.data.push_str(data.strip_prefix(' ').unwrap_or(data));
            self.data.push('\n');
        }
        Ok(None)
    }
}
struct Completion {
    response: ChatResponse,
    calls: BTreeMap<u64, ToolCall>,
    text_sent: bool,
}
impl Completion {
    fn new(model: String, http_status: u16) -> Self {
        Self {
            response: ChatResponse {
                model,
                content: String::new(),
                tool_calls: vec![],
                finish_reason: String::new(),
                usage: Usage::default(),
                http_status,
                time_to_first_token: None,
                generation_id: None,
            },
            calls: BTreeMap::new(),
            text_sent: false,
        }
    }
    fn failed(&self, message: &str) -> ModelError {
        ModelError::StreamFailed {
            message: message.into(),
            text_sent: self.text_sent,
        }
    }
    fn event(
        &mut self,
        data: &str,
        deltas: &UnboundedSender<String>,
        started: Instant,
        usage_cost: fn(&Value) -> Option<UsageCost>,
    ) -> Result<bool, ModelError> {
        if data == "[DONE]" {
            return Ok(true);
        }
        let value: Value =
            serde_json::from_str(data).map_err(|_| self.failed("invalid stream JSON"))?;
        if self.response.generation_id.is_none()
            && let Some(id) = value["id"].as_str().map(str::trim)
            && !id.is_empty()
            && id.len() <= 128
        {
            self.response.generation_id = Some(id.to_owned());
        }
        let choice = &value["choices"][0];
        if value.get("error").is_some_and(|error| !error.is_null())
            || matches!(
                choice["finish_reason"].as_str(),
                Some("error" | "network_error")
            )
        {
            return Err(self.failed("provider failed during streaming"));
        }
        if let Some(model) = value["model"].as_str() {
            self.response.model = model.to_owned();
        }
        if let Some(usage) = value.get("usage").filter(|usage| !usage.is_null()) {
            self.response.usage = Usage {
                input_tokens: usage["prompt_tokens"]
                    .as_u64()
                    .and_then(|n| n.try_into().ok())
                    .unwrap_or_default(),
                output_tokens: usage["completion_tokens"]
                    .as_u64()
                    .and_then(|n| n.try_into().ok())
                    .unwrap_or_default(),
                cost: usage_cost(usage),
            };
        }
        if let Some(reason) = choice["finish_reason"].as_str() {
            self.response.finish_reason = reason.to_owned();
        }
        let delta = &choice["delta"];
        if let Some(text) = delta["content"].as_str().filter(|text| !text.is_empty()) {
            self.response
                .time_to_first_token
                .get_or_insert_with(|| started.elapsed());
            self.response.content.push_str(text);
            self.text_sent |= deltas.send(text.to_owned()).is_ok();
        }
        if let Some(calls) = delta["tool_calls"]
            .as_array()
            .filter(|calls| !calls.is_empty())
        {
            self.response
                .time_to_first_token
                .get_or_insert_with(|| started.elapsed());
            for fragment in calls {
                let index =
                    fragment["index"]
                        .as_u64()
                        .ok_or_else(|| ModelError::InvalidToolCall {
                            message: "tool call has no index".into(),
                        })?;
                let call = self.calls.entry(index).or_insert_with(|| ToolCall {
                    id: String::new(),
                    name: String::new(),
                    arguments: String::new(),
                });
                if let Some(id) = fragment["id"].as_str()
                    && call.id.is_empty()
                {
                    call.id.push_str(id);
                }
                if let Some(name) = fragment["function"]["name"].as_str()
                    && call.name != name
                {
                    call.name.push_str(name);
                }
                if let Some(arguments) = fragment["function"]["arguments"].as_str() {
                    call.arguments.push_str(arguments);
                }
            }
        }
        Ok(false)
    }
    fn finish(mut self) -> Result<ChatResponse, ModelError> {
        if self.response.finish_reason.is_empty() {
            return Err(self.failed("stream has no finish reason"));
        }
        for (index, mut call) in self.calls {
            if call.id.is_empty() {
                call.id = format!("call_{index}");
            }
            if call.arguments.is_empty() {
                call.arguments = "{}".into();
            }
            if call.name.is_empty() || serde_json::from_str::<Value>(&call.arguments).is_err() {
                return Err(ModelError::InvalidToolCall {
                    message: "incomplete tool call or invalid arguments JSON".into(),
                });
            }
            self.response.tool_calls.push(call);
        }
        Ok(self.response)
    }
}

#[cfg(test)]
pub(super) mod test_support {
    use super::Duration;
    use axum::{
        Json, Router,
        body::{Body, Bytes},
        http::{HeaderMap, Response, StatusCode},
        routing::post,
    };
    use futures_util::{StreamExt, stream};
    use serde_json::Value;
    use std::convert::Infallible;
    use tokio::{sync::mpsc, task::JoinHandle};

    pub(in super::super) struct Mock {
        pub url: String,
        pub requests: mpsc::UnboundedReceiver<(HeaderMap, Value)>,
        task: JoinHandle<()>,
    }
    impl Drop for Mock {
        fn drop(&mut self) {
            self.task.abort();
        }
    }
    pub(in super::super) async fn mock(
        status: u16,
        chunks: Vec<(u64, Vec<u8>)>,
        header_delay: u64,
    ) -> Mock {
        let (tx, requests) = mpsc::unbounded_channel();
        let router = Router::new().route(
            "/chat",
            post(move |headers: HeaderMap, Json(body): Json<Value>| {
                let chunks = chunks.clone();
                let tx = tx.clone();
                async move {
                    tx.send((headers, body)).unwrap();
                    tokio::time::sleep(Duration::from_millis(header_delay)).await;
                    let body =
                        Body::from_stream(stream::iter(chunks).then(|(delay, bytes)| async move {
                            tokio::time::sleep(Duration::from_millis(delay)).await;
                            Ok::<_, Infallible>(Bytes::from(bytes))
                        }));
                    let mut response = Response::builder();
                    if matches!(status, 302 | 307) {
                        response = response.header("location", "/chat");
                    }
                    response
                        .status(StatusCode::from_u16(status).unwrap())
                        .header("content-type", "text/event-stream")
                        .body(body)
                        .unwrap()
                }
            }),
        );
        let listener = tokio::net::TcpListener::bind("127.0.0.1:0").await.unwrap();
        let url = format!("http://{}/chat", listener.local_addr().unwrap());
        let task = tokio::spawn(async move {
            axum::serve(listener, router).await.unwrap();
        });
        Mock {
            url,
            requests,
            task,
        }
    }
    pub(in super::super) async fn canned(status: u16, body: String) -> Mock {
        mock(status, vec![(0, body.into_bytes())], 0).await
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn sse_buffer_preserves_multiline_data_and_split_unicode() {
        let mut buffer = SseBuffer::default();
        let mut events = vec![];
        for byte in b": comment\r\nevent: ignored\r\ndata: {\r\ndata: \"text\": \"Ch"
            .iter()
            .copied()
            .chain("ào\"}\r\n\r\n".bytes())
        {
            if let Some(event) = buffer.push(byte).unwrap() {
                events.push(event);
            }
        }
        assert_eq!(events, ["{\n\"text\": \"Chào\"}"]);
    }

    #[tokio::test]
    async fn http_loopback_client_connects_directly_without_proxy() {
        let done = "data: {\"choices\":[{\"finish_reason\":\"stop\"}]}\n\ndata: [DONE]\n\n";
        let mut mock = test_support::canned(200, done.into()).await;
        let url = endpoint_url(&mock.url, "ASSISTANT_ZAI_URL").unwrap();
        assert_eq!(url.scheme(), "http");
        let client = OpenAiCompat::new(
            url,
            bearer_headers("fixture-key", "ZAI_API_KEY").unwrap(),
            Duration::from_secs(1),
            Duration::from_secs(3),
        )
        .unwrap();
        let (tx, _rx) = tokio::sync::mpsc::unbounded_channel();
        let response = client
            .chat(
                "glm-5.3-flash",
                json!({"model": "glm-5.3-flash", "stream": true, "messages": []}),
                &tx,
                |_| None,
                |status, _| ModelError::Other {
                    status: Some(status),
                    message: "unexpected error".into(),
                },
            )
            .await
            .unwrap();
        assert_eq!(response.http_status, 200);
        let (headers, _body) = mock.requests.try_recv().unwrap();
        assert_eq!(headers["authorization"], "Bearer fixture-key");
    }
}
