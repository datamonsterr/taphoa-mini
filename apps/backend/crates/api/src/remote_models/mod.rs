//! Synchronous trait adapters, called only on the API's blocking pool. The saved
//! runtime handle drives async HTTP and the existing asynchronous lazy holders.

mod circuit;
mod traits;
mod transport;

pub use transport::api_error;
pub(crate) use transport::validate_url;

use self::circuit::{CALL_DEADLINE, CallDeadline, CallError, Circuit, FailureReason, Ticket};
use crate::AppState;
use crate::config::Config;
use serde::Serialize;
use serde::de::DeserializeOwned;
use std::future::Future;
use std::sync::{Arc, Mutex};
use std::time::{Duration, Instant};
use taphoa_recognition::wire::*;
use taphoa_recognition::{EmbedError, Embedder, ImageEncoding};

const HEALTH_INTERVAL: Duration = Duration::from_secs(15);
const DETECTOR_IDENTITY_TTL: Duration = Duration::from_secs(600);

/// Cold start: container wake plus model load.
const WAKE_TIMEOUT: Duration = Duration::from_secs(20);
const FINETUNE_RETRY_DELAY: Duration = Duration::from_secs(15);

pub struct RemoteModels {
    url: String,
    token: String,
    client: reqwest::Client,
    circuit: Mutex<Circuit>,
    finetune_retry_at: tokio::sync::Mutex<Option<Instant>>,
    runtime: tokio::runtime::Handle,
    local: AppState,
    model: String,
    dim: usize,
    side: u32,
    crop_fill: Option<[u8; 3]>,
    edge_detector: Option<taphoa_recognition::edge::ModelArtifact>,
    edge_embedder: bool,
    detector_verified: Mutex<Option<(u64, Instant)>>,
}
struct RemoteEncoding {
    image: Arc<[u8]>,
    handle: Mutex<Option<String>>,
    // Local encodings can outlive unloaded SAM sessions, just as before.
    local: Mutex<Option<Arc<ImageEncoding>>>,
}
impl RemoteModels {
    pub fn from_config(config: &Config, local: AppState) -> anyhow::Result<Option<Arc<Self>>> {
        match (&config.inference_url, &config.inference_token) {
            (Some(url), Some(token)) => {
                let mut remote =
                    Self::new_with_plaintext(url, token, local, config.inference_allow_plaintext)?;
                (remote.model, remote.dim, remote.side) = config.embedding_identity();
                remote.edge_embedder = config.embedder_name == "edge";
                if let Some(card) = &config.edge_card {
                    if config.edge_segmenter {
                        remote.edge_detector = Some(card.detector.model.clone());
                    }
                    if remote.edge_embedder {
                        remote.crop_fill = Some(card.embedder.model.fill());
                    }
                }
                if config.embedder_name == "siglip2" {
                    remote.crop_fill = Some([128; 3]);
                }
                Ok(Some(Arc::new(remote)))
            }
            (None, None) => Ok(None),
            _ => anyhow::bail!("set both INFERENCE_URL and INFERENCE_TOKEN, or neither"),
        }
    }
    pub fn new(url: &str, token: &str, local: AppState) -> anyhow::Result<Self> {
        Self::new_with_plaintext(url, token, local, false)
    }
    fn new_with_plaintext(
        url: &str,
        token: &str,
        local: AppState,
        allow_plaintext: bool,
    ) -> anyhow::Result<Self> {
        anyhow::ensure!(
            local.remote_models.is_none(),
            "local fallback must not contain a remote adapter"
        );
        validate_url(url, allow_plaintext)?;
        anyhow::ensure!(
            token.chars().count() >= 32,
            "INFERENCE_TOKEN must contain at least 32 characters"
        );
        let _ = rustls::crypto::ring::default_provider().install_default();
        let client = Self::client_builder().build()?;
        let side = taphoa_recognition::DinoEmbedder::configured_side();
        let spec = taphoa_recognition::ModelSpec::dinov2(side)?;
        Ok(Self {
            url: url.trim_end_matches('/').into(),
            token: token.into(),
            client,
            circuit: Mutex::new(Circuit::Open { generation: 0 }),
            finetune_retry_at: tokio::sync::Mutex::new(None),
            runtime: tokio::runtime::Handle::current(),
            local,
            model: spec.model_id(),
            dim: spec.dim,
            side,
            crop_fill: None,
            edge_detector: None,
            edge_embedder: false,
            detector_verified: Mutex::new(None),
        })
    }

    fn ticket(&self) -> Result<Ticket, CallError> {
        match *self.circuit.lock().unwrap_or_else(|e| e.into_inner()) {
            Circuit::Closed(generation) => Ok(Ticket { generation }),
            Circuit::Open { .. } => Err(CallError::Unavailable("circuit_open")),
        }
    }
    fn finish(&self, ticket: Ticket, failure: Option<FailureReason>) {
        if let Some(failure) = failure {
            self.set_health(ticket.generation, Err(failure));
        }
    }
    fn set_health(&self, generation: u64, result: Result<(), FailureReason>) {
        let mut circuit = self.circuit.lock().unwrap_or_else(|e| e.into_inner());
        // Neither a late health success nor a late request failure can overwrite
        // a newer observation. User successes never close the circuit.
        if circuit.generation() != generation {
            return;
        }
        match result {
            Err(failure) => {
                let changed = matches!(*circuit, Circuit::Closed(_));
                *circuit = Circuit::Open {
                    generation: generation.wrapping_add(1),
                };
                if changed {
                    tracing::info!(
                        state = "open",
                        reason = failure.reason,
                        status = failure.status,
                        "inference circuit changed"
                    );
                }
            }
            Ok(()) => {
                let changed = matches!(*circuit, Circuit::Open { .. });
                if changed {
                    *circuit = Circuit::Closed(generation.wrapping_add(1));
                    tracing::info!(
                        state = "closed",
                        reason = "worker_healthy",
                        "inference circuit changed"
                    );
                }
            }
        }
    }
    fn attempt<T>(&self, work: impl FnOnce() -> Result<T, CallError>) -> Result<T, CallError> {
        if taphoa_recognition::work::current().is_some_and(|control| control.check().is_err()) {
            return Err(CallError::Unavailable("request_deadline"));
        }
        let ticket = self.ticket()?;
        let deadline = Instant::now() + Duration::from_secs(10);
        let deadline = taphoa_recognition::work::current()
            .map_or(deadline, |control| deadline.min(control.deadline()));
        let _deadline = CallDeadline(CALL_DEADLINE.replace(Some(deadline)));
        let result = work();
        self.finish(
            ticket,
            match &result {
                Err(CallError::Unavailable(reason)) => Some(FailureReason::new(reason)),
                Err(CallError::HttpStatus(status)) => Some(FailureReason::http(*status)),
                _ => None,
            },
        );
        result
    }

    /// Authenticated no-op request that reaches the Rust worker, waking a sleeping container.
    pub async fn wake(&self) -> Result<(), RemoteError> {
        tokio::time::timeout(WAKE_TIMEOUT, self.v2_capabilities())
            .await
            .unwrap_or_else(|_| {
                Err(RemoteError {
                    status: 504,
                    message: "inference worker timed out".into(),
                })
            })
            .map(drop)
    }
    pub async fn v2_capabilities(&self) -> Result<CapabilitiesResponse, RemoteError> {
        let result: CapabilitiesResponse = self.request_v2("capabilities", None::<&()>).await?;
        let mut keys = std::collections::HashSet::with_capacity(result.models.len());
        if result.version != VERSION_V2
            || result.models.iter().any(|model| {
                model.model_key.is_empty()
                    || if model.preprocessing == DETECTOR_CAPABILITY {
                        model.dim != 0
                    } else {
                        !(1..=taphoa_recognition::edge::MAX_EMBEDDING_DIM).contains(&model.dim)
                    }
                    || !keys.insert(model.model_key.as_str())
            })
        {
            return Err(Self::v2_protocol_error());
        }
        Ok(result)
    }

    pub async fn v2_propose_embed(
        &self,
        request: ProposeEmbedRequest,
    ) -> Result<ProposeEmbedResponse, RemoteError> {
        let dim = self.v2_model_dim(&request.model_key).await?;
        let result: ProposeEmbedResponse = self.request_v2("propose-embed", Some(&request)).await?;
        if result.model_key != request.model_key
            || result.dim != dim
            || result.proposals.len() > request.max_proposals.clamp(1, 24)
            || result
                .proposals
                .iter()
                .enumerate()
                .any(|(position, proposal)| {
                    proposal.id as usize != position
                        || proposal.views.is_empty()
                        || proposal.views.len() > 1 + request.max_extra_views.min(4)
                        || proposal
                            .views
                            .iter()
                            .zip(PROPOSAL_VIEW_KINDS)
                            .any(|(view, kind)| {
                                view.kind != kind || !Self::v2_valid_vector(&view.vector, dim)
                            })
                })
        {
            return Err(Self::v2_protocol_error());
        }
        Ok(result)
    }

    pub async fn v2_embed_views(
        &self,
        request: EmbedViewsRequest,
    ) -> Result<EmbedViewsResponse, RemoteError> {
        let dim = self.v2_model_dim(&request.model_key).await?;
        let result: EmbedViewsResponse = self.request_v2("embed-views", Some(&request)).await?;
        if result.model_key != request.model_key
            || result.dim != dim
            || result.vectors.len() != request.views.len()
            || result
                .vectors
                .iter()
                .zip(&request.views)
                .any(|(vector, view)| {
                    vector.id != view.id || !Self::v2_valid_vector(&vector.vector, dim)
                })
        {
            return Err(Self::v2_protocol_error());
        }
        Ok(result)
    }

    pub async fn v2_finetune_store(
        &self,
        request: &FinetuneStoreRequest,
    ) -> Result<FinetuneStoreResponse, RemoteError> {
        let unavailable = || RemoteError {
            status: 503,
            message: "worker fine-tuning temporarily unavailable".into(),
        };
        // A single in-flight request also acts as the probe when the cooldown expires.
        let mut retry_at = self
            .finetune_retry_at
            .try_lock()
            .map_err(|_| unavailable())?;
        if retry_at.is_some_and(|retry| retry > Instant::now()) {
            return Err(unavailable());
        }
        let result = self
            .request_v2("finetune-store", Some(request))
            .await
            .and_then(|result: FinetuneStoreResponse| {
                let norm: f32 = result.prototype.iter().map(|v| v * v).sum();
                if result.model_key != request.model_key
                    || result.dim != request.dim
                    || !Self::v2_valid_vector(&result.prototype, request.dim)
                    || (norm - 1.0).abs() > 1e-3
                    || !(request.min_threshold..=1.0).contains(&result.accept_threshold)
                    || !matches!(result.provider.as_str(), "cpu" | "cuda")
                {
                    return Err(Self::v2_protocol_error());
                }
                Ok(result)
            });
        *retry_at = result
            .is_err()
            .then(|| Instant::now() + FINETUNE_RETRY_DELAY);
        result
    }

    async fn v2_model_dim(&self, model_key: &str) -> Result<usize, RemoteError> {
        self.v2_capabilities()
            .await?
            .models
            .into_iter()
            .find(|model| model.model_key == model_key && model.dim != 0)
            .map(|model| model.dim)
            .ok_or_else(|| RemoteError {
                status: 400,
                message: "unknown worker model".into(),
            })
    }

    fn v2_valid_vector(vector: &[f32], dim: usize) -> bool {
        vector.len() == dim && vector.iter().all(|value| value.is_finite())
    }

    fn v2_protocol_error() -> RemoteError {
        RemoteError {
            status: 502,
            message: "invalid response from inference worker".into(),
        }
    }

    fn embeddings<T: Serialize>(
        &self,
        operation: &str,
        request: &T,
    ) -> Result<Vec<Vec<f32>>, CallError> {
        let response: EmbeddingResponse = self.request(operation, request)?;
        if response.model != self.model
            || response.dim != self.dim
            || response
                .vectors
                .iter()
                .any(|v| v.len() != self.dim || v.iter().any(|x| !x.is_finite()))
        {
            return Err(CallError::Unavailable("worker_embedding_model"));
        }
        Ok(response.vectors)
    }
    fn single_embedding(&self, image: &[u8]) -> Result<Vec<f32>, CallError> {
        let mut vectors = self.embeddings(
            "embed",
            &ImageRequest {
                image: image.to_vec(),
            },
        )?;
        if vectors.len() != 1 {
            return Err(CallError::Unavailable("worker_embedding_shape"));
        }
        Ok(vectors.pop().unwrap())
    }
    fn image<R: DeserializeOwned>(&self, operation: &str, image: &[u8]) -> Result<R, CallError> {
        self.request(
            operation,
            &ImageRequest {
                image: image.to_vec(),
            },
        )
    }
    fn call<T, E: From<RemoteError>>(
        &self,
        operation: &str,
        remote: impl FnOnce() -> Result<T, CallError>,
        local: impl FnOnce(&AppState) -> Result<T, E>,
    ) -> Result<T, E> {
        let result = self.attempt(remote).map_err(|error| match error {
            CallError::HttpStatus(_) => CallError::Unavailable("worker_http_status"),
            CallError::Client(error) if error.status == 501 => {
                CallError::Unavailable("worker_unsupported")
            }
            error => error,
        });
        match result {
            Ok(value) => Ok(value),
            Err(CallError::Client(e)) => Err(e.into()),
            Err(CallError::HttpStatus(_)) => unreachable!("HTTP failure normalized above"),
            Err(CallError::UnknownEncoding) => Err(RemoteError {
                status: 410,
                message: "encoding could not be renewed".into(),
            }
            .into()),
            Err(CallError::Unavailable(reason)) => {
                tracing::info!(backend = "local", operation, reason, "inference fallback");
                if taphoa_recognition::work::current()
                    .is_some_and(|control| control.check().is_err())
                {
                    return Err(Self::unavailable().into());
                }
                local(&self.local)
            }
        }
    }
    fn local_lease<T>(
        &self,
        load: impl Future<Output = crate::ApiResult<T>>,
    ) -> crate::ApiResult<T> {
        let control = taphoa_recognition::work::current();
        self.runtime.block_on(async {
            let result = match control.as_ref() {
                Some(control) => tokio::time::timeout_at(control.deadline().into(), load)
                    .await
                    .map_err(|_| crate::busy())?,
                None => load.await,
            };
            // A ready loader may win the timer poll at the deadline. Never start
            // native fallback after expiry or cancellation of its request.
            if control.is_some_and(|control| control.check().is_err()) {
                return Err(crate::busy());
            }
            result
        })
    }
    pub fn local_state(&self) -> &AppState {
        &self.local
    }
    /// The edge worker implements detection and embedding only, so OCR and the document
    /// signal are answered by the local models (`worker_unsupported` fallback).
    pub fn ocr_falls_back_locally(&self) -> bool {
        self.edge_detector.is_some() || self.edge_embedder
    }
    /// Read the monitor's state without doing network I/O on a user request.
    pub fn healthy(&self) -> bool {
        matches!(
            *self.circuit.lock().unwrap_or_else(|e| e.into_inner()),
            Circuit::Closed(_)
        )
    }
    pub fn spawn_monitor(
        self: &Arc<Self>,
        shutdown: tokio::sync::watch::Receiver<bool>,
    ) -> tokio::task::JoinHandle<()> {
        self.spawn_monitor_with_interval(shutdown, HEALTH_INTERVAL)
    }
    fn spawn_monitor_with_interval(
        self: &Arc<Self>,
        mut shutdown: tokio::sync::watch::Receiver<bool>,
        period: Duration,
    ) -> tokio::task::JoinHandle<()> {
        let remote = self.clone();
        tokio::spawn(async move {
            let mut interval = tokio::time::interval(period);
            interval.set_missed_tick_behavior(tokio::time::MissedTickBehavior::Skip);
            loop {
                if *shutdown.borrow_and_update() {
                    break;
                }
                tokio::select! {
                    biased;
                    changed = shutdown.changed() => { if changed.is_err() { break; } continue; },
                    _ = interval.tick() => {}
                }
                let generation = remote
                    .circuit
                    .lock()
                    .unwrap_or_else(|e| e.into_inner())
                    .generation();
                let result = tokio::select! {
                    biased;
                    changed = shutdown.changed() => { if changed.is_err() { break; } continue; },
                    result = remote.probe_health() => result,
                };
                remote.set_health(generation, result);
                if shutdown.has_changed().is_err() {
                    break;
                }
            }
        })
    }

    fn check_edge_detector(&self) -> Result<(), CallError> {
        let Some(expected) = &self.edge_detector else {
            return Ok(());
        };
        let ticket = self.ticket()?;
        let mut verified = self
            .detector_verified
            .lock()
            .unwrap_or_else(|error| error.into_inner());
        if !verified.is_some_and(|(generation, checked)| {
            generation == ticket.generation && checked.elapsed() < DETECTOR_IDENTITY_TTL
        }) {
            let capabilities = self
                .runtime
                .block_on(self.v2_capabilities())
                .map_err(|_| CallError::Unavailable("worker_capabilities"))?;
            if !capabilities.models.iter().any(|model| {
                model.preprocessing == DETECTOR_CAPABILITY
                    && model.model_key == expected.id
                    && model.checksum == expected.sha256
            }) {
                return Err(CallError::Unavailable("worker_detector_model"));
            }
            *verified = Some((ticket.generation, Instant::now()));
        }
        Ok(())
    }

    fn check_local_embedding(&self, model: &dyn Embedder) -> Result<(), EmbedError> {
        if self.edge_embedder && (model.model() != self.model || model.dim() != self.dim) {
            return Err(Self::unavailable().into());
        }
        Ok(())
    }

    fn unavailable() -> RemoteError {
        RemoteError {
            status: 503,
            message: "inference unavailable; retry shortly".into(),
        }
    }
}

// Keep the existing test module paths.
#[cfg(test)]
include!("tests.rs");
