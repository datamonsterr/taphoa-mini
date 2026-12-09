//! Small inference-only service. No cloud credentials or persistence.
pub mod transport;
use axum::{
    Router,
    body::{Body, Bytes},
    extract::{DefaultBodyLimit, Extension, MatchedPath, Request, State},
    http::{StatusCode, Uri, header},
    middleware::{self, Next},
    response::{IntoResponse, Response},
    routing::{get, post},
};
use http_body_util::BodyExt;
use serde::{Serialize, de::DeserializeOwned};
use sha2::{Digest, Sha256};
use std::{
    collections::{HashMap, VecDeque},
    sync::{
        Arc, Mutex,
        atomic::{AtomicBool, AtomicU64, Ordering},
    },
    time::{Duration, Instant},
};
mod edge;

use subtle::ConstantTimeEq;
use taphoa_recognition::{
    Embedder, ImageEncoding, PointSegment, PointSegmenter, SegmentError, Segmenter,
    crop::{crop_with_padding, cutout, decode_limited},
    edge::ModelArtifact,
    finetune::{FinetuneError, PrototypeFitter},
    ocr::{OcrError, OcrLimits, ReceiptOcr, ReceiptOptions, TextDetector},
    provider::Provider,
    wire::{self, *},
    work::WorkControl,
};
use tokio::sync::{OwnedSemaphorePermit, Semaphore, mpsc, oneshot};

pub const DEADLINE: Duration = Duration::from_secs(10);
pub const QUEUE_SIZE: usize = 2;
const ENCODING_LIMIT: usize = 16;
const ENCODING_TTL: Duration = Duration::from_secs(300);

#[derive(Default)]
pub struct Models {
    pub segmenter: Option<Arc<dyn Segmenter>>,
    pub points: Option<Arc<dyn PointSegmenter>>,
    pub embedder: Option<Arc<dyn Embedder>>,
    pub embedders: HashMap<String, RegisteredEmbedder>,
    pub edge_detector: Option<ModelCapability>,
    pub edge_artifacts: Vec<ModelArtifact>,
    pub detector: Option<Arc<dyn TextDetector>>,
    pub ocr: Option<Arc<dyn ReceiptOcr>>,
}
impl Models {
    pub fn register_edge(
        &mut self,
        card: taphoa_recognition::edge::ModelCard,
        use_detector: bool,
        use_embedder: bool,
        idle: Duration,
        threads: usize,
    ) -> anyhow::Result<()> {
        let edge = card.embedder;
        anyhow::ensure!(
            !self.embedders.contains_key(&edge.model.id),
            "duplicate embedder ID"
        );
        self.edge_artifacts.push(edge.model.clone());
        if use_detector {
            self.edge_artifacts.push(card.detector.model.clone());
        }
        // Prime the checksum cache during startup while leaving ORT sessions lazy.
        for model in &self.edge_artifacts {
            if let Err(error) = model.verify() {
                tracing::error!(%error, model = %model.id, "edge artifact verification failed");
            }
        }
        let checksum = edge.model.sha256.clone();
        let embedder = Arc::new(edge::LazyEmbedder::new(edge, idle, threads));
        self.embedders.insert(
            embedder.model().into(),
            RegisteredEmbedder {
                embedder: embedder.clone(),
                checksum,
                preprocessing: "rgb-letterbox-card".into(),
            },
        );
        if use_embedder {
            self.embedder = Some(embedder);
        }
        if use_detector {
            self.edge_detector = Some(ModelCapability {
                model_key: card.detector.model.id.clone(),
                dim: 0,
                checksum: card.detector.model.sha256.clone(),
                preprocessing: DETECTOR_CAPABILITY.into(),
            });
            self.segmenter = Some(Arc::new(edge::LazyDetector::new(
                card.detector,
                idle,
                threads,
            )));
        }
        Ok(())
    }

    fn segmenter(&self) -> Result<&dyn Segmenter, Failure> {
        self.segmenter
            .as_deref()
            .ok_or_else(|| Failure::unsupported("detection"))
    }

    fn embedder(&self) -> Result<&dyn Embedder, Failure> {
        self.embedder
            .as_deref()
            .ok_or_else(|| Failure::unsupported("embedding"))
    }

    fn points(&self) -> Result<&dyn PointSegmenter, Failure> {
        self.points
            .as_deref()
            .ok_or_else(|| Failure::unsupported("point segmentation"))
    }
}

pub struct RegisteredEmbedder {
    pub embedder: Arc<dyn Embedder>,
    pub checksum: String,
    pub preprocessing: String,
}
struct CachedEncoding {
    handle: String,
    created: Instant,
    encoding: Arc<ImageEncoding>,
}
struct Engine {
    models: Models,
    encodings: VecDeque<CachedEncoding>,
    fitter: PrototypeFitter,
}
#[derive(Debug)]
struct Failure(StatusCode, &'static str, String);
impl Failure {
    fn bad(message: impl ToString) -> Self {
        Self(
            StatusCode::BAD_REQUEST,
            "invalid_input",
            message.to_string(),
        )
    }
    fn unsupported(family: &str) -> Self {
        Self(
            StatusCode::NOT_IMPLEMENTED,
            "unsupported",
            format!("{family} is unavailable on this worker"),
        )
    }

    fn busy() -> Self {
        Self(
            StatusCode::SERVICE_UNAVAILABLE,
            "busy",
            "inference queue full".into(),
        )
    }
    fn timeout() -> Self {
        Self(
            StatusCode::GATEWAY_TIMEOUT,
            "deadline",
            "inference deadline exceeded".into(),
        )
    }
}
impl From<SegmentError> for Failure {
    fn from(e: SegmentError) -> Self {
        match e {
            SegmentError::Cancelled(_) => Self::timeout(),
            SegmentError::InvalidImage(s) => Self::bad(s),
            SegmentError::InvalidPrompt(s) => {
                Self(StatusCode::UNPROCESSABLE_ENTITY, "invalid_prompt", s)
            }
            e => Self(
                StatusCode::INTERNAL_SERVER_ERROR,
                "inference_failed",
                e.to_string(),
            ),
        }
    }
}
impl From<OcrError> for Failure {
    fn from(e: OcrError) -> Self {
        match e {
            OcrError::Cancelled(_) => Self::timeout(),
            OcrError::LimitExceeded(message) => Self(
                StatusCode::UNPROCESSABLE_ENTITY,
                "ocr_work_limit",
                message.into(),
            ),
            OcrError::InvalidImage(s) => Self::bad(s),
            e => Self(
                StatusCode::INTERNAL_SERVER_ERROR,
                "inference_failed",
                e.to_string(),
            ),
        }
    }
}
impl IntoResponse for Failure {
    fn into_response(self) -> Response {
        let mut response = (
            self.0,
            [(header::CONTENT_TYPE, CONTENT_TYPE)],
            wire::encode(&ErrorResponse {
                code: self.1.into(),
                message: self.2,
            })
            .unwrap_or_default(),
        )
            .into_response();
        if self.0 == StatusCode::SERVICE_UNAVAILABLE {
            response
                .headers_mut()
                .insert(header::RETRY_AFTER, "1".parse().unwrap());
        }
        response
    }
}
fn unpack<T: DeserializeOwned>(bytes: &[u8]) -> Result<T, Failure> {
    wire::decode(bytes).map_err(Failure::bad)
}
fn pack<T: Serialize>(value: T) -> Result<Vec<u8>, Failure> {
    wire::encode(&value).map_err(|e| Failure(StatusCode::INTERNAL_SERVER_ERROR, "encode_failed", e))
}
/// Inspect headers before model code may decode/allocate a photo.
fn dimensions(bytes: &[u8]) -> Result<(u32, u32), Failure> {
    let format = taphoa_recognition::crop::sniff_format(bytes)
        .ok_or_else(|| Failure::bad("expected JPEG or PNG"))?;
    let (w, h) = image::ImageReader::with_format(std::io::Cursor::new(bytes), format)
        .into_dimensions()
        .map_err(Failure::bad)?;
    if w == 0 || h == 0 || w > 4096 || h > 4096 {
        return Err(Failure::bad("image dimensions must be 1..4096"));
    }
    Ok((w, h))
}
impl Engine {
    fn v2_embedder(&self, model_key: &str) -> Result<&dyn Embedder, Failure> {
        self.models
            .embedders
            .get(model_key)
            .map(|registered| registered.embedder.as_ref())
            .ok_or_else(|| Failure::bad("unknown model_key"))
    }

    fn propose_embed(
        &self,
        request: ProposeEmbedRequest,
        control: &WorkControl,
    ) -> Result<Vec<u8>, Failure> {
        let started = Instant::now();
        control.check().map_err(|_| Failure::timeout())?;
        let model = self.v2_embedder(&request.model_key)?;
        dimensions(&request.image)?;
        let segmenter = self.models.segmenter()?;
        let segments = segmenter.segment_with_masks(&request.image, Some(control))?;
        let segment_ms = elapsed_ms(started);
        let embed_started = Instant::now();
        let mut proposals = Vec::new();
        if !segments.is_empty() {
            control.check().map_err(|_| Failure::timeout())?;
            let image = decode_limited(&request.image)
                .map_err(Failure::bad)?
                .into_rgb8();
            for (segment, mask) in segments
                .into_iter()
                .filter(|(_, mask)| mask.is_some() || segmenter.supports_box_proposals())
                .take(request.max_proposals.clamp(1, 24))
            {
                control.check().map_err(|_| Failure::timeout())?;
                let [x, y, w, h] = segment.bbox;
                let primary_pad = if mask.is_some() { 0.08 } else { 0.0 };
                let boxes = [
                    (segment.bbox, primary_pad),
                    (segment.bbox, 0.0),
                    ([x, y, w * 0.65, h], 0.0),
                    ([x + w * 0.35, y, w * 0.65, h], 0.0),
                    ([x + w * 0.175, y + h * 0.175, w * 0.65, h * 0.65], 0.0),
                ];
                let mut crops = Vec::new();
                for (bbox, pad) in boxes.into_iter().take(1 + request.max_extra_views.min(4)) {
                    let crop = match &mask {
                        Some(mask) => cutout(&image, mask, bbox, pad),
                        None => crop_with_padding(&image, bbox, pad),
                    };
                    let Some(crop) = crop else {
                        break;
                    };
                    crops.push(crop);
                }
                if crops.is_empty() {
                    continue;
                }
                let views = embed_checked(model, &crops, control)?
                    .into_iter()
                    .zip(PROPOSAL_VIEW_KINDS)
                    .map(|(vector, kind)| ViewEmbedding {
                        kind: kind.into(),
                        vector,
                    })
                    .collect();
                proposals.push(ProposalViews {
                    id: proposals.len() as u32,
                    bbox: segment.bbox,
                    quality: segment.score,
                    area: segment.area,
                    views,
                });
            }
        }
        control.check().map_err(|_| Failure::timeout())?;
        pack(ProposeEmbedResponse {
            model_key: request.model_key,
            dim: model.dim(),
            proposals,
            timings: TimingsMs {
                segment_ms,
                embed_ms: elapsed_ms(embed_started),
                total_ms: elapsed_ms(started),
            },
        })
    }

    fn finetune_store(
        &mut self,
        request: FinetuneStoreRequest,
        control: &WorkControl,
    ) -> Result<Vec<u8>, Failure> {
        control.check().map_err(|_| Failure::timeout())?;
        if self.v2_embedder(&request.model_key)?.dim() != request.dim {
            return Err(Failure::bad("fitting dimension does not match model"));
        }
        let response = self.fitter.fit(request).map_err(|error| match error {
            FinetuneError::Invalid(_) => Failure::bad(error),
            FinetuneError::Inference(_) => Failure(
                StatusCode::INTERNAL_SERVER_ERROR,
                "inference_failed",
                error.to_string(),
            ),
        })?;
        control.check().map_err(|_| Failure::timeout())?;
        pack(response)
    }

    fn embed_views(
        &self,
        request: EmbedViewsRequest,
        control: &WorkControl,
    ) -> Result<Vec<u8>, Failure> {
        let started = Instant::now();
        control.check().map_err(|_| Failure::timeout())?;
        let model = self.v2_embedder(&request.model_key)?;
        if !(1..=32).contains(&request.views.len()) {
            return Err(Failure::bad("expected 1..32 views"));
        }
        let mut vectors = Vec::with_capacity(request.views.len());
        for view in request.views {
            control.check().map_err(|_| Failure::timeout())?;
            let image = decode_limited(&view.bytes)
                .map_err(Failure::bad)?
                .into_rgb8();
            let crop = if let Some(mut bbox) = view.bbox {
                if bbox.iter().all(|value| (0.0..=1.0).contains(value)) {
                    let (w, h) = (image.width() as f32, image.height() as f32);
                    bbox = [bbox[0] * w, bbox[1] * h, bbox[2] * w, bbox[3] * h];
                }
                crop_with_padding(&image, bbox, 0.0)
                    .ok_or_else(|| Failure::bad("invalid view bbox"))?
            } else {
                image
            };
            let mut embeddings = embed_checked(model, &[crop], control)?;
            vectors.push(ViewVector {
                id: view.id,
                vector: embeddings.remove(0),
            });
        }
        let total_ms = elapsed_ms(started);
        pack(EmbedViewsResponse {
            model_key: request.model_key,
            dim: model.dim(),
            vectors,
            timings: TimingsMs {
                segment_ms: 0,
                embed_ms: total_ms,
                total_ms,
            },
        })
    }

    #[cfg(test)]
    fn run(&mut self, operation: &str, bytes: &[u8]) -> Result<Vec<u8>, Failure> {
        self.run_controlled(
            operation,
            bytes,
            &WorkControl::new(Instant::now() + DEADLINE),
        )
    }
    fn run_controlled(
        &mut self,
        operation: &str,
        bytes: &[u8],
        control: &WorkControl,
    ) -> Result<Vec<u8>, Failure> {
        control.check().map_err(|_| Failure::timeout())?;
        match operation {
            "embed-crops" => {
                let request: CropsRequest = unpack(bytes)?;
                if request.crops.is_empty() || request.crops.len() > 64 {
                    return Err(Failure::bad("expected 1..64 crops"));
                }
                let mut crops = Vec::with_capacity(request.crops.len());
                for crop in request.crops {
                    if crop.width == 0
                        || crop.height == 0
                        || crop.width > 4096
                        || crop.height > 4096
                        || u64::from(crop.width) * u64::from(crop.height) * 3
                            != crop.pixels.len() as u64
                    {
                        return Err(Failure::bad("invalid RGB crop dimensions/length"));
                    }
                    crops.push(
                        image::RgbImage::from_raw(crop.width, crop.height, crop.pixels)
                            .ok_or_else(|| Failure::bad("invalid crop"))?,
                    );
                }
                let model = self.models.embedder()?;
                pack(EmbeddingResponse {
                    model: model.model().into(),
                    dim: model.dim(),
                    vectors: embed_checked(model, &crops, control)?,
                })
            }
            "decode-points" => {
                let points = self.models.points()?;
                let request: PointsRequest = unpack(bytes)?;
                self.encodings
                    .retain(|e| e.created.elapsed() < ENCODING_TTL);
                let cached = self
                    .encodings
                    .iter()
                    .find(|e| e.handle == request.handle)
                    .ok_or_else(|| {
                        Failure(
                            StatusCode::GONE,
                            "unknown_encoding",
                            "encoding expired or unknown".into(),
                        )
                    })?;
                taphoa_recognition::validate_points(
                    &request.points,
                    cached.encoding.width,
                    cached.encoding.height,
                )?;
                pack(PointResponse::from_segment(
                    points.decode_points(&cached.encoding, &request.points)?,
                ))
            }
            "segment" | "segment-masks" | "encode" | "embed" | "detect-text"
            | "document-signal" | "read-lines" => {
                let request: ImageRequest = unpack(bytes)?;
                let (width, height) = dimensions(&request.image)?;
                match operation {
                    "segment" => pack(
                        self.models
                            .segmenter()?
                            .segment_with_control(&request.image, control)?,
                    ),
                    "segment-masks" if self.models.edge_detector.is_some() => {
                        Err(Failure::unsupported("masked detection"))
                    }
                    "segment-masks" => pack(
                        self.models
                            .segmenter()?
                            .segment_with_masks(&request.image, Some(control))?
                            .into_iter()
                            .filter_map(|(segment, mask)| {
                                Some(PointSegment {
                                    segment,
                                    mask: mask?,
                                })
                            })
                            .take(64)
                            .map(PointResponse::from_segment)
                            .collect::<Vec<_>>(),
                    ),
                    "encode" => {
                        let encoding = self.models.points()?.encode(&request.image)?;
                        let handle = uuid::Uuid::new_v4().to_string();
                        let response = EncodingResponse {
                            handle: handle.clone(),
                            width: encoding.width,
                            height: encoding.height,
                        };
                        self.encodings
                            .retain(|e| e.created.elapsed() < ENCODING_TTL);
                        while self.encodings.len() >= ENCODING_LIMIT {
                            self.encodings.pop_front();
                        }
                        self.encodings.push_back(CachedEncoding {
                            handle,
                            created: Instant::now(),
                            encoding,
                        });
                        pack(response)
                    }
                    "embed" => {
                        let model = self.models.embedder()?;
                        pack(EmbeddingResponse {
                            model: model.model().into(),
                            dim: model.dim(),
                            vectors: vec![
                                model
                                    .embed_with_control(&request.image, control)
                                    .map_err(embed_failure)?,
                            ],
                        })
                    }
                    "detect-text" | "document-signal" => {
                        let boxes = self
                            .models
                            .detector
                            .as_ref()
                            .ok_or_else(|| Failure::unsupported("text detection"))?
                            .detect(&request.image)?;
                        if boxes.len() > OcrLimits::default().max_boxes {
                            return Err(
                                OcrError::LimitExceeded("too many detected text boxes").into()
                            );
                        }
                        control.check().map_err(|_| Failure::timeout())?;
                        if operation == "detect-text" {
                            pack(boxes)
                        } else {
                            pack(taphoa_recognition::ocr::document_signal(
                                &boxes, width, height,
                            ))
                        }
                    }
                    "read-lines" => pack(
                        self.models
                            .ocr
                            .as_ref()
                            .ok_or_else(|| Failure::unsupported("receipt OCR"))?
                            .read_lines_with_options(
                                &request.image,
                                Some(&ReceiptOptions {
                                    limits: Some(OcrLimits::default()),
                                    control: Some(control),
                                }),
                            )?,
                    ),
                    _ => unreachable!(),
                }
            }
            _ => Err(Failure(
                StatusCode::NOT_FOUND,
                "not_found",
                "unknown operation".into(),
            )),
        }
    }
}
fn elapsed_ms(started: Instant) -> u64 {
    started.elapsed().as_millis() as u64
}

fn embed_checked(
    model: &dyn Embedder,
    crops: &[image::RgbImage],
    control: &WorkControl,
) -> Result<Vec<Vec<f32>>, Failure> {
    let vectors = model
        .embed_crops_with_control(crops, control)
        .map_err(embed_failure)?;
    control.check().map_err(|_| Failure::timeout())?;
    if vectors.len() != crops.len()
        || vectors
            .iter()
            .any(|vector| vector.len() != model.dim() || vector.iter().any(|v| !v.is_finite()))
    {
        return Err(Failure(
            StatusCode::INTERNAL_SERVER_ERROR,
            "inference_failed",
            "invalid embeddings from model".into(),
        ));
    }
    Ok(vectors)
}
fn embed_failure(e: taphoa_recognition::EmbedError) -> Failure {
    match e {
        taphoa_recognition::EmbedError::Cancelled(_) => Failure::timeout(),
        taphoa_recognition::EmbedError::InvalidImage(s) => Failure::bad(s),
        e => Failure(
            StatusCode::INTERNAL_SERVER_ERROR,
            "inference_failed",
            e.to_string(),
        ),
    }
}
enum Command {
    Infer(Job),
    Stop,
}

struct CancelOnDrop(WorkControl);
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

struct Job {
    input: JobInput,
    control: WorkControl,
    reply: oneshot::Sender<Result<Vec<u8>, Failure>>,
    // Retained until native work ends, including after request cancellation/timeout.
    _permit: Arc<OwnedSemaphorePermit>,
}
enum JobInput {
    V1 { operation: String, bytes: Bytes },
    ProposeEmbed(ProposeEmbedRequest),
    EmbedViews(EmbedViewsRequest),
    FinetuneStore(FinetuneStoreRequest),
}
#[derive(Clone)]
pub struct Service {
    token_hash: [u8; 32],
    sender: mpsc::Sender<Command>,
    alive: Arc<AtomicBool>,
    stopping: Arc<AtomicBool>,
    engine_task: Arc<Mutex<Option<tokio::task::JoinHandle<()>>>>,
    slots: Arc<Semaphore>,
    provider: String,
    capabilities: Arc<[u8]>,
    families: Vec<String>,
    edge_artifacts: Arc<[ModelArtifact]>,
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

#[cfg(test)]
mod tests {
    use super::*;
    use axum::{
        body::{Body, to_bytes},
        http::Request,
    };
    use tower::ServiceExt;
    const TOKEN: &str = "a-test-token-with-at-least-32-characters";
    pub(crate) fn fake() -> Models {
        Models {
            segmenter: Some(Arc::new(taphoa_recognition::MockSegmenter::default())),
            points: Some(Arc::new(taphoa_recognition::MockPointSegmenter::default())),
            embedder: Some(Arc::new(taphoa_recognition::MockEmbedder)),
            edge_detector: None,
            edge_artifacts: Vec::new(),
            embedders: [
                Arc::new(taphoa_recognition::MockEmbedder) as Arc<dyn Embedder>,
                Arc::new(taphoa_recognition::MockEmbedder768),
            ]
            .into_iter()
            .map(|embedder| {
                (
                    embedder.model().into(),
                    RegisteredEmbedder {
                        embedder,
                        checksum: "ab".repeat(32),
                        preprocessing: "test".into(),
                    },
                )
            })
            .collect(),
            detector: Some(Arc::new(
                taphoa_recognition::ocr::FakeTextDetector::default(),
            )),
            ocr: Some(Arc::new(taphoa_recognition::ocr::FakeReceiptOcr::default())),
        }
    }
    pub(crate) fn photo(width: u32, height: u32) -> Vec<u8> {
        let mut bytes = Vec::new();
        image::RgbImage::new(width, height)
            .write_to(
                &mut std::io::Cursor::new(&mut bytes),
                image::ImageFormat::Png,
            )
            .unwrap();
        bytes
    }
    fn request(path: &str, token: Option<&str>, body: Vec<u8>) -> Request<Body> {
        let mut request = Request::post(path).header(header::CONTENT_TYPE, CONTENT_TYPE);
        if let Some(token) = token {
            request = request.header(header::AUTHORIZATION, format!("Bearer {token}"));
        }
        request.body(Body::from(body)).unwrap()
    }
    fn request_v2(path: &str, payload: &impl Serialize) -> Request<Body> {
        Request::post(path)
            .header(header::CONTENT_TYPE, CONTENT_TYPE_V2)
            .header(header::AUTHORIZATION, format!("Bearer {TOKEN}"))
            .body(Body::from(wire::encode(payload).unwrap()))
            .unwrap()
    }
    async fn response_v2<T: DeserializeOwned>(response: Response) -> T {
        assert_eq!(response.status(), StatusCode::OK);
        assert_eq!(response.headers()[header::CONTENT_TYPE], CONTENT_TYPE_V2);
        wire::decode(&to_bytes(response.into_body(), BODY_LIMIT).await.unwrap()).unwrap()
    }

    #[tokio::test]
    async fn finetune_store_authenticates_and_calibrates_fifteen_samples() {
        let app = Service::new(fake(), TOKEN, "cpu").unwrap().router();
        let mut positive = vec![0.0; 384];
        positive[0] = 1.0;
        let mut negative = vec![0.0; 384];
        negative[1] = 1.0;
        let mut input = FinetuneStoreRequest {
            model_key: taphoa_recognition::MockEmbedder.model().into(),
            dim: 384,
            positives: vec![positive; 15],
            negatives: vec![negative],
            min_threshold: 0.65,
        };
        let path = "/v2/finetune-store";
        let mut unauthorized = request_v2(path, &input);
        unauthorized.headers_mut().remove(header::AUTHORIZATION);
        assert_eq!(
            app.clone().oneshot(unauthorized).await.unwrap().status(),
            StatusCode::UNAUTHORIZED
        );
        let response: FinetuneStoreResponse =
            response_v2(app.clone().oneshot(request_v2(path, &input)).await.unwrap()).await;
        assert_eq!(response.model_key, input.model_key);
        assert_eq!(response.dim, 384);
        assert_eq!(response.provider, "cpu");
        assert!(response.prototype[0] > 0.95);
        assert!((0.65..=1.0).contains(&response.accept_threshold));
        input.positives.push(input.positives[0].clone());
        assert_eq!(
            app.clone()
                .oneshot(request_v2(path, &input))
                .await
                .unwrap()
                .status(),
            StatusCode::BAD_REQUEST
        );
        input.positives.pop();
        input.negatives[0][1] = f32::NAN;
        assert_eq!(
            app.oneshot(request_v2(path, &input))
                .await
                .unwrap()
                .status(),
            StatusCode::BAD_REQUEST
        );
    }
    #[tokio::test]
    async fn absent_model_families_return_501() {
        let mut models = fake();
        models.points = None;
        models.detector = None;
        models.ocr = None;
        let app = Service::new(models, TOKEN, "cpu").unwrap().router();
        let body = wire::encode(&ImageRequest { image: photo(8, 8) }).unwrap();
        for operation in [
            "/v1/encode",
            "/v1/detect-text",
            "/v1/document-signal",
            "/v1/read-lines",
        ] {
            let response = app
                .clone()
                .oneshot(request(operation, Some(TOKEN), body.clone()))
                .await
                .unwrap();
            assert_eq!(
                response.status(),
                StatusCode::NOT_IMPLEMENTED,
                "{operation}"
            );
        }
    }

    #[tokio::test]
    async fn propose_embed_skips_sam_proposals_without_masks() {
        use taphoa_recognition::Segment;

        struct SamWithoutMask;
        impl Segmenter for SamWithoutMask {
            fn segment(&self, _: &[u8]) -> Result<Vec<Segment>, SegmentError> {
                Ok(vec![Segment {
                    bbox: [0., 0., 8., 8.],
                    score: 1.,
                    area: 64,
                }])
            }
        }
        let mut models = fake();
        models.segmenter = Some(Arc::new(SamWithoutMask));
        let app = Service::new(models, TOKEN, "cpu").unwrap().router();
        let response: ProposeEmbedResponse = response_v2(
            app.oneshot(request_v2(
                "/v2/propose-embed",
                &ProposeEmbedRequest {
                    image: photo(16, 16),
                    model_key: taphoa_recognition::MockEmbedder.model().into(),
                    max_proposals: 1,
                    max_extra_views: 0,
                    deadline_ms: 1000,
                },
            ))
            .await
            .unwrap(),
        )
        .await;
        assert!(response.proposals.is_empty());
    }

    #[tokio::test]
    async fn corrupt_edge_artifact_reports_not_ready_without_loading_onnx() {
        let fixtures =
            std::path::Path::new(env!("CARGO_MANIFEST_DIR")).join("../recognition/tests/fixtures");
        let mut card = taphoa_recognition::edge::ModelCard::load(
            &fixtures.join("edge-models.json"),
            &fixtures,
        )
        .unwrap();
        card.embedder.model.sha256 = "0".repeat(64);
        let mut models = Models::default();
        models
            .register_edge(card, true, true, Duration::ZERO, 1)
            .unwrap();
        let response = Service::new(models, TOKEN, "cpu")
            .unwrap()
            .router()
            .oneshot(Request::get("/healthz").body(Body::empty()).unwrap())
            .await
            .unwrap();
        assert_eq!(response.status(), StatusCode::SERVICE_UNAVAILABLE);
        let health: Health =
            serde_json::from_slice(&to_bytes(response.into_body(), BODY_LIMIT).await.unwrap())
                .unwrap();
        assert_eq!(health.status, "not_ready");
        assert!(!health.loaded.iter().any(|family| family == "edge"));
    }

    #[tokio::test]
    #[ignore = "requires ONNX Runtime; set ORT_DYLIB_PATH"]
    async fn edge_pair_is_discoverable_and_box_proposals_are_embedded() {
        if std::env::var_os("ORT_DYLIB_PATH").is_none() {
            eprintln!("SKIP edge inference fixture: set ORT_DYLIB_PATH");
            return;
        }
        let fixtures =
            std::path::Path::new(env!("CARGO_MANIFEST_DIR")).join("../recognition/tests/fixtures");
        let card = taphoa_recognition::edge::ModelCard::load(
            &fixtures.join("edge-models.json"),
            &fixtures,
        )
        .unwrap();
        let mut models = fake();
        models
            .register_edge(card, true, true, std::time::Duration::from_secs(1), 1)
            .unwrap();
        let app = Service::new(models, TOKEN, "cpu").unwrap().router();
        let capabilities: CapabilitiesResponse = response_v2(
            app.clone()
                .oneshot(
                    Request::get("/v2/capabilities")
                        .header(header::AUTHORIZATION, format!("Bearer {TOKEN}"))
                        .body(Body::empty())
                        .unwrap(),
                )
                .await
                .unwrap(),
        )
        .await;
        assert!(
            capabilities
                .models
                .iter()
                .any(|model| model.model_key == "fixture-detector@1" && model.dim == 0)
        );
        assert!(
            capabilities
                .models
                .iter()
                .any(|model| model.model_key == "fixture-embedder@1" && model.dim == 1152)
        );
        let response: ProposeEmbedResponse = response_v2(
            app.oneshot(request_v2(
                "/v2/propose-embed",
                &ProposeEmbedRequest {
                    image: photo(80, 40),
                    model_key: "fixture-embedder@1".into(),
                    max_proposals: 8,
                    max_extra_views: 0,
                    deadline_ms: 10000,
                },
            ))
            .await
            .unwrap(),
        )
        .await;
        assert_eq!(response.proposals.len(), 2);
        assert_eq!(response.proposals[0].bbox, [0., 0., 40., 40.]);
        assert_eq!(response.proposals[0].views[0].vector.len(), 1152);
    }

    #[tokio::test]
    async fn v2_discovers_models_and_returns_ordered_proposals_and_views() {
        let mut models = fake();
        models.segmenter = Some(Arc::new(taphoa_recognition::MockSegmenter {
            segments: (0..30)
                .map(|n| taphoa_recognition::Segment {
                    bbox: [n as f32, 0., 8., 8.],
                    score: 0.9,
                    area: 64,
                })
                .collect(),
        }));
        let app = Service::new(models, TOKEN, "cpu").unwrap().router();
        let capabilities = || Request::get("/v2/capabilities");
        assert_eq!(
            app.clone()
                .oneshot(capabilities().body(Body::empty()).unwrap())
                .await
                .unwrap()
                .status(),
            StatusCode::UNAUTHORIZED
        );
        let models: CapabilitiesResponse = response_v2(
            app.clone()
                .oneshot(
                    capabilities()
                        .header(header::AUTHORIZATION, format!("Bearer {TOKEN}"))
                        .body(Body::empty())
                        .unwrap(),
                )
                .await
                .unwrap(),
        )
        .await;
        assert_eq!(models.provider, "cpu");
        assert_eq!(
            models.models.iter().map(|m| m.dim).collect::<Vec<_>>(),
            [384, 768]
        );
        let model_key = models.models[1].model_key.clone();
        let response: ProposeEmbedResponse = response_v2(
            app.clone()
                .oneshot(request_v2(
                    "/v2/propose-embed",
                    &ProposeEmbedRequest {
                        image: photo(42, 10),
                        model_key: model_key.clone(),
                        max_proposals: 100,
                        max_extra_views: 100,
                        deadline_ms: 5000,
                    },
                ))
                .await
                .unwrap(),
        )
        .await;
        assert_eq!(response.model_key, model_key);
        assert_eq!(response.dim, 768);
        assert_eq!(response.proposals.len(), 24);
        for (n, proposal) in response.proposals.iter().enumerate() {
            assert_eq!(proposal.id, n as u32);
            assert_eq!(proposal.bbox[0], n as f32);
            assert_eq!(proposal.views.len(), 5);
            assert_eq!(proposal.views[0].kind, "primary");
            assert!(proposal.views.iter().all(|v| v.vector.len() == 768));
        }
        let mut request = EmbedViewsRequest {
            model_key: model_key.clone(),
            views: [("z", [0.5, 0., 0.5, 1.]), ("a", [2., 0., 2., 4.])]
                .into_iter()
                .map(|(id, bbox)| ViewInput {
                    id: id.into(),
                    bytes: photo(4, 4),
                    bbox: Some(bbox),
                    view_kind: "tight".into(),
                })
                .collect(),
            deadline_ms: 5000,
        };
        let response: EmbedViewsResponse = response_v2(
            app.clone()
                .oneshot(request_v2("/v2/embed-views", &request))
                .await
                .unwrap(),
        )
        .await;
        assert_eq!(response.model_key, model_key);
        assert_eq!(response.dim, 768);
        assert_eq!(
            response
                .vectors
                .iter()
                .map(|v| v.id.as_str())
                .collect::<Vec<_>>(),
            ["z", "a"]
        );
        assert_eq!(response.vectors[0].vector, response.vectors[1].vector);
        request.deadline_ms = 0;
        assert_eq!(
            app.clone()
                .oneshot(request_v2("/v2/embed-views", &request))
                .await
                .unwrap()
                .status(),
            StatusCode::GATEWAY_TIMEOUT
        );
        request.deadline_ms = 5000;
        request.views.clear();
        assert_eq!(
            app.clone()
                .oneshot(request_v2("/v2/embed-views", &request))
                .await
                .unwrap()
                .status(),
            StatusCode::BAD_REQUEST
        );
        request.model_key = "unknown".into();
        assert_eq!(
            app.oneshot(request_v2("/v2/embed-views", &request))
                .await
                .unwrap()
                .status(),
            StatusCode::BAD_REQUEST
        );
    }
    #[tokio::test]
    async fn auth_body_limit_validation_and_public_health() {
        assert!(Service::new(fake(), "short", "cpu").is_err());
        let service = Service::new(fake(), TOKEN, "cpu").unwrap();
        let app = service.router();
        let bytes = wire::encode(&ImageRequest { image: photo(2, 2) }).unwrap();
        for token in [None, Some("wrong")] {
            assert_eq!(
                app.clone()
                    .oneshot(request("/v1/segment", token, bytes.clone()))
                    .await
                    .unwrap()
                    .status(),
                StatusCode::UNAUTHORIZED
            );
        }
        assert_eq!(
            app.clone()
                .oneshot(request("/v1/segment", Some(TOKEN), bytes))
                .await
                .unwrap()
                .status(),
            StatusCode::OK
        );
        assert_eq!(
            app.clone()
                .oneshot(request("/v1/segment", Some(TOKEN), vec![0; BODY_LIMIT + 1]))
                .await
                .unwrap()
                .status(),
            StatusCode::PAYLOAD_TOO_LARGE
        );
        for image in [vec![0; 10], photo(4097, 1)] {
            assert_eq!(
                app.clone()
                    .oneshot(request(
                        "/v1/segment",
                        Some(TOKEN),
                        wire::encode(&ImageRequest { image }).unwrap()
                    ))
                    .await
                    .unwrap()
                    .status(),
                StatusCode::BAD_REQUEST
            );
        }
        let health = app
            .oneshot(Request::get("/healthz").body(Body::empty()).unwrap())
            .await
            .unwrap();
        let value: serde_json::Value =
            serde_json::from_slice(&to_bytes(health.into_body(), 1024).await.unwrap()).unwrap();
        assert_eq!(value.as_object().unwrap().len(), 4);
        assert_eq!(value["status"], "ready");
        assert_eq!(value["provider"], "cpu");
    }
    #[tokio::test]
    async fn saturated_admission_returns_retry_after_and_releases_on_cancel() {
        let service = Service::new(fake(), TOKEN, "cpu").unwrap();
        let permit = service
            .slots
            .clone()
            .acquire_many_owned((QUEUE_SIZE + 1) as u32)
            .await
            .unwrap();
        for request in [
            request("/v1/segment", Some(TOKEN), vec![]),
            request_v2("/v2/embed-views", &()),
        ] {
            let response = service.clone().router().oneshot(request).await.unwrap();
            assert_eq!(response.status(), StatusCode::SERVICE_UNAVAILABLE);
            assert_eq!(response.headers()[header::RETRY_AFTER], "1");
        }
        drop(permit);
        assert_eq!(service.slots.available_permits(), QUEUE_SIZE + 1);
    }
    #[tokio::test]
    async fn encoding_cache_is_bounded_and_unknown_expired_handles_are_distinct() {
        let mut engine = Engine {
            models: fake(),
            encodings: VecDeque::new(),
            fitter: PrototypeFitter::new(Provider::Cpu),
        };
        let bytes = wire::encode(&ImageRequest { image: photo(2, 2) }).unwrap();
        let first: EncodingResponse = unpack(&engine.run("encode", &bytes).unwrap()).unwrap();
        for _ in 0..ENCODING_LIMIT {
            engine.run("encode", &bytes).unwrap();
        }
        assert_eq!(engine.encodings.len(), ENCODING_LIMIT);
        let points = vec![taphoa_recognition::PointPrompt {
            x: 1.,
            y: 1.,
            label: 1,
        }];
        let gone = engine
            .run(
                "decode-points",
                &wire::encode(&PointsRequest {
                    handle: first.handle,
                    points: points.clone(),
                })
                .unwrap(),
            )
            .unwrap_err();
        assert_eq!((gone.0, gone.1), (StatusCode::GONE, "unknown_encoding"));
        let last = engine.encodings.back_mut().unwrap();
        last.created = Instant::now() - ENCODING_TTL;
        let handle = last.handle.clone();
        assert_eq!(
            engine
                .run(
                    "decode-points",
                    &wire::encode(&PointsRequest { handle, points }).unwrap()
                )
                .unwrap_err()
                .0,
            StatusCode::GONE
        );
        let bad = wire::encode(&CropsRequest {
            crops: vec![RgbCrop {
                width: u32::MAX,
                height: u32::MAX,
                pixels: vec![],
            }],
        })
        .unwrap();
        assert_eq!(
            engine.run("embed-crops", &bad).unwrap_err().0,
            StatusCode::BAD_REQUEST
        );
    }
}

#[cfg(test)]
mod lifecycle_tests {
    use super::*;
    use axum::{
        body::{Body, to_bytes},
        http::Request,
    };
    use tower::ServiceExt;
    const TOKEN: &str = "lifecycle-test-token-at-least-32-characters";
    fn request() -> Request<Body> {
        Request::post("/v1/segment")
            .header(header::AUTHORIZATION, format!("Bearer {TOKEN}"))
            .header(header::CONTENT_TYPE, CONTENT_TYPE)
            .body(Body::from(
                wire::encode(&ImageRequest {
                    image: crate::tests::photo(2, 2),
                })
                .unwrap(),
            ))
            .unwrap()
    }
    struct Panicking {
        calls: Arc<std::sync::atomic::AtomicUsize>,
        poison: Mutex<()>,
    }
    impl Segmenter for Panicking {
        fn segment(&self, _: &[u8]) -> Result<Vec<taphoa_recognition::Segment>, SegmentError> {
            self.calls.fetch_add(1, Ordering::SeqCst);
            let _lock = self.poison.lock().unwrap();
            panic!("intentional decoder panic");
        }
    }
    #[tokio::test]
    async fn panic_marks_unready_supervisor_fails_and_poisoned_model_is_never_reused() {
        let calls = Arc::new(std::sync::atomic::AtomicUsize::new(0));
        let mut models = crate::tests::fake();
        models.segmenter = Some(Arc::new(Panicking {
            calls: calls.clone(),
            poison: Mutex::new(()),
        }));
        let service = Service::new(models, TOKEN, "cpu").unwrap();
        let router = service.clone().router();
        assert_eq!(
            router.clone().oneshot(request()).await.unwrap().status(),
            StatusCode::SERVICE_UNAVAILABLE
        );
        let response = router
            .clone()
            .oneshot(Request::get("/healthz").body(Body::empty()).unwrap())
            .await
            .unwrap();
        assert_eq!(response.status(), StatusCode::SERVICE_UNAVAILABLE);
        let health: Health =
            serde_json::from_slice(&to_bytes(response.into_body(), 4096).await.unwrap()).unwrap();
        assert_eq!(health.status, "not_ready");
        assert!(
            service
                .supervise()
                .await
                .unwrap_err()
                .to_string()
                .contains("panicked")
        );
        assert_eq!(
            router.oneshot(request()).await.unwrap().status(),
            StatusCode::SERVICE_UNAVAILABLE
        );
        assert_eq!(calls.load(Ordering::SeqCst), 1);
    }
    #[tokio::test]
    async fn only_deliberate_shutdown_allows_a_clean_engine_exit() {
        let service = Service::new(crate::tests::fake(), TOKEN, "cpu").unwrap();
        service.sender.send(Command::Stop).await.unwrap();
        assert!(
            service
                .supervise()
                .await
                .unwrap_err()
                .to_string()
                .contains("unexpectedly")
        );
        let service = Service::new(crate::tests::fake(), TOKEN, "cpu").unwrap();
        service.stop_engine().await.unwrap();
        service.supervise().await.unwrap();
    }
    struct Cancellable {
        started: Arc<tokio::sync::Notify>,
        stopped: Arc<tokio::sync::Notify>,
        calls: std::sync::atomic::AtomicUsize,
    }
    impl Segmenter for Cancellable {
        fn segment(&self, _: &[u8]) -> Result<Vec<taphoa_recognition::Segment>, SegmentError> {
            panic!("controlled method required")
        }
        fn segment_with_control(
            &self,
            _: &[u8],
            control: &WorkControl,
        ) -> Result<Vec<taphoa_recognition::Segment>, SegmentError> {
            if self.calls.fetch_add(1, Ordering::SeqCst) > 0 {
                return Ok(Vec::new());
            }
            self.started.notify_one();
            loop {
                if let Err(error) = control.check() {
                    self.stopped.notify_one();
                    return Err(error.into());
                }
                std::thread::sleep(Duration::from_millis(1));
            }
        }
    }
    #[tokio::test]
    async fn abandoned_request_cancels_active_work_and_engine_accepts_next_job() {
        let started = Arc::new(tokio::sync::Notify::new());
        let stopped = Arc::new(tokio::sync::Notify::new());
        let mut models = crate::tests::fake();
        models.segmenter = Some(Arc::new(Cancellable {
            started: started.clone(),
            stopped: stopped.clone(),
            calls: std::sync::atomic::AtomicUsize::new(0),
        }));
        let service = Service::new(models, TOKEN, "cpu").unwrap();
        let router = service.clone().router();
        let pending = tokio::spawn(router.clone().oneshot(request()));
        tokio::time::timeout(Duration::from_secs(1), started.notified())
            .await
            .unwrap();
        pending.abort();
        let _ = pending.await;
        tokio::time::timeout(Duration::from_secs(1), stopped.notified())
            .await
            .unwrap();
        assert_eq!(
            router.oneshot(request()).await.unwrap().status(),
            StatusCode::OK
        );
        service.stop_engine().await.unwrap();
        service.supervise().await.unwrap();
    }
    struct TooDense;
    impl ReceiptOcr for TooDense {
        fn read_lines(&self, _: &[u8]) -> Result<Vec<taphoa_recognition::ocr::OcrLine>, OcrError> {
            panic!("worker must supply options")
        }
        fn read_lines_with_options(
            &self,
            _: &[u8],
            options: Option<&ReceiptOptions<'_>>,
        ) -> Result<Vec<taphoa_recognition::ocr::OcrLine>, OcrError> {
            let options = options.unwrap();
            assert_eq!(options.limits.unwrap().max_boxes, 512);
            assert!(options.control.is_some());
            Err(OcrError::LimitExceeded("too many detected text boxes"))
        }
    }
    #[tokio::test]
    async fn ocr_budget_rejection_is_a_distinct_client_error() {
        let mut models = crate::tests::fake();
        models.ocr = Some(Arc::new(TooDense));
        let service = Service::new(models, TOKEN, "cpu").unwrap();
        let mut request = request();
        *request.uri_mut() = "/v1/read-lines".parse().unwrap();
        let response = service.clone().router().oneshot(request).await.unwrap();
        assert_eq!(response.status(), StatusCode::UNPROCESSABLE_ENTITY);
        let error: ErrorResponse =
            wire::decode(&to_bytes(response.into_body(), 4096).await.unwrap()).unwrap();
        assert_eq!(error.code, "ocr_work_limit");
        assert!(service.alive.load(Ordering::Acquire));
    }
}
