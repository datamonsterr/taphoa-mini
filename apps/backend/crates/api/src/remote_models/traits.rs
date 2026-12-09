use super::RemoteEncoding;
use super::RemoteModels;
use super::circuit::CallError;
use super::transport::{crops_per_request, transport_crops};
use std::sync::{Arc, Mutex};
use taphoa_recognition::ocr::{
    DocumentSignal, OcrError, OcrLine, ReceiptOcr, TextBox, TextDetector,
};
use taphoa_recognition::wire::*;
use taphoa_recognition::{
    EmbedError, Embedder, ImageEncoding, MaskedSegment, PointPrompt, PointSegment, PointSegmenter,
    Segment, SegmentError, Segmenter,
};

impl Segmenter for RemoteModels {
    fn model(&self) -> &str {
        self.edge_detector
            .as_ref()
            .map_or("mobilesam-onnx@1", |detector| detector.id.as_str())
    }

    fn supports_box_proposals(&self) -> bool {
        self.edge_detector.is_some()
    }

    fn segment(&self, image: &[u8]) -> Result<Vec<Segment>, SegmentError> {
        self.call(
            "segment",
            || {
                self.check_edge_detector()?;
                self.image("segment", image)
            },
            |local| {
                let model = self
                    .local_lease(local.model_segmenter())
                    .map_err(|_| Self::unavailable())?
                    .ok_or_else(Self::unavailable)?;
                crate::inference::segment(&*model, image)
            },
        )
    }

    fn segment_with_masks(
        &self,
        image: &[u8],
        control: Option<&taphoa_recognition::work::WorkControl>,
    ) -> Result<Vec<MaskedSegment>, SegmentError> {
        let control = control.cloned().or_else(taphoa_recognition::work::current);
        if let Some(control) = &control {
            control.check()?;
        }
        taphoa_recognition::work::scope(control.clone(), || {
            if self.edge_detector.is_some() {
                return self.segment(image).map(|segments| {
                    segments
                        .into_iter()
                        .map(|segment| (segment, None))
                        .collect()
                });
            }
            self.call(
                "segment-masks",
                || {
                    let masks: Vec<PointResponse> =
                        self.image("segment-masks", image)
                            .map_err(|error| match error {
                                CallError::Client(remote) if remote.status == 404 => {
                                    CallError::Unavailable("worker_mask_route")
                                }
                                other => other,
                            })?;
                    if masks.len() > 64 {
                        return Err(CallError::Unavailable("worker_mask_count"));
                    }
                    masks
                        .into_iter()
                        .map(|mask| {
                            let mask = mask
                                .into_segment()
                                .map_err(|_| CallError::Unavailable("worker_mask_shape"))?;
                            Ok((mask.segment, Some(mask.mask)))
                        })
                        .collect()
                },
                |local| {
                    let model = self
                        .local_lease(local.model_segmenter())
                        .map_err(|_| Self::unavailable())?
                        .ok_or_else(Self::unavailable)?;
                    model.segment_with_masks(image, control.as_ref())
                },
            )
        })
    }
}
impl Embedder for RemoteModels {
    fn model(&self) -> &str {
        &self.model
    }
    fn dim(&self) -> usize {
        self.dim
    }
    fn embed(&self, image: &[u8]) -> Result<Vec<f32>, EmbedError> {
        self.call(
            "embed",
            || self.single_embedding(image),
            |local| {
                let model = self
                    .local_lease(local.model_embedder())
                    .map_err(|_| Self::unavailable())?
                    .ok_or_else(Self::unavailable)?;
                self.check_local_embedding(&*model)?;
                crate::inference::embed(&*model, image)
            },
        )
    }
    fn embed_crops_with_control(
        &self,
        crops: &[image::RgbImage],
        control: &taphoa_recognition::work::WorkControl,
    ) -> Result<Vec<Vec<f32>>, EmbedError> {
        control.check()?;
        taphoa_recognition::work::scope(Some(control.clone()), || self.embed_crops(crops))
    }
    fn embed_crops(&self, crops: &[image::RgbImage]) -> Result<Vec<Vec<f32>>, EmbedError> {
        if crops.is_empty() {
            return Ok(Vec::new());
        }
        self.call(
            "embed-crops",
            || {
                let mut vectors = Vec::with_capacity(crops.len());
                // Resize before transport with the very same local tensor preprocessing.
                // Each request is a sequential worker round trip, so use as few as the
                // worker limits allow (see `crops_per_request`).
                for batch in crops.chunks(crops_per_request(self.side)) {
                    vectors.extend(self.embeddings(
                        "embed-crops",
                        &transport_crops(batch, self.side, self.crop_fill),
                    )?);
                }
                if vectors.len() != crops.len()
                    || vectors
                        .iter()
                        .any(|v| v.len() != self.dim || v.iter().any(|x| !x.is_finite()))
                {
                    return Err(CallError::Unavailable("worker_embedding_shape"));
                }
                Ok(vectors)
            },
            |local| {
                let model = self
                    .local_lease(local.model_embedder())
                    .map_err(|_| Self::unavailable())?
                    .ok_or_else(Self::unavailable)?;
                self.check_local_embedding(&*model)?;
                crate::inference::embed_crops(&*model, crops)
            },
        )
    }
}
impl PointSegmenter for RemoteModels {
    fn encode(&self, image: &[u8]) -> Result<Arc<ImageEncoding>, SegmentError> {
        let source: Arc<[u8]> = image.into();
        self.call(
            "encode",
            || {
                let response: EncodingResponse = self.image("encode", image)?;
                Ok(Arc::new(ImageEncoding::external(
                    response.width,
                    response.height,
                    Arc::new(RemoteEncoding {
                        image: source.clone(),
                        handle: Mutex::new(Some(response.handle)),
                        local: Mutex::new(None),
                    }),
                )))
            },
            |local| {
                let model = self
                    .local_lease(local.model_point_segmenter())
                    .map_err(|_| Self::unavailable())?
                    .ok_or_else(Self::unavailable)?;
                let encoding = model.encode(image)?;
                Ok(Arc::new(ImageEncoding::external(
                    encoding.width,
                    encoding.height,
                    Arc::new(RemoteEncoding {
                        image: source.clone(),
                        handle: Mutex::new(None),
                        local: Mutex::new(Some(encoding)),
                    }),
                )))
            },
        )
    }
    fn decode_points(
        &self,
        encoding: &ImageEncoding,
        points: &[PointPrompt],
    ) -> Result<PointSegment, SegmentError> {
        taphoa_recognition::validate_points(points, encoding.width, encoding.height)?;
        let state = encoding.external_state::<RemoteEncoding>();
        self.call(
            "decode-points",
            || {
                let state = state.ok_or(CallError::Unavailable("local_encoding"))?;
                let mut handle = state.handle.lock().unwrap_or_else(|e| e.into_inner());
                if handle.is_none() {
                    let response: EncodingResponse = self.image("encode", &state.image)?;
                    *handle = Some(response.handle);
                }
                let request = PointsRequest {
                    handle: handle.clone().unwrap(),
                    points: points.to_vec(),
                };
                let response: PointResponse = match self.request("decode-points", &request) {
                    Err(CallError::UnknownEncoding) => {
                        let response: EncodingResponse = self.image("encode", &state.image)?;
                        *handle = Some(response.handle.clone());
                        self.request(
                            "decode-points",
                            &PointsRequest {
                                handle: response.handle,
                                points: points.to_vec(),
                            },
                        )?
                    }
                    result => result?,
                };
                response
                    .into_segment()
                    .map_err(|_| CallError::Unavailable("worker_mask_shape"))
            },
            |local| {
                let model = self
                    .local_lease(local.model_point_segmenter())
                    .map_err(|_| Self::unavailable())?
                    .ok_or_else(Self::unavailable)?;
                match state {
                    Some(state) => {
                        let mut cached = state.local.lock().unwrap_or_else(|e| e.into_inner());
                        if cached.is_none() {
                            *cached = Some(model.encode(&state.image)?);
                        }
                        model.decode_points(cached.as_ref().unwrap(), points)
                    }
                    None => model.decode_points(encoding, points),
                }
            },
        )
    }
}
impl TextDetector for RemoteModels {
    fn detect(&self, image: &[u8]) -> Result<Vec<TextBox>, OcrError> {
        self.call(
            "detect-text",
            || self.image("detect-text", image),
            |local| {
                let model = self
                    .local_lease(local.model_text_detector())
                    .map_err(|_| Self::unavailable())?
                    .ok_or_else(Self::unavailable)?;
                model.detect(image)
            },
        )
    }
    fn document_signal(&self, image: &[u8]) -> Result<DocumentSignal, OcrError> {
        self.call(
            "document-signal",
            || self.image("document-signal", image),
            |local| {
                let model = self
                    .local_lease(local.model_text_detector())
                    .map_err(|_| Self::unavailable())?
                    .ok_or_else(Self::unavailable)?;
                model.document_signal(image)
            },
        )
    }
}
impl ReceiptOcr for RemoteModels {
    fn read_lines(&self, image: &[u8]) -> Result<Vec<OcrLine>, OcrError> {
        self.call(
            "read-lines",
            || self.image("read-lines", image),
            |local| {
                let model = self
                    .local_lease(local.model_receipt_ocr())
                    .map_err(|_| Self::unavailable())?
                    .ok_or_else(Self::unavailable)?;
                let control = taphoa_recognition::work::current();
                let mut options = taphoa_recognition::ocr::ReceiptOptions::bounded();
                options.control = control.as_ref();
                model.read_lines_with_options(image, Some(&options))
            },
        )
    }
}
