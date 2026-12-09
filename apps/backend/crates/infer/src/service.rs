use crate::QUEUE_SIZE;
use crate::engine::{Engine, Models};
use crate::error::Failure;
use axum::body::Bytes;
use sha2::{Digest, Sha256};
use std::collections::VecDeque;
use std::sync::atomic::{AtomicBool, Ordering};
use std::sync::{Arc, Mutex};
use taphoa_recognition::edge::ModelArtifact;
use taphoa_recognition::finetune::PrototypeFitter;
use taphoa_recognition::provider::Provider;
use taphoa_recognition::wire;
use taphoa_recognition::wire::*;
use taphoa_recognition::work::WorkControl;
use tokio::sync::{OwnedSemaphorePermit, Semaphore, mpsc, oneshot};

pub(super) enum Command {
    Infer(Job),
    Stop,
}

pub(super) struct CancelOnDrop(pub(super) WorkControl);
impl Drop for CancelOnDrop {
    fn drop(&mut self) {
        self.0.cancel();
    }
}

struct Liveness(Arc<AtomicBool>);
impl Drop for Liveness {
    fn drop(&mut self) {
        self.0.store(false, Ordering::Release);
    }
}

pub(super) struct Job {
    pub(super) input: JobInput,
    pub(super) control: WorkControl,
    pub(super) reply: oneshot::Sender<Result<Vec<u8>, Failure>>,
    // Retained until native work ends, including after request cancellation/timeout.
    pub(super) _permit: Arc<OwnedSemaphorePermit>,
}
pub(super) enum JobInput {
    V1 { operation: String, bytes: Bytes },
    ProposeEmbed(ProposeEmbedRequest),
    EmbedViews(EmbedViewsRequest),
    FinetuneStore(FinetuneStoreRequest),
}
#[derive(Clone)]
pub struct Service {
    pub(super) token_hash: [u8; 32],
    pub(super) sender: mpsc::Sender<Command>,
    pub(super) alive: Arc<AtomicBool>,
    stopping: Arc<AtomicBool>,
    engine_task: Arc<Mutex<Option<tokio::task::JoinHandle<()>>>>,
    pub(super) slots: Arc<Semaphore>,
    pub(super) provider: String,
    pub(super) capabilities: Arc<[u8]>,
    pub(super) families: Vec<String>,
    pub(super) edge_artifacts: Arc<[ModelArtifact]>,
}
impl Service {
    pub fn new(models: Models, token: &str, provider: &str) -> anyhow::Result<Self> {
        anyhow::ensure!(
            token.chars().count() >= 32,
            "INFERENCE_TOKEN must contain at least 32 characters"
        );
        let fit_provider = Provider::parse(
            Some(provider),
            std::env::var("INFERENCE_GPU_MEM_MB").ok().as_deref(),
        )
        .map_err(anyhow::Error::msg)?;
        let mut capabilities = Vec::with_capacity(models.embedders.len());
        for (model_key, registered) in &models.embedders {
            let dim = registered.embedder.dim();
            anyhow::ensure!(
                !model_key.is_empty()
                    && (1..=taphoa_recognition::edge::MAX_EMBEDDING_DIM).contains(&dim),
                "invalid registered embedder key or dimension"
            );
            capabilities.push(ModelCapability {
                model_key: model_key.clone(),
                dim,
                checksum: registered.checksum.clone(),
                preprocessing: registered.preprocessing.clone(),
            });
        }
        capabilities.extend(models.edge_detector.clone());
        capabilities.sort_by(|a, b| a.model_key.cmp(&b.model_key));
        let capabilities = wire::encode(&CapabilitiesResponse {
            version: VERSION_V2.into(),
            provider: provider.into(),
            models: capabilities,
        })
        .map_err(anyhow::Error::msg)?;
        let mut families = Vec::new();
        if models.points.is_some() {
            families.push("sam".to_owned());
        }
        if models
            .embedders
            .keys()
            .any(|key| key.starts_with("dinov2-"))
        {
            families.push("dinov2".to_owned());
        }
        if models.ocr.is_some() {
            families.push("ocr".to_owned());
        }
        if models.edge_detector.is_some()
            || models
                .embedders
                .values()
                .any(|model| model.preprocessing == "rgb-letterbox-card")
        {
            families.push("edge".into());
        }
        let edge_artifacts = models.edge_artifacts.clone().into();
        let (sender, mut receiver) = mpsc::channel::<Command>(QUEUE_SIZE);
        let alive = Arc::new(AtomicBool::new(true));
        let liveness = Liveness(alive.clone());
        let task = tokio::task::spawn_blocking(move || {
            let _liveness = liveness;
            let mut engine = Engine {
                models,
                encodings: VecDeque::new(),
                fitter: PrototypeFitter::new(fit_provider),
            };
            while let Some(command) = receiver.blocking_recv() {
                let Command::Infer(job) = command else {
                    break;
                };
                if job.reply.is_closed() {
                    continue;
                }
                let result = match job.input {
                    JobInput::V1 { operation, bytes } => {
                        engine.run_controlled(&operation, &bytes, &job.control)
                    }
                    JobInput::ProposeEmbed(request) => engine.propose_embed(request, &job.control),
                    JobInput::EmbedViews(request) => engine.embed_views(request, &job.control),
                    JobInput::FinetuneStore(request) => {
                        engine.finetune_store(request, &job.control)
                    }
                };
                let _ = job.reply.send(result);
            }
        });
        Ok(Self {
            token_hash: Sha256::digest(token.as_bytes()).into(),
            sender,
            alive,
            stopping: Arc::new(AtomicBool::new(false)),
            engine_task: Arc::new(Mutex::new(Some(task))),
            slots: Arc::new(Semaphore::new(QUEUE_SIZE + 1)),
            provider: provider.into(),
            capabilities: capabilities.into(),
            families,
            edge_artifacts,
        })
    }
    /// Main races this supervisor with the HTTP server. A failed engine makes
    /// main return Err (non-zero exit) rather than reuse potentially poisoned models.
    pub async fn supervise(&self) -> anyhow::Result<()> {
        let task = self
            .engine_task
            .lock()
            .unwrap()
            .take()
            .ok_or_else(|| anyhow::anyhow!("engine supervisor already running"))?;
        if let Err(error) = task.await {
            tracing::error!(%error, "inference engine terminated");
            anyhow::bail!("inference engine task failed: {error}");
        }
        if !self.stopping.load(Ordering::Acquire) {
            tracing::error!("inference engine exited unexpectedly without a shutdown request");
            anyhow::bail!("inference engine exited unexpectedly");
        }
        Ok(())
    }
    /// Called only once HTTP connections have drained.
    pub async fn stop_engine(&self) -> anyhow::Result<()> {
        self.stopping.store(true, Ordering::Release);
        self.sender
            .send(Command::Stop)
            .await
            .map_err(|_| anyhow::anyhow!("inference engine already stopped"))
    }
}
