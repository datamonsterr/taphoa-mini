//! Model-card contract for box detection and pooled image embeddings.
use crate::{Segment, SegmentError, Segmenter, bbox_iou, crop, work::WorkControl};
use image::RgbImage;
use ort::{session::Session, value::Tensor};
use serde::Deserialize;
use sha2::{Digest, Sha256};
use std::{
    collections::HashMap,
    fs::File,
    io::{self, Read},
    path::{Path, PathBuf},
    sync::{LazyLock, Mutex},
    time::SystemTime,
};

pub fn ort_threads(value: Option<&str>) -> io::Result<usize> {
    value
        .unwrap_or("4")
        .parse::<usize>()
        .ok()
        .filter(|threads| *threads > 0)
        .ok_or_else(|| invalid("EDGE_ORT_THREADS must be a positive integer"))
}

pub const MAX_EMBEDDING_DIM: usize = 16_000;

fn default_max_batch() -> usize {
    8
}

#[derive(Clone, Debug, Deserialize)]
pub struct ModelCard {
    pub version: String,
    pub hf_revision: Option<String>,
    pub detector: DetectorSpec,
    pub embedder: EmbedderSpec,
}

#[derive(Clone, Debug, Deserialize)]
pub struct ModelArtifact {
    pub id: String,
    pub path: PathBuf,
    pub sha256: String,
    pub input_side: u32,
    pub letterbox_fill: LetterboxFill,
    pub mean: [f32; 3],
    pub std: [f32; 3],
}

#[derive(Clone, Copy, Debug, Deserialize)]
#[serde(untagged)]
pub enum LetterboxFill {
    Fixed([u8; 3]),
    Mean(MeanFill),
}

#[derive(Clone, Copy, Debug, Deserialize)]
#[serde(rename_all = "snake_case")]
pub enum MeanFill {
    Mean,
}

#[derive(Clone, Debug, Deserialize)]
pub struct DetectorSpec {
    #[serde(flatten)]
    pub model: ModelArtifact,
    #[serde(flatten)]
    post: Postprocess,
}

#[derive(Clone, Copy, Debug, Deserialize)]
struct Postprocess {
    #[serde(rename = "output_layout")]
    layout: OutputLayout,
    #[serde(default = "default_conf")]
    conf: f32,
    #[serde(default = "default_iou")]
    nms_iou: f32,
    #[serde(default = "default_max_detections")]
    max_detections: usize,
    #[serde(skip)]
    min_box_side: u32,
}

#[derive(Clone, Copy, Debug, Deserialize)]
#[serde(rename_all = "snake_case")]
enum OutputLayout {
    XyxyScoreCls,
    XyxyScore,
}

fn default_conf() -> f32 {
    0.50
}
fn default_iou() -> f32 {
    0.30
}
fn default_max_detections() -> usize {
    24
}

#[derive(Clone, Debug, Deserialize)]
pub struct EmbedderSpec {
    #[serde(flatten)]
    pub model: ModelArtifact,
    pub output_dim: usize,
    #[serde(default = "default_max_batch")]
    pub(crate) max_batch: usize,
}

fn invalid(message: impl Into<String>) -> io::Error {
    io::Error::new(io::ErrorKind::InvalidData, message.into())
}

impl ModelCard {
    pub fn load(path: &Path, model_dir: &Path) -> io::Result<Self> {
        Self::parse(&std::fs::read(path)?, model_dir)
    }

    pub fn parse(bytes: &[u8], model_dir: &Path) -> io::Result<Self> {
        let mut value: serde_json::Value = serde_json::from_slice(bytes)?;
        // The production detector input is 640 unless an export specifies another side.
        if let Some(detector) = value
            .get_mut("detector")
            .and_then(serde_json::Value::as_object_mut)
        {
            detector.entry("input_side").or_insert(640.into());
        }
        let min_box_side = value
            .pointer("/extra/min_box_side")
            .cloned()
            .map(serde_json::from_value)
            .transpose()?
            .unwrap_or(0);
        let mut card: Self = serde_json::from_value(value)?;
        card.detector.post.min_box_side = min_box_side;
        let post = card.detector.post;
        if card.version.trim().is_empty()
            || !(0. ..=1.).contains(&post.conf)
            || !(0. ..=1.).contains(&post.nms_iou)
            || !(1..=64).contains(&post.max_detections)
            || !(1..=MAX_EMBEDDING_DIM).contains(&card.embedder.output_dim)
            || card.detector.model.id == card.embedder.model.id
        {
            return Err(invalid("invalid edge model card"));
        }
        if !(1..=64).contains(&card.embedder.max_batch) {
            return Err(invalid("embedder.max_batch must be between 1 and 64"));
        }
        for model in [&mut card.detector.model, &mut card.embedder.model] {
            if model.id.is_empty()
                || model.id.len() > 128
                || !model
                    .id
                    .bytes()
                    .all(|c| c.is_ascii_alphanumeric() || b"@/_-.:+".contains(&c))
                || model.path.as_os_str().is_empty()
                || model.sha256.len() != 64
                || !model.sha256.bytes().all(|c| c.is_ascii_hexdigit())
                || !(1..=1024).contains(&model.input_side)
                || model.mean.iter().any(|v| !(0. ..=1.).contains(v))
                || model.std.iter().any(|v| !v.is_finite() || *v < 1e-6)
            {
                return Err(invalid(format!(
                    "invalid edge model specification for {:?}",
                    model.id
                )));
            }
            model.sha256.make_ascii_lowercase();
            model.path = model_dir.join(&model.path);
        }
        Ok(card)
    }
}

struct ArtifactDigest {
    size: u64,
    modified: SystemTime,
    sha256: String,
}

static VERIFIED_ARTIFACTS: LazyLock<Mutex<HashMap<PathBuf, ArtifactDigest>>> =
    LazyLock::new(|| Mutex::new(HashMap::new()));

impl ModelArtifact {
    pub fn fill(&self) -> [u8; 3] {
        match self.letterbox_fill {
            LetterboxFill::Fixed(rgb) => rgb,
            LetterboxFill::Mean(_) => self.mean.map(|v| (v * 255.).round() as u8),
        }
    }

    pub fn verify(&self) -> io::Result<()> {
        let mut cache = VERIFIED_ARTIFACTS
            .lock()
            .map_err(|_| io::Error::other("artifact verification lock poisoned"))?;
        let metadata = self.path.metadata()?;
        let size = metadata.len();
        let modified = metadata.modified()?;
        let actual = match cache.get(&self.path) {
            Some(entry) if entry.size == size && entry.modified == modified => entry,
            _ => {
                let sha256 = artifact_sha256(&self.path)?;
                let metadata = self.path.metadata()?;
                if metadata.len() != size || metadata.modified()? != modified {
                    return Err(invalid(
                        "model artifact changed during SHA-256 verification",
                    ));
                }
                cache
                    .entry(self.path.clone())
                    .insert_entry(ArtifactDigest {
                        size,
                        modified,
                        sha256,
                    })
                    .into_mut()
            }
        };
        if actual.sha256 != self.sha256 {
            return Err(invalid(format!(
                "SHA-256 mismatch for {} ({})",
                self.id,
                self.path.display()
            )));
        }
        Ok(())
    }
}

pub fn artifact_sha256(path: &Path) -> io::Result<String> {
    let mut file = File::open(path).map_err(|error| {
        io::Error::new(
            error.kind(),
            format!("open model {}: {error}", path.display()),
        )
    })?;
    let mut hash = Sha256::new();
    let mut buffer = [0u8; 32 * 1024];
    loop {
        let len = file.read(&mut buffer)?;
        if len == 0 {
            break;
        }
        hash.update(&buffer[..len]);
    }
    Ok(hash
        .finalize()
        .iter()
        .map(|byte| format!("{byte:02x}"))
        .collect())
}

pub struct XyxyDetector {
    session: Mutex<Session>,
    spec: DetectorSpec,
}

fn inference(error: impl std::fmt::Display) -> SegmentError {
    SegmentError::Inference(error.to_string())
}

impl XyxyDetector {
    pub fn load(spec: &DetectorSpec, threads: usize) -> Result<Self, SegmentError> {
        spec.model.verify().map_err(inference)?;
        let session = crate::embed::load_session(&spec.model.path, threads).map_err(inference)?;
        Ok(Self {
            session: Mutex::new(session),
            spec: spec.clone(),
        })
    }

    fn detect(
        &self,
        bytes: &[u8],
        control: Option<&WorkControl>,
    ) -> Result<Vec<Segment>, SegmentError> {
        crate::work::checkpoint(control)?;
        let image = crop::decode_limited(bytes)
            .map_err(SegmentError::InvalidImage)?
            .into_rgb8();
        let model = &self.spec.model;
        let side = model.input_side as usize;
        let geometry = Letterbox::new(&image, model.input_side);
        let mut pixels = vec![0.; 3 * side * side];
        let resized = geometry.resize(&image, image::imageops::FilterType::Triangle);
        crop::normalize_letterbox(
            &resized,
            &mut pixels,
            model.input_side,
            model.mean,
            model.std,
            model.fill(),
        );
        let mut session = self
            .session
            .lock()
            .map_err(|_| inference("detector lock poisoned"))?;
        crate::work::checkpoint(control)?;
        let output = session
            .run(ort::inputs![
                Tensor::from_array(([1, 3, side, side], pixels)).map_err(inference)?
            ])
            .map_err(inference)?;
        crate::work::checkpoint(control)?;
        let (_, tensor) = output
            .iter()
            .next()
            .ok_or_else(|| inference("missing detector output"))?;
        let (shape, data) = tensor.try_extract_tensor::<f32>().map_err(inference)?;
        decode(shape, data, &self.spec.post, geometry)
    }
}

impl Segmenter for XyxyDetector {
    fn model(&self) -> &str {
        &self.spec.model.id
    }

    fn supports_box_proposals(&self) -> bool {
        true
    }

    fn segment(&self, image: &[u8]) -> Result<Vec<Segment>, SegmentError> {
        self.detect(image, None)
    }

    fn segment_with_control(
        &self,
        image: &[u8],
        control: &WorkControl,
    ) -> Result<Vec<Segment>, SegmentError> {
        self.detect(image, Some(control))
    }
}

#[derive(Clone, Copy)]
pub(crate) struct Letterbox {
    size: [u32; 2],
    scale: f64,
    resized: [u32; 2],
    offset: [u32; 2],
}

impl Letterbox {
    pub(crate) fn new(image: &RgbImage, side: u32) -> Self {
        let size = [image.width(), image.height()];
        let scale = f64::from(side) / f64::from(image.width().max(image.height()));
        let resized = size.map(|n| (f64::from(n) * scale).round_ties_even().max(1.) as u32);
        Self {
            size,
            scale,
            resized,
            offset: resized.map(|n| (side - n) / 2),
        }
    }

    pub(crate) fn resize(&self, image: &RgbImage, filter: image::imageops::FilterType) -> RgbImage {
        let [width, height] = self.resized;
        image::imageops::resize(image, width, height, filter)
    }

    fn unproject(self, xyxy: [f32; 4]) -> [f64; 4] {
        let [x, y, x2, y2]: [f64; 4] = std::array::from_fn(|index| {
            let axis = index % 2;
            ((f64::from(xyxy[index]) - f64::from(self.offset[axis])) / self.scale)
                .clamp(0., f64::from(self.size[axis]))
        });
        [x, y, x2 - x, y2 - y]
    }
}

fn decode(
    shape: &[i64],
    data: &[f32],
    post: &Postprocess,
    geom: Letterbox,
) -> Result<Vec<Segment>, SegmentError> {
    let fields = match post.layout {
        OutputLayout::XyxyScoreCls => 6,
        OutputLayout::XyxyScore => 5,
    };
    if !matches!(shape, [1, rows, columns] if *columns == fields as i64 && usize::try_from(*rows).ok().and_then(|rows| rows.checked_mul(fields)) == Some(data.len()))
    {
        return Err(inference(format!(
            "unexpected detector output shape {shape:?}"
        )));
    }
    if data
        .chunks_exact(fields)
        .any(|row| !(0. ..=1.).contains(&row[4]))
    {
        return Err(inference("edge detector score must be in [0, 1]"));
    }
    let mut candidates: Vec<_> = data
        .chunks_exact(fields)
        .filter_map(|row| {
            let score = row[4];
            if score < post.conf || !row.iter().all(|v| v.is_finite()) {
                return None;
            }
            let bbox = geom.unproject([row[0], row[1], row[2], row[3]]);
            let min_side = f64::from(post.min_box_side);
            (bbox[2] > 0. && bbox[3] > 0. && bbox[2] >= min_side && bbox[3] >= min_side).then(
                || Segment {
                    bbox: bbox.map(|v| v as f32),
                    score,
                    area: (bbox[2] * bbox[3]).ceil() as u32,
                },
            )
        })
        .collect();
    candidates.sort_by(|a, b| b.score.total_cmp(&a.score));
    let mut kept: Vec<Segment> = Vec::with_capacity(post.max_detections);
    for candidate in candidates {
        if kept
            .iter()
            .all(|other| bbox_iou(other.bbox, candidate.bbox) <= post.nms_iou)
        {
            kept.push(candidate);
            if kept.len() == post.max_detections {
                break;
            }
        }
    }
    Ok(kept)
}

#[cfg(test)]
#[path = "edge_tests.rs"]
mod tests;
