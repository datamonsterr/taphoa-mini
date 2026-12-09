use crate::engine::unpack;
use crate::error::Failure;
use crate::service::{CancelOnDrop, Command, Job, JobInput, Service};
use crate::{DEADLINE, transport};
use axum::body::{Body, Bytes};
use axum::extract::{DefaultBodyLimit, Extension, MatchedPath, Request, State};
use axum::http::{StatusCode, Uri, header};
use axum::middleware::Next;
use axum::response::{IntoResponse, Response};
use axum::routing::{get, post};
use axum::{Router, middleware};
use http_body_util::BodyExt;
use sha2::{Digest, Sha256};
use std::sync::Arc;
use std::sync::atomic::{AtomicU64, Ordering};
use std::time::{Duration, Instant};
use subtle::ConstantTimeEq;
use taphoa_recognition::wire::*;
use taphoa_recognition::work::WorkControl;
use tokio::sync::{OwnedSemaphorePermit, oneshot};

impl Service {
    pub fn router(self) -> Router {
        let mut protected = Router::new();
        for path in [
            "segment",
            "segment-masks",
            "encode",
            "decode-points",
            "embed",
            "embed-crops",
            "detect-text",
            "document-signal",
            "read-lines",
        ] {
            protected = protected.route(&format!("/v1/{path}"), post(infer));
        }
        protected = protected
            .route("/v2/capabilities", get(capabilities))
            .route("/v2/propose-embed", post(infer))
            .route("/v2/embed-views", post(infer))
            .route("/v2/finetune-store", post(infer))
            .fallback(|| async {
                Failure(
                    StatusCode::NOT_FOUND,
                    "not_found",
                    "unknown operation".into(),
                )
            })
            .layer(DefaultBodyLimit::max(BODY_LIMIT))
            .layer(middleware::from_fn_with_state(self.clone(), guard));
        Router::new()
            .route("/healthz", get(health))
            .merge(protected)
            .with_state(self)
            .layer(middleware::from_fn(access_log))
    }
}
async fn access_log(request: Request, next: Next) -> Response {
    let path = request.uri().path();
    if !path.starts_with("/v1/") && !path.starts_with("/v2/") {
        return next.run(request).await;
    }
    let route = request
        .extensions()
        .get::<MatchedPath>()
        .map_or(
            if path.starts_with("/v2/") {
                "/v2/unknown"
            } else {
                "/v1/unknown"
            },
            MatchedPath::as_str,
        )
        .to_owned();
    let started = Instant::now();
    let bytes = Arc::new(AtomicU64::new(0));
    let received = bytes.clone();
    let (parts, body) = request.into_parts();
    let body = Body::new(body.inspect_frame(move |frame| {
        if let Some(data) = frame.data_ref() {
            received.fetch_add(data.len() as u64, Ordering::Relaxed);
        }
    }));
    let response = next.run(Request::from_parts(parts, body)).await;
    tracing::info!(
        route,
        status = response.status().as_u16(),
        bytes_in = bytes.load(Ordering::Relaxed),
        duration_ms = started.elapsed().as_millis() as u64,
        "inference request"
    );
    response
}
async fn guard(State(service): State<Service>, mut request: Request, next: Next) -> Response {
    if !service.alive.load(Ordering::Acquire) {
        return Failure::busy().into_response();
    }
    let token = request
        .headers()
        .get(header::AUTHORIZATION)
        .and_then(|v| v.to_str().ok())
        .and_then(|v| v.strip_prefix("Bearer "))
        .unwrap_or("");
    let hash: [u8; 32] = Sha256::digest(token.as_bytes()).into();
    if !bool::from(hash.ct_eq(&service.token_hash)) {
        return Failure(
            StatusCode::UNAUTHORIZED,
            "unauthorized",
            "invalid credentials".into(),
        )
        .into_response();
    }
    if request.uri().path() == "/v2/capabilities"
        && matches!(
            *request.method(),
            axum::http::Method::GET | axum::http::Method::HEAD
        )
    {
        return next.run(request).await;
    }
    let permit = match service.slots.clone().try_acquire_owned() {
        Ok(p) => Arc::new(p),
        Err(_) => return Failure::busy().into_response(),
    };
    let content_type = if request.uri().path().starts_with("/v2/") {
        CONTENT_TYPE_V2
    } else {
        CONTENT_TYPE
    };
    if request
        .headers()
        .get(header::CONTENT_TYPE)
        .and_then(|v| v.to_str().ok())
        != Some(content_type)
    {
        return Failure(
            StatusCode::UNSUPPORTED_MEDIA_TYPE,
            "wire_version",
            format!("expected {content_type}"),
        )
        .into_response();
    }
    let timeout = transport::request_timeout(request.uri().path());
    let deadline = Instant::now() + timeout;
    request.extensions_mut().insert(permit);
    request.extensions_mut().insert(deadline);
    match tokio::time::timeout(timeout, next.run(request)).await {
        Ok(r) => r,
        Err(_) => Failure::timeout().into_response(),
    }
}
async fn infer(
    State(service): State<Service>,
    Extension(permit): Extension<Arc<OwnedSemaphorePermit>>,
    Extension(deadline): Extension<Instant>,
    uri: Uri,
    bytes: Bytes,
) -> Result<Response, Failure> {
    let (input, deadline, content_type) = match uri.path() {
        "/v2/propose-embed" => {
            let request: ProposeEmbedRequest = unpack(&bytes)?;
            let deadline = v2_deadline(deadline, request.deadline_ms);
            (JobInput::ProposeEmbed(request), deadline, CONTENT_TYPE_V2)
        }
        "/v2/embed-views" => {
            let request: EmbedViewsRequest = unpack(&bytes)?;
            let deadline = v2_deadline(deadline, request.deadline_ms);
            (JobInput::EmbedViews(request), deadline, CONTENT_TYPE_V2)
        }
        "/v2/finetune-store" => (
            JobInput::FinetuneStore(unpack(&bytes)?),
            deadline,
            CONTENT_TYPE_V2,
        ),
        path => (
            JobInput::V1 {
                operation: path.trim_start_matches("/v1/").into(),
                bytes,
            },
            deadline,
            CONTENT_TYPE,
        ),
    };
    let control = WorkControl::new(deadline);
    control.check().map_err(|_| Failure::timeout())?;
    let _cancel = CancelOnDrop(control.clone());
    let (reply, receiver) = oneshot::channel();
    service
        .sender
        .try_send(Command::Infer(Job {
            input,
            control,
            reply,
            _permit: permit,
        }))
        .map_err(|_| Failure::busy())?;
    let bytes = tokio::time::timeout_at(deadline.into(), receiver)
        .await
        .map_err(|_| Failure::timeout())?
        .map_err(|_| Failure::busy())??;
    Ok(([(header::CONTENT_TYPE, content_type)], bytes).into_response())
}
fn v2_deadline(server_deadline: Instant, deadline_ms: u64) -> Instant {
    server_deadline - DEADLINE + Duration::from_millis(deadline_ms.min(DEADLINE.as_millis() as u64))
}
async fn capabilities(State(service): State<Service>) -> impl IntoResponse {
    (
        [(header::CONTENT_TYPE, CONTENT_TYPE_V2)],
        service.capabilities.to_vec(),
    )
}
async fn health(State(service): State<Service>) -> impl IntoResponse {
    let mut loaded = service.families;
    let edge_ready = service.edge_artifacts.is_empty()
        || tokio::task::spawn_blocking(move || {
            service
                .edge_artifacts
                .iter()
                .all(|model| model.verify().is_ok())
        })
        .await
        .unwrap_or(false);
    if !edge_ready {
        loaded.retain(|family| family != "edge");
    }
    let ready = edge_ready && service.alive.load(Ordering::Acquire);
    (
        if ready {
            StatusCode::OK
        } else {
            StatusCode::SERVICE_UNAVAILABLE
        },
        axum::Json(Health {
            status: if ready { "ready" } else { "not_ready" }.into(),
            provider: service.provider,
            loaded,
            version: env!("CARGO_PKG_VERSION").into(),
        }),
    )
}
