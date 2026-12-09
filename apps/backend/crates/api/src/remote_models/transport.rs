use super::RemoteModels;
use super::circuit::{CALL_DEADLINE, CallError, FailureReason};
use crate::ApiError;
use serde::Serialize;
use serde::de::DeserializeOwned;
use std::time::{Duration, Instant};
use taphoa_recognition::wire;
use taphoa_recognition::wire::*;

const HEALTH_TIMEOUT: Duration = Duration::from_secs(2);

/// Plaintext is safe only on loopback or an explicitly encrypted outer transport.
pub(crate) fn validate_url(url: &str, allow_plaintext: bool) -> anyhow::Result<reqwest::Url> {
    let parsed = reqwest::Url::parse(url)?;
    anyhow::ensure!(
        matches!(parsed.scheme(), "http" | "https")
            && parsed.host().is_some()
            && parsed.username().is_empty()
            && parsed.password().is_none()
            && parsed.query().is_none()
            && parsed.fragment().is_none(),
        "INFERENCE_URL must be an HTTP(S) URL without credentials, query or fragment"
    );
    let host = parsed
        .host_str()
        .unwrap_or("")
        .trim_start_matches('[')
        .trim_end_matches(']');
    let loopback = host.trim_end_matches('.').eq_ignore_ascii_case("localhost")
        || host.parse::<std::net::IpAddr>().is_ok_and(|ip| match ip {
            std::net::IpAddr::V4(ip) => ip.is_loopback(),
            std::net::IpAddr::V6(ip) => {
                ip.is_loopback() || ip.to_ipv4_mapped().is_some_and(|ip| ip.is_loopback())
            }
        });
    anyhow::ensure!(
        parsed.scheme() == "https" || loopback || allow_plaintext,
        "INFERENCE_URL requires https:// for non-loopback hosts; INFERENCE_ALLOW_PLAINTEXT=1 is only for a transport that is already encrypted, such as a private WireGuard network"
    );
    Ok(parsed)
}

pub fn api_error(error: RemoteError) -> ApiError {
    let status = axum::http::StatusCode::from_u16(error.status)
        .unwrap_or(axum::http::StatusCode::BAD_GATEWAY);
    let error = ApiError::new(
        status,
        if status.is_client_error() {
            "validation_failed"
        } else {
            "unavailable"
        },
        error.message,
    );
    if status == axum::http::StatusCode::SERVICE_UNAVAILABLE {
        error.with_retry_after(1)
    } else {
        error
    }
}
/// The worker accepts at most 64 crops per `/v1/embed-crops` request. Keep the request body
/// at or below 4 MiB (the wire limit is 10 MiB): 64 crops at the default side of 112, 27 at
/// the maximum side of 224. The worker runs one inference at a time and queues three
/// requests, so sending chunks in parallel would only occupy its queue; fewer, larger
/// requests save network round trips instead.
const MAX_CROPS_PER_REQUEST: usize = 64;
const CROP_REQUEST_BUDGET: usize = 4 * 1024 * 1024;
pub(super) fn crops_per_request(side: u32) -> usize {
    let crop_bytes = (side as usize).pow(2) * 3 + 16;
    (CROP_REQUEST_BUDGET / crop_bytes).clamp(1, MAX_CROPS_PER_REQUEST)
}

pub(super) fn transport_crops(
    crops: &[image::RgbImage],
    side: u32,
    fill: Option<[u8; 3]>,
) -> CropsRequest {
    // Remote u8 letterboxing before worker normalization can slightly differ from local float preprocessing.
    CropsRequest {
        crops: crops
            .iter()
            .map(|crop| {
                let pixels = match fill {
                    Some(fill) => {
                        taphoa_recognition::crop::letterbox_with_fill(crop, side, fill).into_raw()
                    }
                    None => taphoa_recognition::crop::resize_for_embedding(crop, side)
                        .as_raw()
                        .clone(),
                };
                RgbCrop {
                    width: side,
                    height: side,
                    pixels,
                }
            })
            .collect(),
    }
}

impl RemoteModels {
    pub(super) fn client_builder() -> reqwest::ClientBuilder {
        reqwest::Client::builder()
            .connect_timeout(Duration::from_secs(3))
            .http1_only()
            .pool_idle_timeout(Duration::from_secs(90))
            .pool_max_idle_per_host(1)
            .tcp_keepalive(Duration::from_secs(30))
            .timeout(Duration::from_secs(10))
            .redirect(reqwest::redirect::Policy::none())
    }

    async fn response<T: DeserializeOwned>(
        &self,
        response: Result<reqwest::Response, reqwest::Error>,
        content_type: &str,
    ) -> Result<T, CallError> {
        let mut response =
            response.map_err(|e| CallError::Unavailable(FailureReason::transport(&e).reason))?;
        let status = response.status();
        if status == reqwest::StatusCode::NOT_IMPLEMENTED {
            return Err(CallError::Client(RemoteError {
                status: status.as_u16(),
                message: "inference operation unsupported by worker".into(),
            }));
        }
        if status.is_server_error() {
            return Err(CallError::HttpStatus(status.as_u16()));
        }
        if status.is_client_error() {
            // Do not copy worker text or request/credential material to logs/errors.
            if status == reqwest::StatusCode::GONE {
                let mut bytes = Vec::new();
                while let Ok(Some(chunk)) = response.chunk().await {
                    if bytes.len() + chunk.len() > 4096 {
                        break;
                    }
                    bytes.extend_from_slice(&chunk);
                }
                if wire::decode::<ErrorResponse>(&bytes).is_ok_and(|e| e.code == "unknown_encoding")
                {
                    return Err(CallError::UnknownEncoding);
                }
            }
            return Err(CallError::Client(RemoteError {
                status: status.as_u16(),
                message: "inference worker rejected the request".into(),
            }));
        }
        if !status.is_success() {
            return Err(CallError::HttpStatus(status.as_u16()));
        }
        if response
            .headers()
            .get(reqwest::header::CONTENT_TYPE)
            .and_then(|v| v.to_str().ok())
            != Some(content_type)
        {
            return Err(CallError::Unavailable("worker_protocol"));
        }
        let mut bytes = Vec::new();
        while let Some(chunk) = response
            .chunk()
            .await
            .map_err(|e| CallError::Unavailable(FailureReason::transport(&e).reason))?
        {
            if bytes.len() + chunk.len() > BODY_LIMIT {
                return Err(CallError::Unavailable("worker_response_limit"));
            }
            bytes.extend_from_slice(&chunk);
        }
        wire::decode(&bytes).map_err(|_| CallError::Unavailable("worker_protocol"))
    }
    pub(super) fn request<T: Serialize, R: DeserializeOwned>(
        &self,
        operation: &str,
        request: &T,
    ) -> Result<R, CallError> {
        let body = wire::encode(request).map_err(|_| RemoteError {
            status: 413,
            message: "inference request exceeds 10 MiB".into(),
        })?;
        let remaining = CALL_DEADLINE
            .get()
            .map_or(Duration::from_secs(10), |deadline| {
                deadline.saturating_duration_since(Instant::now())
            });
        if remaining.is_zero() {
            return Err(CallError::Unavailable("worker_timeout"));
        }
        let started = Instant::now();
        let result = self.runtime.block_on(async {
            self.response(
                self.client
                    .post(format!("{}/v1/{operation}", self.url))
                    .timeout(remaining)
                    .bearer_auth(&self.token)
                    .header(reqwest::header::CONTENT_TYPE, CONTENT_TYPE)
                    .body(body)
                    .send()
                    .await,
                CONTENT_TYPE,
            )
            .await
        });
        Self::log_call(operation, started, &result);
        result
    }

    pub(super) async fn request_v2<T: Serialize, R: DeserializeOwned>(
        &self,
        operation: &str,
        payload: Option<&T>,
    ) -> Result<R, RemoteError> {
        let url = format!("{}/v2/{operation}", self.url);
        let request = if let Some(payload) = payload {
            let body = wire::encode(payload).map_err(|_| RemoteError {
                status: 413,
                message: "inference request exceeds 10 MiB".into(),
            })?;
            self.client
                .post(url)
                .header(reqwest::header::CONTENT_TYPE, CONTENT_TYPE_V2)
                .body(body)
        } else {
            self.client.get(url)
        };
        let request = if operation == "finetune-store" {
            request.timeout(Duration::from_millis(FINETUNE_TIMEOUT_MS))
        } else {
            request
        };
        let started = Instant::now();
        let result = self
            .response(
                request.bearer_auth(&self.token).send().await,
                CONTENT_TYPE_V2,
            )
            .await;
        Self::log_call(operation, started, &result);
        result.map_err(|error| match error {
            CallError::Client(error) => error,
            CallError::HttpStatus(status) => RemoteError {
                status,
                message: "inference worker returned an error".into(),
            },
            CallError::Unavailable("worker_timeout") => RemoteError {
                status: 504,
                message: "inference worker timed out".into(),
            },
            CallError::Unavailable("worker_protocol" | "worker_response_limit")
            | CallError::UnknownEncoding => Self::v2_protocol_error(),
            CallError::Unavailable(_) => RemoteError {
                status: 503,
                message: "inference worker unavailable".into(),
            },
        })
    }
    fn log_call<T>(operation: &str, started: Instant, result: &Result<T, CallError>) {
        let (outcome, status) = match result {
            Ok(_) => ("success", None),
            Err(CallError::Unavailable(reason)) => (*reason, None),
            Err(CallError::HttpStatus(status)) => ("worker_http_status", Some(*status)),
            Err(CallError::Client(error)) => ("worker_client_error", Some(error.status)),
            Err(CallError::UnknownEncoding) => ("unknown_encoding", Some(410)),
        };
        tracing::debug!(
            operation,
            duration_ms = started.elapsed().as_millis() as u64,
            outcome,
            status,
            "inference remote call"
        );
    }

    pub(super) async fn probe_health(&self) -> Result<(), FailureReason> {
        let started = Instant::now();
        let result = async {
            let response = self
                .client
                .get(format!("{}/healthz", self.url))
                .bearer_auth(&self.token)
                .timeout(HEALTH_TIMEOUT)
                .send()
                .await
                .map_err(|e| FailureReason::transport(&e))?;
            self.health_response(response).await
        }
        .await;
        let logged = result.map_err(|failure| match failure.status {
            Some(status) => CallError::HttpStatus(status),
            None => CallError::Unavailable(failure.reason),
        });
        Self::log_call("health", started, &logged);
        result
    }
    async fn health_response(&self, mut response: reqwest::Response) -> Result<(), FailureReason> {
        if !response.status().is_success() {
            return Err(FailureReason::http(response.status().as_u16()));
        }
        if response.content_length().is_some_and(|n| n > 4096) {
            return Err(FailureReason::new("worker_response_limit"));
        }
        let mut bytes = Vec::new();
        while let Some(chunk) = response
            .chunk()
            .await
            .map_err(|e| FailureReason::transport(&e))?
        {
            if chunk.len() > 4096 - bytes.len() {
                return Err(FailureReason::new("worker_response_limit"));
            }
            bytes.extend_from_slice(&chunk);
        }
        #[derive(serde::Deserialize)]
        #[serde(deny_unknown_fields)]
        struct EdgeHealth {
            state: String,
        }
        let edge_configured = self.edge_detector.is_some() || self.edge_embedder;
        // A stopped container can cold-start on the next inference request.
        let edge_state = edge_configured
            && serde_json::from_slice::<EdgeHealth>(&bytes).is_ok_and(|health| {
                matches!(health.state.as_str(), "running" | "healthy" | "stopped")
            });
        let legacy_ready = serde_json::from_slice::<Health>(&bytes).is_ok_and(|h| {
            h.status == "ready"
                && (["sam", "dinov2", "ocr"]
                    .iter()
                    .all(|f| h.loaded.iter().any(|x| x == f))
                    || edge_configured && h.loaded.iter().any(|x| x == "edge"))
        });
        if edge_state || legacy_ready {
            Ok(())
        } else {
            Err(FailureReason::new("worker_not_ready"))
        }
    }
}
