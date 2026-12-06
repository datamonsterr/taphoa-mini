//! Quality and angle selection for multi-view product enrollment.
use crate::{PointPrompt, PointSegment, PointSegmenter, SegmentError, bbox_iou};
use image::{GrayImage, RgbImage, imageops::FilterType};

pub const MIN_PROFILE_VIEWS: usize = 3;
pub const MAX_PROFILE_VIEWS: usize = 6;
const DUPLICATE_SIMILARITY: f64 = 0.92;
const MIN_SHARPNESS: f32 = 20.0;

pub struct Foreground {
    pub segment: PointSegment,
    pub quality: FrameQuality,
}

/// Segment at the center of the visible portion of the submitted reference box.
pub fn segment_foreground(
    segmenter: &dyn PointSegmenter,
    bytes: &[u8],
    image: &RgbImage,
    bbox: [f32; 4],
) -> Result<Option<Foreground>, SegmentError> {
    let [x, y, w, h] = bbox;
    if bbox.iter().any(|v| !v.is_finite()) || w <= 0.0 || h <= 0.0 {
        return Ok(None);
    }
    let x0 = x.max(0.0);
    let y0 = y.max(0.0);
    let x1 = (x + w).min(image.width() as f32);
    let y1 = (y + h).min(image.height() as f32);
    if x1 <= x0 || y1 <= y0 {
        return Ok(None);
    }
    let encoding = segmenter.encode(bytes)?;
    let segment = segmenter.decode_points(
        &encoding,
        &[PointPrompt {
            x: (x0 + x1) * 0.5,
            y: (y0 + y1) * 0.5,
            label: 1,
        }],
    )?;
    let ratio = foreground_ratio(&segment.mask);
    if !relevant(ratio, segment.segment.score) || bbox_iou(bbox, segment.segment.bbox) <= 0.0 {
        return Ok(None);
    }
    let sharpness = foreground_sharpness(image, &segment.mask);
    let sam_score = segment.segment.score;
    Ok(is_sharp(sharpness).then_some(Foreground {
        segment,
        quality: FrameQuality {
            foreground_ratio: ratio,
            sam_score,
            sharpness,
        },
    }))
}

#[derive(Clone, Copy)]
pub struct Candidate<'a> {
    pub embedding: &'a [f32],
    pub quality: FrameQuality,
}

#[derive(Clone, Copy)]
pub struct FrameQuality {
    pub foreground_ratio: f32,
    pub sam_score: f32,
    /// Variance of the grayscale Laplacian inside the foreground mask.
    pub sharpness: f32,
}

#[derive(Debug, PartialEq)]
pub struct SelectedView {
    pub index: usize,
    pub quality: f32,
}

#[derive(Debug, Default, PartialEq)]
pub struct Selection {
    pub views: Vec<SelectedView>,
    pub rejected_quality: usize,
    pub rejected_similarity: usize,
    /// Highest pairwise cosine similarity among the selected views.
    pub max_similarity: Option<f32>,
}

#[derive(Debug, thiserror::Error)]
#[error("found {kept} distinct usable views, need at least {MIN_PROFILE_VIEWS}")]
pub struct InsufficientViews {
    pub kept: usize,
}

impl Selection {
    pub fn require_minimum(self) -> Result<Self, InsufficientViews> {
        if self.views.len() < MIN_PROFILE_VIEWS {
            return Err(InsufficientViews {
                kept: self.views.len(),
            });
        }
        Ok(self)
    }
}

/// Reject unusable frames, then pick distinct views from highest to lowest quality.
/// Equal quality preserves capture order. The caller decides how to handle a short profile.
pub fn select_distinct_angles(candidates: &[Candidate<'_>]) -> Selection {
    let mut ranked = Vec::new();
    let mut selection = Selection::default();
    for (index, candidate) in candidates.iter().enumerate() {
        let norm = candidate
            .embedding
            .iter()
            .map(|&x| f64::from(x).powi(2))
            .sum::<f64>()
            .sqrt();
        let FrameQuality {
            foreground_ratio,
            sam_score,
            sharpness,
        } = candidate.quality;
        if !relevant(foreground_ratio, sam_score)
            || !is_sharp(sharpness)
            || !norm.is_finite()
            || norm == 0.0
        {
            selection.rejected_quality += 1;
            continue;
        }
        // Bound the sharpness contribution so a noisy image cannot dominate by scale alone.
        let quality = sam_score.min(1.0) * (sharpness / (sharpness + 100.0));
        ranked.push((SelectedView { index, quality }, norm));
    }
    ranked.sort_by(|(a, _), (b, _)| b.quality.total_cmp(&a.quality));

    let mut kept = Vec::<(SelectedView, f64)>::new();
    for (view, norm) in ranked {
        let vector = candidates[view.index].embedding;
        if kept
            .first()
            .is_some_and(|(first, _)| vector.len() != candidates[first.index].embedding.len())
        {
            selection.rejected_quality += 1;
            continue;
        }
        let closest = kept
            .iter()
            .map(|(other, other_norm)| {
                let dot: f64 = vector
                    .iter()
                    .zip(candidates[other.index].embedding)
                    .map(|(&a, &b)| f64::from(a) * f64::from(b))
                    .sum();
                (dot / (norm * other_norm)).clamp(-1.0, 1.0)
            })
            .max_by(f64::total_cmp);
        if closest.is_some_and(|similarity| similarity >= DUPLICATE_SIMILARITY) {
            selection.rejected_similarity += 1;
            continue;
        }
        if kept.len() == MAX_PROFILE_VIEWS {
            continue;
        }
        if let Some(similarity) = closest {
            let similarity = similarity as f32;
            selection.max_similarity = Some(
                selection
                    .max_similarity
                    .map_or(similarity, |max| max.max(similarity)),
            );
        }
        kept.push((view, norm));
    }
    selection.views = kept.into_iter().map(|(view, _)| view).collect();
    selection
}

fn relevant(foreground_ratio: f32, sam_score: f32) -> bool {
    (0.04..=0.88).contains(&foreground_ratio) && sam_score.is_finite() && sam_score >= 0.80
}

fn is_sharp(sharpness: f32) -> bool {
    sharpness.is_finite() && sharpness >= MIN_SHARPNESS
}

/// Measure the actual mask, including low-resolution and legacy binary SAM masks.
fn foreground_ratio(mask: &GrayImage) -> f32 {
    let pixels = mask.as_raw();
    if pixels.is_empty() {
        return 0.0;
    }
    let threshold = mask_threshold(mask);
    let foreground = pixels.iter().filter(|&&value| value >= threshold).count();
    foreground as f32 / pixels.len() as f32
}

/// Measure foreground texture at a bounded resolution, excluding the mask boundary.
fn foreground_sharpness(image: &RgbImage, mask: &GrayImage) -> f32 {
    if mask.is_empty() || image.width() < 3 || image.height() < 3 {
        return 0.0;
    }
    let (w, h) = if image.width().max(image.height()) > 224 {
        crate::crop::fit_dimensions(image, 224)
    } else {
        image.dimensions()
    };
    let resized = image::imageops::resize(image, w, h, FilterType::Triangle);
    let gray = image::imageops::grayscale(&resized);
    let threshold = mask_threshold(mask);
    let mask = image::imageops::resize(mask, w, h, FilterType::Nearest);
    let mut sum = 0.0;
    let mut squared_sum = 0.0;
    let mut count = 0;
    for y in 1..h.saturating_sub(1) {
        for x in 1..w.saturating_sub(1) {
            let neighbors = [(x - 1, y), (x + 1, y), (x, y - 1), (x, y + 1)];
            if mask[(x, y)][0] < threshold || neighbors.iter().any(|&p| mask[p][0] < threshold) {
                continue;
            }
            let laplacian = neighbors
                .iter()
                .map(|&p| f64::from(gray[p][0]))
                .sum::<f64>()
                - 4.0 * f64::from(gray[(x, y)][0]);
            sum += laplacian;
            squared_sum += laplacian * laplacian;
            count += 1;
        }
    }
    if count == 0 {
        return 0.0;
    }
    let count = f64::from(count);
    (squared_sum / count - (sum / count).powi(2)).max(0.0) as f32
}

fn mask_threshold(mask: &GrayImage) -> u8 {
    if mask.as_raw().iter().all(|&value| value <= 1) {
        1
    } else {
        128
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    fn view(embedding: &[f32], sharpness: f32) -> Candidate<'_> {
        Candidate {
            embedding,
            quality: FrameQuality {
                foreground_ratio: 0.4,
                sam_score: 0.9,
                sharpness,
            },
        }
    }

    #[test]
    fn rejects_tiny_background_low_confidence_blurry_and_invalid_frames() {
        let good = view(&[1., 0.], 100.);
        let quality = good.quality;
        let mut cases: Vec<_> = [
            FrameQuality {
                foreground_ratio: 0.039,
                ..quality
            },
            FrameQuality {
                foreground_ratio: 0.881,
                ..quality
            },
            FrameQuality {
                sam_score: 0.799,
                ..quality
            },
            FrameQuality {
                sharpness: 0.,
                ..quality
            },
            FrameQuality {
                foreground_ratio: f32::NAN,
                ..quality
            },
        ]
        .into_iter()
        .map(|quality| Candidate { quality, ..good })
        .collect();
        cases.extend([
            Candidate {
                embedding: &[f32::INFINITY, 1.],
                ..good
            },
            Candidate {
                embedding: &[0., 0.],
                ..good
            },
            good,
        ]);
        let selection = select_distinct_angles(&cases);
        assert_eq!(
            selection.views.iter().map(|v| v.index).collect::<Vec<_>>(),
            [7]
        );
        assert_eq!(selection.rejected_quality, 7);
        assert_eq!(selection.max_similarity, None);
        assert_eq!(selection.require_minimum().unwrap_err().kept, 1);
    }

    #[test]
    fn keeps_inclusive_quality_boundaries_and_rejects_exact_similarity_threshold() {
        let first = view(&[1., 0., 0., 0.], MIN_SHARPNESS);
        let mut duplicate = view(&[23., 4., 4., 8.], MIN_SHARPNESS);
        let mut distinct = view(&[0., 1., 0., 0.], MIN_SHARPNESS);
        duplicate.quality.foreground_ratio = 0.04;
        distinct.quality.foreground_ratio = 0.88;
        distinct.quality.sam_score = 0.80;
        let selection = select_distinct_angles(&[first, duplicate, distinct]);
        assert_eq!(
            selection.views.iter().map(|v| v.index).collect::<Vec<_>>(),
            [0, 2]
        );
        assert_eq!(selection.rejected_quality, 0);
        assert_eq!(selection.rejected_similarity, 1);
    }

    #[test]
    fn ranks_by_quality_and_checks_similarity_against_every_kept_view() {
        let selection = select_distinct_angles(&[
            view(&[0., 10., 0.], 80.),
            view(&[0.96, 0., 0.28], 70.),
            view(&[1., 0., 0.], 95.),
            view(&[0., 0.98, 0.2], 60.),
            view(&[0.91, 0., 0.4146], 50.),
        ]);
        assert_eq!(
            selection.views.iter().map(|v| v.index).collect::<Vec<_>>(),
            [2, 0, 4]
        );
        assert!(
            selection
                .views
                .windows(2)
                .all(|pair| pair[0].quality > pair[1].quality)
        );
        assert_eq!(selection.rejected_similarity, 2);
        assert!((selection.max_similarity.unwrap() - 0.91).abs() < 0.001);
    }

    #[test]
    fn caps_profiles_and_preserves_input_order_for_equal_quality() {
        let embeddings: Vec<[f32; 8]> = (0..8)
            .map(|i| {
                let mut vector = [0.; 8];
                vector[i] = 1.;
                vector
            })
            .collect();
        let candidates: Vec<_> = embeddings.iter().map(|v| view(v, 90.)).collect();
        let selection = select_distinct_angles(&candidates);
        assert_eq!(
            selection.views.iter().map(|v| v.index).collect::<Vec<_>>(),
            (0..6).collect::<Vec<_>>()
        );
        assert_eq!(selection.max_similarity, Some(0.));
    }

    #[test]
    fn foreground_sharpness_ignores_background_texture() {
        let mask = GrayImage::from_fn(32, 32, |x, y| {
            image::Luma([u8::from((8..24).contains(&x) && (8..24).contains(&y))])
        });
        let mut image = RgbImage::from_fn(32, 32, |x, y| {
            image::Rgb(
                [if mask[(x, y)][0] == 1 {
                    80
                } else {
                    ((x + y) % 2 * 255) as u8
                }; 3],
            )
        });
        assert_eq!(foreground_ratio(&mask), 0.25);
        assert!(!is_sharp(foreground_sharpness(&image, &mask)));
        for y in 8..24 {
            for x in 8..24 {
                image[(x, y)] = image::Rgb([((x + y) % 2 * 255) as u8; 3]);
            }
        }
        assert!(is_sharp(foreground_sharpness(&image, &mask)));
    }
}
