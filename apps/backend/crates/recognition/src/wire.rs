//! Worker wire format: bincode 1, fixed-width little-endian numbers, bounded decode and no
//! trailing bytes. Bytes use one byte each and f32 embeddings four bytes each.
//! Route and content type versions freeze their corresponding structs.
use crate::{PointPrompt, Segment};
use bincode::Options;
use serde::{Deserialize, Serialize, de::DeserializeOwned};

pub const CONTENT_TYPE: &str = "application/vnd.taphoa.inference.v1";
pub const CONTENT_TYPE_V2: &str = "application/vnd.taphoa.inference.v2";
pub const VERSION_V2: &str = "2";
pub const PROPOSAL_VIEW_KINDS: [&str; 5] = [
    "primary",
    "tight",
    "partial_left",
    "partial_right",
    "partial_center",
];
pub const BODY_LIMIT: usize = 10 * 1024 * 1024;
pub fn encode<T: Serialize>(value: &T) -> Result<Vec<u8>, String> {
    options().serialize(value).map_err(|e| e.to_string())
}
pub fn decode<T: DeserializeOwned>(bytes: &[u8]) -> Result<T, String> {
    options().deserialize(bytes).map_err(|e| e.to_string())
}
fn options() -> impl Options {
    bincode::DefaultOptions::new()
        .with_fixint_encoding()
        .with_little_endian()
        .with_limit(BODY_LIMIT as u64)
        .reject_trailing_bytes()
}
#[derive(Serialize, Deserialize)]
pub struct ImageRequest {
    pub image: Vec<u8>,
}
#[derive(Serialize, Deserialize)]
pub struct CropsRequest {
    pub crops: Vec<RgbCrop>,
}
#[derive(Serialize, Deserialize)]
pub struct RgbCrop {
    pub width: u32,
    pub height: u32,
    pub pixels: Vec<u8>,
}
#[derive(Serialize, Deserialize)]
pub struct EncodingResponse {
    pub handle: String,
    pub width: u32,
    pub height: u32,
}
#[derive(Serialize, Deserialize)]
pub struct PointsRequest {
    pub handle: String,
    pub points: Vec<PointPrompt>,
}
#[derive(Serialize, Deserialize)]
pub struct PointResponse {
    pub segment: Segment,
    pub width: u32,
    pub height: u32,
    /// Bit-packed, row-major binary mask, low bit first, ceil(width*height/8).
    pub mask: Vec<u8>,
}
impl PointResponse {
    pub fn from_segment(value: crate::PointSegment) -> Self {
        let mut mask =
            vec![0; (value.mask.width() as usize * value.mask.height() as usize).div_ceil(8)];
        for (i, p) in value.mask.as_raw().iter().enumerate() {
            if *p != 0 {
                mask[i / 8] |= 1 << (i % 8);
            }
        }
        Self {
            segment: value.segment,
            width: value.mask.width(),
            height: value.mask.height(),
            mask,
        }
    }
    pub fn into_segment(self) -> Result<crate::PointSegment, String> {
        if self.width == 0 || self.height == 0 || self.width > 1024 || self.height > 1024 {
            return Err("invalid mask dimensions".into());
        }
        let n = self.width as usize * self.height as usize;
        if self.mask.len() != n.div_ceil(8) {
            return Err("invalid mask length".into());
        }
        let pixels = (0..n)
            .map(|i| {
                if self.mask[i / 8] & (1 << (i % 8)) != 0 {
                    255
                } else {
                    0
                }
            })
            .collect();
        Ok(crate::PointSegment {
            segment: self.segment,
            mask: image::GrayImage::from_raw(self.width, self.height, pixels)
                .ok_or("invalid mask")?,
        })
    }
}
#[derive(Debug, Serialize, Deserialize)]
pub struct ErrorResponse {
    pub code: String,
    pub message: String,
}
#[derive(Debug, Serialize, Deserialize)]
pub struct Health {
    pub status: String,
    pub provider: String,
    pub loaded: Vec<String>,
    pub version: String,
}

#[cfg(test)]
mod tests {
    use super::*;
    #[test]
    fn v2_embed_views_round_trip_preserves_input_order_and_bbox() {
        let request = EmbedViewsRequest {
            model_key: "siglip2".into(),
            views: vec![
                ViewInput {
                    id: "second".into(),
                    bytes: vec![1, 2, 3],
                    bbox: Some([0.1, 0.2, 0.3, 0.4]),
                    view_kind: "tight".into(),
                },
                ViewInput {
                    id: "first".into(),
                    bytes: vec![4],
                    bbox: None,
                    view_kind: "primary".into(),
                },
            ],
            deadline_ms: 500,
        };
        let decoded: EmbedViewsRequest = decode(&encode(&request).unwrap()).unwrap();
        assert_eq!(decoded.model_key, request.model_key);
        assert_eq!(decoded.deadline_ms, 500);
        assert_eq!(decoded.views[0].id, "second");
        assert_eq!(decoded.views[0].bytes, [1, 2, 3]);
        assert_eq!(decoded.views[0].bbox, request.views[0].bbox);
        assert_eq!(decoded.views[1].id, "first");
        assert!(decoded.views[1].bbox.is_none());
    }

    #[test]
    fn binary_lengths_and_mask_round_trip_are_bounded() {
        assert_eq!(encode(&vec![1.0f32; 384]).unwrap().len(), 8 + 384 * 4);
        assert!(decode::<ImageRequest>(&[255; 8]).is_err());
        let segment = crate::PointSegment {
            segment: Segment {
                bbox: [0., 0., 2., 2.],
                score: 1.,
                area: 3,
            },
            mask: image::GrayImage::from_raw(2, 2, vec![255, 0, 255, 255]).unwrap(),
        };
        let wire = PointResponse::from_segment(segment);
        assert_eq!(wire.mask, [13]);
        assert_eq!(
            wire.into_segment().unwrap().mask.as_raw(),
            &[255, 0, 255, 255]
        );
        let mut bytes = encode(&ImageRequest { image: vec![1, 2] }).unwrap();
        bytes.push(0);
        assert!(decode::<ImageRequest>(&bytes).is_err());
    }
}

/// A worker client error, or a retryable lack of both worker and local weights.
/// API callers retain its HTTP status instead of turning bad input into a 500.
#[derive(Debug, Clone, thiserror::Error)]
#[error("inference HTTP {status}: {message}")]
pub struct RemoteError {
    pub status: u16,
    pub message: String,
}

/// Preserve Embedder::model()/dim() across processes: differing EMBED_SIDE
/// settings must never mix incompatible reference/query embeddings.
#[derive(Serialize, Deserialize)]
pub struct EmbeddingResponse {
    pub model: String,
    pub dim: usize,
    pub vectors: Vec<Vec<f32>>,
}

pub const DETECTOR_CAPABILITY: &str = "xyxy-detector";

#[derive(Clone, Debug, Serialize, Deserialize)]
pub struct ModelCapability {
    pub model_key: String,
    pub dim: usize,
    pub checksum: String,
    pub preprocessing: String,
}

#[derive(Debug, Serialize, Deserialize)]
pub struct CapabilitiesResponse {
    pub version: String,
    pub provider: String,
    pub models: Vec<ModelCapability>,
}

#[derive(Debug, Serialize, Deserialize)]
pub struct ProposeEmbedRequest {
    pub image: Vec<u8>,
    pub model_key: String,
    pub max_proposals: usize,
    pub max_extra_views: usize,
    /// Time budget in milliseconds, including time spent in the worker queue.
    pub deadline_ms: u64,
}

#[derive(Debug, Serialize, Deserialize)]
pub struct ViewEmbedding {
    pub kind: String,
    pub vector: Vec<f32>,
}

#[derive(Debug, Serialize, Deserialize)]
pub struct ProposalViews {
    /// Zero-based position in the segmenter's proposal order.
    pub id: u32,
    /// Pixel coordinates in x, y, width, height order.
    pub bbox: [f32; 4],
    pub quality: f32,
    pub area: u32,
    pub views: Vec<ViewEmbedding>,
}

#[derive(Debug, Default, Serialize, Deserialize)]
pub struct TimingsMs {
    pub segment_ms: u64,
    pub embed_ms: u64,
    pub total_ms: u64,
}

#[derive(Debug, Serialize, Deserialize)]
pub struct ProposeEmbedResponse {
    pub model_key: String,
    pub dim: usize,
    pub proposals: Vec<ProposalViews>,
    pub timings: TimingsMs,
}

#[derive(Debug, Serialize, Deserialize)]
pub struct ViewInput {
    pub id: String,
    pub bytes: Vec<u8>,
    /// x, y, width, height. Values all within 0..=1 are normalized.
    pub bbox: Option<[f32; 4]>,
    pub view_kind: String,
}

#[derive(Debug, Serialize, Deserialize)]
pub struct EmbedViewsRequest {
    pub model_key: String,
    pub views: Vec<ViewInput>,
    /// Time budget in milliseconds, including time spent in the worker queue.
    pub deadline_ms: u64,
}

#[derive(Debug, Serialize, Deserialize)]
pub struct ViewVector {
    pub id: String,
    pub vector: Vec<f32>,
}

#[derive(Debug, Serialize, Deserialize)]
pub struct EmbedViewsResponse {
    pub model_key: String,
    pub dim: usize,
    pub vectors: Vec<ViewVector>,
    pub timings: TimingsMs,
}

/// A store-scoped fit assembled by the authenticated API. Negatives are the nearest
/// prototypes for other SKUs in the same gallery and embedding space.
#[derive(Serialize, Deserialize)]
pub struct FinetuneStoreRequest {
    pub model_key: String,
    pub dim: usize,
    pub positives: Vec<Vec<f32>>,
    pub negatives: Vec<Vec<f32>>,
    pub min_threshold: f32,
}

#[derive(Serialize, Deserialize)]
pub struct FinetuneStoreResponse {
    pub model_key: String,
    pub dim: usize,
    pub prototype: Vec<f32>,
    pub accept_threshold: f32,
    pub provider: String,
}

pub const FINETUNE_TIMEOUT_MS: u64 = 1_500;
