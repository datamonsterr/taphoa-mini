use crate::edge;
use crate::error::Failure;
use axum::http::StatusCode;
use serde::Serialize;
use serde::de::DeserializeOwned;
use std::collections::{HashMap, VecDeque};
use std::sync::Arc;
use std::time::{Duration, Instant};
use taphoa_recognition::crop::{crop_with_padding, cutout, decode_limited};
use taphoa_recognition::edge::ModelArtifact;
use taphoa_recognition::finetune::{FinetuneError, PrototypeFitter};
use taphoa_recognition::ocr::{OcrError, OcrLimits, ReceiptOcr, ReceiptOptions, TextDetector};
use taphoa_recognition::wire::*;
use taphoa_recognition::work::WorkControl;
use taphoa_recognition::{Embedder, ImageEncoding, PointSegment, PointSegmenter, Segmenter, wire};

pub(super) const ENCODING_LIMIT: usize = 16;
pub(super) const ENCODING_TTL: Duration = Duration::from_secs(300);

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
pub(super) struct CachedEncoding {
    pub(super) handle: String,
    pub(super) created: Instant,
    encoding: Arc<ImageEncoding>,
}
pub(super) struct Engine {
    pub(super) models: Models,
    pub(super) encodings: VecDeque<CachedEncoding>,
    pub(super) fitter: PrototypeFitter,
}

pub(super) fn unpack<T: DeserializeOwned>(bytes: &[u8]) -> Result<T, Failure> {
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

    pub(super) fn propose_embed(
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

    pub(super) fn finetune_store(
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

    pub(super) fn embed_views(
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
    pub(super) fn run(&mut self, operation: &str, bytes: &[u8]) -> Result<Vec<u8>, Failure> {
        self.run_controlled(
            operation,
            bytes,
            &WorkControl::new(Instant::now() + crate::DEADLINE),
        )
    }
    pub(super) fn run_controlled(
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
