//! Pure scan pipeline logic: thresholds, duplicate suppression, display order
//! and single-item selection. Deterministic and unit tested; `service` does I/O.
use anyhow::Context;
use serde::Serialize;
use taphoa_recognition::{Segment, bbox_iou};
use uuid::Uuid;

pub const DEFAULT_MATCH_THRESHOLD: f32 = 0.80;
pub const DEFAULT_MATCH_MARGIN: f32 = 0.05;
pub const DEFAULT_MATCH_FLOOR: f32 = 0.60;
pub const DEFAULT_DUPLICATE_THRESHOLD: f32 = 0.88;
pub const DEFAULT_MAX_DETECTIONS: usize = 24;
pub const DEFAULT_SECOND_PASS_BUDGET_MS: u64 = 350;

/// Two vertical centres less than this share of the smaller box height apart
/// land in the same display row.
const ROW_TOLERANCE_RATIO: f32 = 0.5;

pub const MATCH_THRESHOLD: &str = "MATCH_THRESHOLD";
pub const MATCH_MARGIN: &str = "MATCH_MARGIN";
pub const MATCH_FLOOR: &str = "MATCH_FLOOR";
pub const DUPLICATE_THRESHOLD: &str = "DUPLICATE_THRESHOLD";
pub const SCAN_MAX_DETECTIONS: &str = "SCAN_MAX_DETECTIONS";
pub const SECOND_PASS_BUDGET_MS: &str = "SECOND_PASS_BUDGET_MS";

#[derive(Debug, Clone, Copy, PartialEq)]
pub struct RecognitionConfig {
    pub match_threshold: f32,
    pub match_margin: f32,
    pub match_floor: f32,
    /// Enrollment runs the same classification with this threshold (C2).
    pub duplicate_threshold: f32,
    pub max_detections: usize,
    pub second_pass_budget_ms: u64,
}

#[derive(Clone, Copy)]
pub(super) struct GalleryAcceptance {
    pub accept_threshold: f32,
    pub suggest_only: bool,
}
impl Default for RecognitionConfig {
    fn default() -> Self {
        Self {
            match_threshold: DEFAULT_MATCH_THRESHOLD,
            match_margin: DEFAULT_MATCH_MARGIN,
            match_floor: DEFAULT_MATCH_FLOOR,
            duplicate_threshold: DEFAULT_DUPLICATE_THRESHOLD,
            max_detections: DEFAULT_MAX_DETECTIONS,
            second_pass_budget_ms: DEFAULT_SECOND_PASS_BUDGET_MS,
        }
    }
}
impl RecognitionConfig {
    pub(super) fn classify_candidate(
        self,
        top: Option<f32>,
        runner_up: Option<f32>,
        enrollment: bool,
        gallery: Option<GalleryAcceptance>,
    ) -> MatchClass {
        let threshold = if enrollment {
            gallery.map_or(self.duplicate_threshold, |sku| {
                self.duplicate_threshold.max(sku.accept_threshold)
            })
        } else {
            gallery.map_or(self.match_threshold, |sku| {
                sku.accept_threshold.max(self.match_floor)
            })
        };
        let class = classify(
            top,
            runner_up,
            threshold,
            self.match_margin,
            self.match_floor,
        );
        if class == MatchClass::Matched && gallery.is_some_and(|sku| sku.suggest_only) {
            MatchClass::Ambiguous
        } else {
            class
        }
    }

    pub fn for_model(model: &str) -> anyhow::Result<Self> {
        Ok(match model {
            "" | "dinov2" | "mock" => Self::default(),
            "siglip2" => Self {
                match_threshold: 0.8201577,
                match_margin: 0.07806492,
                match_floor: 0.7970497,
                duplicate_threshold: 0.97275853,
                ..Self::default()
            },
            "edge" => return Self::for_model("siglip2"),
            _ => anyhow::bail!(
                "EMBEDDER must be dinov2, siglip2 or edge (mock is for local/e2e only)"
            ),
        })
    }
    pub fn from_env() -> anyhow::Result<Self> {
        Self::from_lookup(|name| std::env::var(name).ok())
    }
    pub fn from_lookup(get: impl Fn(&str) -> Option<String>) -> anyhow::Result<Self> {
        let defaults = Self::for_model(get("EMBEDDER").as_deref().unwrap_or("dinov2"))?;
        let ratio = |name: &str, default: f32| -> anyhow::Result<f32> {
            match get(name) {
                None => Ok(default),
                Some(value) => {
                    let parsed: f32 = value
                        .parse()
                        .with_context(|| format!("{name} must be a number"))?;
                    anyhow::ensure!(
                        (0.0..=1.0).contains(&parsed),
                        "{name} must be within [0, 1]"
                    );
                    Ok(parsed)
                }
            }
        };
        let match_threshold = ratio(MATCH_THRESHOLD, defaults.match_threshold)?;
        let match_margin = ratio(MATCH_MARGIN, defaults.match_margin)?;
        let match_floor = ratio(MATCH_FLOOR, defaults.match_floor)?;
        let duplicate_threshold = ratio(DUPLICATE_THRESHOLD, defaults.duplicate_threshold)?;
        anyhow::ensure!(
            match_floor <= match_threshold,
            "{MATCH_FLOOR} must not exceed {MATCH_THRESHOLD}"
        );
        let max_detections = match get(SCAN_MAX_DETECTIONS) {
            None => defaults.max_detections,
            Some(value) => {
                let parsed: usize = value
                    .parse()
                    .with_context(|| format!("{SCAN_MAX_DETECTIONS} must be an integer"))?;
                anyhow::ensure!(parsed > 0, "{SCAN_MAX_DETECTIONS} must be positive");
                parsed
            }
        };
        let second_pass_budget_ms = get(SECOND_PASS_BUDGET_MS)
            .map(|value| {
                value
                    .parse()
                    .context("SECOND_PASS_BUDGET_MS must be a nonnegative integer")
            })
            .transpose()?
            .unwrap_or(defaults.second_pass_budget_ms);
        Ok(Self {
            match_threshold,
            match_margin,
            match_floor,
            duplicate_threshold,
            max_detections,
            second_pass_budget_ms,
        })
    }
}

/// Silence is a Rust keyword; the JSON field is renamed to `match`.
#[derive(Debug, Clone, Copy, PartialEq, Eq, Serialize)]
#[serde(rename_all = "lowercase")]
pub enum MatchClass {
    Matched,
    Ambiguous,
    Unknown,
}
impl std::fmt::Display for MatchClass {
    fn fmt(&self, formatter: &mut std::fmt::Formatter<'_>) -> std::fmt::Result {
        let name = match self {
            Self::Matched => "matched",
            Self::Ambiguous => "ambiguous",
            Self::Unknown => "unknown",
        };
        formatter.write_str(name)
    }
}

/// `matched`: top similarity reaches the threshold with the configured margin
/// over the runner-up; else `ambiguous`: at or above the floor; else `unknown`.
/// Runner-up `None` (single hit or empty list) satisfies the margin.
pub fn classify(
    top: Option<f32>,
    runner_up: Option<f32>,
    threshold: f32,
    margin: f32,
    floor: f32,
) -> MatchClass {
    let Some(score) = top else {
        return MatchClass::Unknown;
    };
    let clear = runner_up.is_none_or(|runner| score - runner >= margin);
    if score >= threshold && clear {
        MatchClass::Matched
    } else if score >= floor {
        MatchClass::Ambiguous
    } else {
        MatchClass::Unknown
    }
}

const DEDUPE_BOX_IOU_THRESHOLD: f32 = 0.5;
const DEDUPE_CONTAINMENT_THRESHOLD: f32 = 0.85;
const DEDUPE_MASK_IOU_THRESHOLD: f32 = 0.25;
const DEDUPE_MASK_CONTAINMENT_THRESHOLD: f32 = 0.50;

/// Segment confidence and the classification used for box-based deduplication.
#[derive(Debug, Clone, Copy, PartialEq)]
pub struct DedupeKey {
    pub score: f32,
    pub bbox: [f32; 4],
    pub top_product: Option<Uuid>,
    pub class: MatchClass,
}

/// Optional whole-frame binary mask (`0` = background, non-zero = foreground)
/// passed to [`dedupe_with_masks`].
#[derive(Debug, Clone, Copy, PartialEq, Eq)]
pub struct DedupeMask<'a> {
    pub width: u32,
    pub height: u32,
    pub pixels: &'a [u8],
}

impl<'a> DedupeMask<'a> {
    pub fn from_gray(mask: &'a image::GrayImage) -> Self {
        Self {
            width: mask.width(),
            height: mask.height(),
            pixels: mask.as_raw(),
        }
    }
}

fn valid_box(bbox: [f32; 4]) -> bool {
    bbox.iter().all(|v| v.is_finite()) && bbox[2] > 0.0 && bbox[3] > 0.0
}

fn bbox_containment(a: [f32; 4], b: [f32; 4]) -> f32 {
    if !valid_box(a) || !valid_box(b) {
        return 0.0;
    }
    let width = (a[0] + a[2]).min(b[0] + b[2]) - a[0].max(b[0]);
    let height = (a[1] + a[3]).min(b[1] + b[3]) - a[1].max(b[1]);
    let intersection = width.max(0.0) * height.max(0.0);
    let min_area = (a[2] * a[3]).min(b[2] * b[3]);
    if min_area > 0.0 {
        intersection / min_area
    } else {
        0.0
    }
}

fn masks_overlap(a: DedupeMask<'_>, b: DedupeMask<'_>) -> bool {
    if a.width == 0 || a.height == 0 || a.width != b.width || a.height != b.height {
        return false;
    }
    let Some(expected_len) = (a.width as usize).checked_mul(a.height as usize) else {
        return false;
    };
    if a.pixels.len() != expected_len || b.pixels.len() != expected_len {
        return false;
    }
    let mut intersection = 0_u64;
    let mut area_a = 0_u64;
    let mut area_b = 0_u64;
    for (&pa, &pb) in a.pixels.iter().zip(b.pixels.iter()) {
        let fa = pa != 0;
        let fb = pb != 0;
        area_a += u64::from(fa);
        area_b += u64::from(fb);
        intersection += u64::from(fa && fb);
    }
    intersection > 0
        && (intersection as f32 / (area_a + area_b - intersection) as f32
            >= DEDUPE_MASK_IOU_THRESHOLD
            || intersection as f32 / area_a.min(area_b) as f32 >= DEDUPE_MASK_CONTAINMENT_THRESHOLD)
}

/// Removes pixels already claimed by higher-scoring masks, then claims the
/// remaining foreground. Both images share one whole-photo pixel grid.
pub(super) fn subtract_mask_overlap(
    mask: &mut image::GrayImage,
    occupied: &mut image::GrayImage,
) -> bool {
    debug_assert_eq!(mask.dimensions(), occupied.dimensions());
    let mut nonempty = false;
    for (pixel, claimed) in mask.as_mut().iter_mut().zip(occupied.as_mut()) {
        if *claimed != 0 {
            *pixel = 0;
        } else if *pixel != 0 {
            *claimed = *pixel;
            nonempty = true;
        }
    }
    nonempty
}

pub fn dedupe_with_masks<T: Clone>(
    items: Vec<T>,
    key: impl Fn(&T) -> (DedupeKey, Option<DedupeMask<'_>>),
) -> Vec<T> {
    let entries: Vec<(DedupeKey, Option<DedupeMask<'_>>)> = items.iter().map(&key).collect();
    let mut order: Vec<usize> = (0..items.len()).collect();
    let by_score = |&a: &usize, &b: &usize| {
        entries[b]
            .0
            .score
            .total_cmp(&entries[a].0.score)
            .then_with(|| a.cmp(&b))
    };
    order.sort_unstable_by(by_score);
    let mut mask_kept: Vec<usize> = Vec::new();
    for index in order {
        if let Some(mask) = entries[index].1
            && mask_kept.iter().any(|&prior| {
                entries[prior]
                    .1
                    .is_some_and(|other| masks_overlap(mask, other))
            })
        {
            continue;
        }
        mask_kept.push(index);
    }

    // Preserve baseline match priority for the same-product box check.
    let is_matched = |index: usize| entries[index].0.class == MatchClass::Matched;
    mask_kept.sort_unstable_by(|&a, &b| {
        is_matched(b)
            .cmp(&is_matched(a))
            .then_with(|| by_score(&a, &b))
    });
    let mut kept: Vec<usize> = Vec::new();
    for index in mask_kept {
        let (entry, _) = entries[index];
        let known_product = entry
            .top_product
            .filter(|_| entry.class != MatchClass::Unknown);
        let duplicate = known_product.is_some_and(|product| {
            kept.iter().any(|&prior| {
                let (prior, _) = entries[prior];
                prior.class != MatchClass::Unknown
                    && prior.top_product == Some(product)
                    && (bbox_iou(prior.bbox, entry.bbox) > DEDUPE_BOX_IOU_THRESHOLD
                        || bbox_containment(prior.bbox, entry.bbox) > DEDUPE_CONTAINMENT_THRESHOLD)
            })
        });
        if !duplicate {
            kept.push(index);
        }
    }
    kept.sort_unstable_by(by_score);
    kept.into_iter().map(|index| items[index].clone()).collect()
}

pub fn dedupe<T: Clone>(items: Vec<T>, key: impl Fn(&T) -> DedupeKey) -> Vec<T> {
    dedupe_with_masks(items, |item| (key(item), None))
}

/// Row-major left-to-right display order: centres are grouped into rows
/// (vertical distance tolerance relative to box height), rows top-to-bottom,
/// items left-to-right. Returns the sequence of indexes in that order.
pub fn order_row_major(boxes: &[[f32; 4]]) -> Vec<usize> {
    let centre_y = |box_: &[f32; 4]| box_[1] + box_[3] / 2.0;
    let centre_x = |box_: &[f32; 4]| box_[0] + box_[2] / 2.0;
    let mut rows: Vec<Vec<usize>> = Vec::new();
    let mut sorted: Vec<usize> = (0..boxes.len()).collect();
    sorted.sort_by(|&a, &b| centre_y(&boxes[a]).total_cmp(&centre_y(&boxes[b])));
    for index in sorted {
        let height = boxes[index][3];
        if let Some(row) = rows.last_mut()
            && let Some(anchor) = row.first()
        {
            let (reference, reference_height) = (centre_y(&boxes[*anchor]), boxes[*anchor][3]);
            if centre_y(&boxes[index]) - reference
                <= ROW_TOLERANCE_RATIO * reference_height.min(height)
            {
                row.push(index);
                continue;
            }
        }
        rows.push(vec![index]);
    }
    rows.into_iter()
        .flat_map(|row| {
            let mut row = row;
            row.sort_by(|&a, &b| centre_x(&boxes[a]).total_cmp(&centre_x(&boxes[b])));
            row
        })
        .collect()
}

/// Whole-image box for `single` mode when no segment is found.
pub fn whole_image_box(width: u32, height: u32) -> Segment {
    Segment {
        bbox: [0.0, 0.0, width as f32, height as f32],
        score: 0.0,
        area: width.saturating_mul(height),
    }
}

/// `single` mode: the largest segment, weighted toward the image centre
/// (per architecture 5.3), or `None` when no candidate is usable.
pub fn pick_single(segments: &[Segment], width: u32, height: u32) -> Option<Segment> {
    let half_diagonal = ((f64::from(width) / 2.0).powi(2) + (f64::from(height) / 2.0).powi(2))
        .sqrt()
        .max(1.0);
    let centre_x = f64::from(width) / 2.0;
    let centre_y = f64::from(height) / 2.0;
    segments
        .iter()
        .filter(|segment| {
            segment.bbox.iter().all(|value| value.is_finite())
                && segment.bbox[2] > 0.0
                && segment.bbox[3] > 0.0
        })
        .cloned()
        .max_by(|a, b| {
            let weight = |segment: &Segment| {
                let (x, y) = (
                    f64::from(segment.bbox[0] + segment.bbox[2] / 2.0),
                    f64::from(segment.bbox[1] + segment.bbox[3] / 2.0),
                );
                let distance = ((x - centre_x).powi(2) + (y - centre_y).powi(2)).sqrt();
                // Mild centrality: pixel area stays the dominant signal, the
                // image-centre term breaks ties and near-ties.
                f64::from(segment.area) * (1.0 - 0.25 * distance / half_diagonal)
            };
            weight(a).total_cmp(&weight(b))
        })
}

#[cfg(test)]
mod tests {
    use super::*;

    fn test_config(threshold: f32, margin: f32, floor: f32) -> (f32, f32, f32) {
        (threshold, margin, floor)
    }

    #[test]
    fn classify_matches_only_up_to_threshold_with_margin() {
        let (t, m, f) = test_config(0.80, 0.05, 0.60);
        // No candidates at all is unknown.
        assert_eq!(classify(None, None, t, m, f), MatchClass::Unknown);
        // Boundary: exactly at threshold and margin is matched.
        assert_eq!(
            classify(Some(0.80), Some(0.75), t, m, f),
            MatchClass::Matched
        );
        assert_eq!(classify(Some(0.80), None, t, m, f), MatchClass::Matched);
        // Just inside the threshold and a hair under the margin is ambiguous.
        assert_eq!(classify(Some(0.799), None, t, m, f), MatchClass::Ambiguous);
        assert_eq!(
            classify(Some(0.80), Some(0.750_1), t, m, f),
            MatchClass::Ambiguous
        );
        // Ambiguous band reaches exactly to the floor.
        assert_eq!(classify(Some(0.60), None, t, m, f), MatchClass::Ambiguous);
        assert_eq!(classify(Some(0.599_9), None, t, m, f), MatchClass::Unknown);
        // A very negative runner-up keeps margin satisfied.
        assert_eq!(
            classify(Some(0.9), Some(-1.0), t, m, f),
            MatchClass::Matched
        );
        // Enrollment-style threshold (duplicate check).
        assert_eq!(classify(Some(0.88), None, 0.88, m, f), MatchClass::Matched);
        assert_eq!(
            classify(Some(0.879_9), None, 0.88, m, f),
            MatchClass::Ambiguous
        );
        // A zero margin config does not demote equal runner-ups.
        assert_eq!(
            classify(Some(0.9), Some(0.9), t, 0.0, f),
            MatchClass::Matched
        );
    }

    #[test]
    fn checkout_uses_calibrated_threshold_without_bypassing_replay() {
        let config = RecognitionConfig::default();
        let accepts_at = |accept_threshold, suggest_only| GalleryAcceptance {
            accept_threshold,
            suggest_only,
        };
        assert_eq!(
            config.classify_candidate(Some(0.75), None, false, Some(accepts_at(0.72, false))),
            MatchClass::Matched,
        );
        assert_eq!(
            config.classify_candidate(Some(0.90), None, false, Some(accepts_at(0.72, true))),
            MatchClass::Ambiguous,
        );
        assert_eq!(
            config.classify_candidate(Some(0.75), None, true, Some(accepts_at(0.72, false))),
            MatchClass::Ambiguous,
        );
        assert_eq!(
            config.classify_candidate(Some(0.75), Some(0.71), false, Some(accepts_at(0.72, false))),
            MatchClass::Ambiguous,
        );
    }

    #[test]
    fn config_env_parsing_validates_ranges() {
        let defaults = RecognitionConfig::from_lookup(|_| None).unwrap();
        assert_eq!(
            defaults,
            RecognitionConfig {
                match_threshold: 0.80,
                match_margin: 0.05,
                match_floor: 0.60,
                duplicate_threshold: 0.88,
                max_detections: 24,
                second_pass_budget_ms: 350,
            }
        );
        let parsed = RecognitionConfig::from_lookup(|name| match name {
            MATCH_THRESHOLD => Some("0.9".into()),
            MATCH_MARGIN => Some("0.2".into()),
            MATCH_FLOOR => Some("0.7".into()),
            DUPLICATE_THRESHOLD => Some("0.95".into()),
            SCAN_MAX_DETECTIONS => Some("3".into()),
            SECOND_PASS_BUDGET_MS => Some("0".into()),
            _ => None,
        })
        .unwrap();
        assert_eq!(parsed.match_threshold, 0.9);
        assert_eq!(parsed.match_margin, 0.2);
        assert_eq!(parsed.match_floor, 0.7);
        assert_eq!(parsed.duplicate_threshold, 0.95);
        assert_eq!(parsed.max_detections, 3);
        assert_eq!(parsed.second_pass_budget_ms, 0);
        for (name, value) in [
            (MATCH_THRESHOLD, "1.01"),
            (MATCH_THRESHOLD, "-0.1"),
            (MATCH_THRESHOLD, "abc"),
            (MATCH_MARGIN, "-0.01"),
            (MATCH_MARGIN, "1.01"),
            (MATCH_FLOOR, "1.1"),
            (DUPLICATE_THRESHOLD, "2"),
            (SECOND_PASS_BUDGET_MS, "-1"),
        ] {
            assert!(
                RecognitionConfig::from_lookup(|key| (key == name).then(|| value.into())).is_err(),
                "{name}={value} must be rejected"
            );
        }
        // Floor above threshold is rejected.
        assert!(
            RecognitionConfig::from_lookup(|name| match name {
                MATCH_THRESHOLD => Some("0.5".into()),
                MATCH_FLOOR => Some("0.9".into()),
                _ => None,
            })
            .is_err()
        );
    }

    #[test]
    fn recognition_defaults_follow_selected_model_and_keep_env_overrides() {
        let default_cfg = RecognitionConfig::from_lookup(|_| None).unwrap();
        let dino =
            RecognitionConfig::from_lookup(|name| (name == "EMBEDDER").then(|| "dinov2".into()))
                .unwrap();
        assert_eq!(default_cfg, dino);
        assert_eq!(default_cfg.match_threshold, 0.80);
        assert_eq!(default_cfg.duplicate_threshold, 0.88);

        let siglip =
            RecognitionConfig::from_lookup(|name| (name == "EMBEDDER").then(|| "siglip2".into()))
                .unwrap();
        assert_ne!(
            siglip, dino,
            "different score distributions require different model defaults"
        );
        assert_eq!(siglip.match_threshold, 0.8201577);
        assert_eq!(siglip.duplicate_threshold, 0.97275853);

        let mock = RecognitionConfig::for_model("mock").unwrap();
        assert_eq!(
            (
                mock.match_threshold,
                mock.match_margin,
                mock.match_floor,
                mock.duplicate_threshold
            ),
            (0.8, 0.05, 0.6, 0.88)
        );
        assert!(
            RecognitionConfig::from_lookup(|key| (key == "EMBEDDER").then(|| "typo".into()))
                .is_err()
        );

        // Env var overrides work for both models
        for model in ["dinov2", "siglip2"] {
            let configured = RecognitionConfig::from_lookup(|name| match name {
                "EMBEDDER" => Some(model.into()),
                MATCH_THRESHOLD => Some("0.93".into()),
                MATCH_MARGIN => Some("0.02".into()),
                MATCH_FLOOR => Some("0.8".into()),
                DUPLICATE_THRESHOLD => Some("0.96".into()),
                _ => None,
            })
            .unwrap();
            assert_eq!(configured.match_threshold, 0.93);
            assert_eq!(configured.match_margin, 0.02);
            assert_eq!(configured.match_floor, 0.8);
            assert_eq!(configured.duplicate_threshold, 0.96);
        }
    }

    fn segment(bbox: [f32; 4], score: f32, area: u32) -> Segment {
        Segment { bbox, score, area }
    }

    #[test]
    fn pick_single_weights_area_toward_the_image_centre() {
        let segments = vec![
            segment([0., 0., 100., 100.], 0.9, 10_000),
            segment([150., 0., 100., 100.], 0.8, 10_000),
        ];
        // Same area; the central one wins (image 300x100).
        let picked = pick_single(&segments, 300, 100).unwrap();
        assert_eq!(picked.bbox, [150., 0., 100., 100.]);
        // A much larger area wins over centrality.
        let big = vec![
            segment([0., 0., 100., 100.], 0.9, 10_000),
            segment([120., 0., 140., 90.], 0.8, 8_000),
        ];
        let picked = pick_single(&big, 300, 100).unwrap();
        assert_eq!(picked.bbox, [0., 0., 100., 100.]);
        // Empty or unusable segments have no pick; the caller falls back.
        assert!(pick_single(&[], 300, 100).is_none());
        assert!(pick_single(&[segment([0., 0., 0., 0.], 0.9, 0)], 300, 100).is_none());
        // Whole-image fallback box.
        assert_eq!(whole_image_box(800, 200).bbox, [0., 0., 800., 200.]);
        assert_eq!(whole_image_box(800, 200).area, 160_000);
        assert_eq!(whole_image_box(800, 200).score, 0.0);
    }

    #[test]
    fn order_row_major_sorts_rows_top_to_bottom_and_columns_left_to_right() {
        // (x, y) of 60 px boxes: one top row and one bottom row.
        let boxes: [[f32; 4]; 5] = [
            [120., 20., 60., 60.],
            [0., 30., 60., 60.],
            [60., 110., 60., 60.],
            [180., 25., 60., 60.],
            [10., 110., 60., 60.],
        ];
        // Rows: top (y≈50) boxes 0,1,3 reading left-to-right 1,0,3; bottom
        // (y≈140) boxes 2,4 reading left-to-right 4,2.
        assert_eq!(order_row_major(&boxes), vec![1, 0, 3, 4, 2]);
    }

    #[test]
    fn row_tolerance_keeps_staggered_boxes_in_one_row() {
        // Vertically staggered but within half the smaller box height: one row.
        let boxes: [[f32; 4]; 2] = [[0., 0., 100., 100.], [120., 40., 100., 60.]];
        assert_eq!(order_row_major(&boxes), vec![0, 1]);
        // Beyond the tolerance: separate rows, top row first.
        let boxes: [[f32; 4]; 2] = [[0., 0., 100., 100.], [120., 60., 100., 60.]];
        assert_eq!(order_row_major(&boxes), vec![0, 1]);
        // Same two boxes again, but the bottom row sits to the left: rows are
        // still read top-to-bottom, left-to-right.
        let boxes: [[f32; 4]; 2] = [[120., 0., 100., 60.], [0., 60., 60., 60.]];
        assert_eq!(order_row_major(&boxes), vec![0, 1]);
    }

    fn dedupe_key(
        score: f32,
        bbox: [f32; 4],
        product: Option<Uuid>,
        class: MatchClass,
    ) -> DedupeKey {
        DedupeKey {
            score,
            bbox,
            top_product: product,
            class,
        }
    }

    #[test]
    fn dedupe_drops_repeats_of_one_product_beyond_half_iou() {
        let product = Uuid::new_v4();
        let other = Uuid::new_v4();
        // (score, bbox, top product, class); index order is unrelated to score.
        let keys = vec![
            dedupe_key(
                0.9,
                [0., 0., 100., 100.],
                Some(product),
                MatchClass::Matched,
            ),
            dedupe_key(
                0.8,
                [10., 10., 90., 90.],
                Some(product),
                MatchClass::Matched,
            ),
            dedupe_key(
                0.7,
                [200., 0., 10., 10.],
                Some(other),
                MatchClass::Ambiguous,
            ),
            dedupe_key(0.6, [31., 31., 100., 100.], None, MatchClass::Unknown),
        ];
        let kept = dedupe(keys.clone(), |key| *key);
        assert_eq!(kept, vec![keys[0], keys[2], keys[3]]);
    }

    #[test]
    fn dedupe_keeps_overlap_of_different_products_and_unknowns() {
        let product = Uuid::new_v4();
        let keys = vec![
            // Same box, different top products: both stay. `unknown` items
            // (no top product) are never dropped as duplicates.
            dedupe_key(
                0.9,
                [0., 0., 100., 100.],
                Some(product),
                MatchClass::Matched,
            ),
            dedupe_key(0.8, [1., 1., 100., 100.], None, MatchClass::Unknown),
            dedupe_key(0.5, [2., 2., 100., 100.], None, MatchClass::Unknown),
        ];
        let kept = dedupe(keys.clone(), |key| *key);
        assert_eq!(kept.len(), 3);
    }

    #[test]
    fn dedupe_orders_results_by_score_descending() {
        let a = Uuid::new_v4();
        let b = Uuid::new_v4();
        let keys = vec![
            dedupe_key(0.55, [0., 0., 1., 1.], Some(a), MatchClass::Matched),
            dedupe_key(0.95, [5., 5., 1., 1.], Some(b), MatchClass::Matched),
            dedupe_key(0.75, [9., 9., 1., 1.], Some(a), MatchClass::Matched),
        ];
        let kept = dedupe(keys.clone(), |key| *key);
        assert_eq!(kept, vec![keys[1], keys[2], keys[0]]);
    }

    #[test]
    fn dedupe_suppresses_contained_partial_views_and_respects_boundary() {
        let product = Uuid::new_v4();
        let kept_full = dedupe_key(
            0.9,
            [0., 0., 100., 100.],
            Some(product),
            MatchClass::Matched,
        );
        // Fully contained small crop: IoU = 0.09 <= 0.5, containment = 1.0 > 0.85.
        let inner = dedupe_key(
            0.8,
            [10., 10., 30., 30.],
            Some(product),
            MatchClass::Matched,
        );
        // Mostly contained ambiguous crop: inter = 20*50 = 1000, min_area = 1100, containment ≈ 0.909 > 0.85.
        let mostly_inside = dedupe_key(
            0.75,
            [80., 10., 22., 50.],
            Some(product),
            MatchClass::Ambiguous,
        );
        // Exact boundary 0.85: inter = 17*50 = 850, min_area = 1000, containment = 0.85 <= 0.85 -> kept.
        let at_boundary = dedupe_key(
            0.7,
            [83., 10., 20., 50.],
            Some(product),
            MatchClass::Matched,
        );

        let kept = dedupe(vec![kept_full, inner, mostly_inside, at_boundary], |key| {
            *key
        });
        assert_eq!(kept, vec![kept_full, at_boundary]);

        // Symmetry when the smaller inner crop scores higher than the enclosing box.
        let inner_stronger = dedupe_key(
            0.95,
            [10., 10., 30., 30.],
            Some(product),
            MatchClass::Matched,
        );
        let outer_weaker = dedupe_key(
            0.85,
            [0., 0., 100., 100.],
            Some(product),
            MatchClass::Matched,
        );
        let kept = dedupe(vec![outer_weaker, inner_stronger], |key| *key);
        assert_eq!(kept, vec![inner_stronger]);
    }

    #[test]
    fn dedupe_preserves_adjacent_repeats_different_skus_and_unknowns_with_candidate() {
        let a = Uuid::new_v4();
        let b = Uuid::new_v4();
        // Unknown with highest segment score and candidate `Some(a)` must survive
        // AND must not suppress the real `Matched` detection of `a`.
        let unknown_with_candidate =
            dedupe_key(0.99, [0., 0., 100., 100.], Some(a), MatchClass::Unknown);
        let first_a = dedupe_key(0.95, [0., 0., 100., 100.], Some(a), MatchClass::Matched);
        // Adjacent repeated unit of `a`: slight overlap (IoU ≈ 0.053, containment = 0.10).
        let adjacent_a = dedupe_key(0.90, [90., 0., 100., 100.], Some(a), MatchClass::Matched);
        // Contained different SKU `b`: must survive.
        let nested_b = dedupe_key(0.85, [10., 10., 30., 30.], Some(b), MatchClass::Matched);

        let kept = dedupe(
            vec![unknown_with_candidate, first_a, adjacent_a, nested_b],
            |key| *key,
        );
        assert_eq!(
            kept,
            vec![unknown_with_candidate, first_a, adjacent_a, nested_b]
        );
    }

    #[derive(Clone)]
    struct MaskedDetection {
        key: DedupeKey,
        mask: Option<Vec<u8>>,
        dims: (u32, u32),
    }

    fn make_mask(width: u32, height: u32, coords: &[(u32, u32)]) -> Vec<u8> {
        let mut buf = vec![0u8; (width * height) as usize];
        for &(x, y) in coords {
            buf[(y * width + x) as usize] = 255;
        }
        buf
    }

    #[test]
    fn dedupe_with_masks_suppresses_matching_sku_beyond_half_mask_iou() {
        let product = Uuid::new_v4();
        // Box IoU = 36 / 92 ≈ 0.391 <= 0.5; containment = 36 / 64 = 0.5625 <= 0.85.
        let shared: Vec<(u32, u32)> = (2..6).flat_map(|y| (2..7).map(move |x| (x, y))).collect();
        let mut coords_a = shared.clone();
        coords_a.extend([(0, 0), (1, 0)]);
        let mut coords_b = shared;
        coords_b.extend([(8, 8), (9, 8)]);
        // Mask intersection = 20, union = 24 -> mask IoU = 20 / 24 ≈ 0.833 > 0.5.
        let det_a = MaskedDetection {
            key: dedupe_key(0.9, [0., 0., 8., 8.], Some(product), MatchClass::Matched),
            mask: Some(make_mask(10, 10, &coords_a)),
            dims: (10, 10),
        };
        let det_b = MaskedDetection {
            key: dedupe_key(0.8, [2., 2., 8., 8.], Some(product), MatchClass::Matched),
            mask: Some(make_mask(10, 10, &coords_b)),
            dims: (10, 10),
        };

        // Without masks, boxes alone are below both IoU (0.5) and containment (0.85).
        let kept_box_only = dedupe(vec![det_a.clone(), det_b.clone()], |d| d.key);
        assert_eq!(kept_box_only.len(), 2);

        // With masks, mask IoU > 0.5 suppresses the lower-scored duplicate.
        let kept_masked = dedupe_with_masks(vec![det_a, det_b], |d| {
            (
                d.key,
                d.mask.as_deref().map(|pixels| DedupeMask {
                    width: d.dims.0,
                    height: d.dims.1,
                    pixels,
                }),
            )
        });
        assert_eq!(kept_masked.len(), 1);
        assert_eq!(kept_masked[0].key.score, 0.9);
    }

    #[test]
    fn dedupe_with_masks_suppresses_at_inclusive_iou_or_containment_across_classes() {
        let mask = |columns: &[(u32, u32)]| {
            image::GrayImage::from_fn(16, 1, |x, _| {
                image::Luma([u8::from(
                    columns.iter().any(|&(lo, hi)| (lo..hi).contains(&x)),
                )])
            })
        };
        for (label, first, second) in [
            (
                "IoU 0.25, containment 0.4",
                mask(&[(0, 5)]),
                mask(&[(3, 8)]),
            ),
            (
                "containment 0.50, IoU < 0.25",
                mask(&[(0, 10)]),
                mask(&[(8, 12)]),
            ),
        ] {
            let strong = dedupe_key(0.95, [0., 0., 10., 1.], None, MatchClass::Unknown);
            let weak = dedupe_key(
                0.88,
                [3., 0., 9., 1.],
                Some(Uuid::new_v4()),
                MatchClass::Matched,
            );
            let kept = dedupe_with_masks(vec![(weak, &second), (strong, &first)], |(key, mask)| {
                (*key, Some(DedupeMask::from_gray(mask)))
            });
            assert_eq!(kept, [(strong, &first)], "{label}");
        }
    }

    #[test]
    fn dedupe_with_masks_preserves_candidates_with_insufficient_or_invalid_overlap() {
        let a = Uuid::new_v4();
        let b = Uuid::new_v4();
        let gray_a =
            image::GrayImage::from_raw(10, 10, make_mask(10, 10, &[(2, 2), (3, 2), (4, 2)]))
                .unwrap();
        let anchor = (
            dedupe_key(0.95, [0., 0., 8., 8.], Some(a), MatchClass::Matched),
            Some(DedupeMask::from_gray(&gray_a)),
        );

        let small_overlap = make_mask(10, 10, &[(4, 2), (5, 2), (6, 2)]);
        let mismatched = make_mask(5, 5, &[(2, 2), (3, 2), (4, 2)]);
        let empty = vec![0u8; 100];
        let malformed = vec![255u8; 3];

        for candidate in [
            (
                dedupe_key(0.90, [2., 2., 8., 8.], Some(a), MatchClass::Matched),
                Some(DedupeMask {
                    width: 10,
                    height: 10,
                    pixels: &small_overlap,
                }),
            ),
            (
                dedupe_key(0.85, [0., 0., 8., 8.], Some(b), MatchClass::Matched),
                Some(DedupeMask {
                    width: 10,
                    height: 10,
                    pixels: &small_overlap,
                }),
            ),
            (
                dedupe_key(0.80, [0., 0., 8., 8.], Some(a), MatchClass::Unknown),
                Some(DedupeMask {
                    width: 10,
                    height: 10,
                    pixels: &small_overlap,
                }),
            ),
            (
                dedupe_key(0.75, [2., 2., 8., 8.], Some(a), MatchClass::Matched),
                None,
            ),
            (
                dedupe_key(0.70, [2., 2., 8., 8.], Some(a), MatchClass::Matched),
                Some(DedupeMask {
                    width: 5,
                    height: 5,
                    pixels: &mismatched,
                }),
            ),
            (
                dedupe_key(0.65, [2., 2., 8., 8.], Some(a), MatchClass::Matched),
                Some(DedupeMask {
                    width: 10,
                    height: 10,
                    pixels: &empty,
                }),
            ),
            (
                dedupe_key(0.60, [2., 2., 8., 8.], Some(a), MatchClass::Matched),
                Some(DedupeMask {
                    width: 10,
                    height: 10,
                    pixels: &malformed,
                }),
            ),
        ] {
            let kept = dedupe_with_masks(vec![anchor, candidate], |item| *item);
            assert_eq!(
                kept.len(),
                2,
                "expected candidate {:?} to survive",
                candidate.0
            );
        }
    }
}
