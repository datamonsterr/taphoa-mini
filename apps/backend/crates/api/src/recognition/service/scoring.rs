use super::super::bandit::{
    BanditContext, BanditDecision, BanditMode, BanditPolicy, PresentationAction,
};
use super::super::reranker::{self, CandidateFeatures, score_candidate};
use super::BlockedDetection;
use super::ProductInfo;
use super::ScanPurpose;
use crate::recognition::classify;
use crate::recognition::classify::{DedupeKey, MatchClass};
use crate::vector::{ScanSearch, VectorHit};
use image::GrayImage;
use image::imageops::FilterType;
use serde::{Deserialize, Serialize};
use std::collections::HashMap;
use uuid::Uuid;

#[derive(Default, Deserialize)]
struct StoreCooccurrence {
    store_cooccurrence: Vec<CooccurrencePair>,
}

#[derive(Deserialize)]
struct CooccurrencePair {
    products: [Uuid; 2],
    signal: f32,
}

const DETECTION_MASK_MAX_SIDE: u32 = 256;
const MAX_WEAK_UNKNOWN_DETECTIONS: usize = 8;
const STRONG_PROPOSAL_SCORE: f32 = 0.95;

/// The pipeline stores raw product references; the API never stores URLs.
#[derive(Debug, Clone, Serialize, Deserialize, PartialEq)]
pub(crate) struct CandidateSnapshot {
    pub product_id: Uuid,
    pub similarity: f32,
    pub name: Option<String>,
    pub price: i64,
    pub default_unit_id: Option<Uuid>,
}

/// Snapshot plus the presigning inputs captured at scan time.
#[derive(Debug, Clone)]
pub(crate) struct CandidateDisplay {
    pub snapshot: CandidateSnapshot,
    pub thumbnail_key: Option<String>,
}

#[derive(Debug)]
pub(crate) struct RatedDetection {
    pub bbox: [f32; 4],
    pub score: f32,
    pub area: u32,
    pub embedding: Vec<f32>,
    pub thumbnail: Vec<u8>,
    pub class: MatchClass,
    pub candidates: Vec<CandidateDisplay>,
    pub observation: ProposalObservation,
    pub system1_top_sim: f32,
    pub(super) mask: Option<GrayImage>,
}

pub(crate) fn candidate_displays(
    hits: &[crate::vector::VectorHit],
    products: &HashMap<Uuid, ProductInfo>,
) -> Vec<CandidateDisplay> {
    hits.iter()
        .filter_map(|hit| {
            let info = products.get(&hit.product_id)?;
            Some(CandidateDisplay {
                snapshot: CandidateSnapshot {
                    product_id: hit.product_id,
                    similarity: hit.similarity,
                    name: info.name.clone(),
                    price: info.price,
                    default_unit_id: info.unit_id,
                },
                thumbnail_key: info.thumbnail_key.clone(),
            })
        })
        .collect()
}

#[derive(Debug, Clone, Serialize)]
pub(super) struct ObservedCandidate {
    product_id: Uuid,
    similarity: f32,
    #[serde(flatten)]
    features: CandidateFeatures,
    rerank_score: Option<f32>,
}

#[derive(Debug, Clone, Serialize)]
pub(super) struct PresentationMetadata {
    pub(super) context: BanditContext,
    #[serde(skip_serializing_if = "std::ops::Not::not")]
    pub(super) system1_selected: bool,
    #[serde(flatten)]
    pub(super) decision: BanditDecision,
}

#[derive(Debug, Clone)]
pub(crate) struct ProposalObservation {
    pub(super) candidates: Vec<ObservedCandidate>,
    pub(super) presentation: PresentationMetadata,
}

pub(crate) fn rate_detections(
    detections: Vec<BlockedDetection>,
    crop_geometry: Vec<f32>,
    mut search: ScanSearch,
    mut refined: Option<Vec<Vec<VectorHit>>>,
    display_limit: usize,
    purpose: ScanPurpose,
    config: classify::RecognitionConfig,
) -> Vec<RatedDetection> {
    let checkout = purpose == ScanPurpose::Checkout;
    let gates = search.catalog.gallery_acceptance;
    if gates.values().any(|sku| sku.suggest_only) {
        let eligible = |hit: &VectorHit| {
            gates
                .get(&hit.product_id)
                .is_none_or(|sku| !sku.suggest_only)
        };
        for (position, hits) in search.hits.iter_mut().enumerate() {
            let mut existing = hits.iter().filter(|&hit| eligible(hit));
            if let Some(top) = existing.next()
                && config.classify_candidate(
                    Some(top.similarity),
                    existing.next().map(|hit| hit.similarity),
                    !checkout,
                    gates.get(&top.product_id).copied(),
                ) == MatchClass::Matched
            {
                hits.retain(eligible);
                if let Some(refined) = refined.as_mut() {
                    refined[position].retain(eligible);
                }
            }
        }
    }
    let weights = search
        .catalog
        .weights
        .filter(|_| checkout)
        .unwrap_or_default();
    let cooccurrence: StoreCooccurrence = search
        .catalog
        .gates
        .take()
        .filter(|_| checkout)
        .and_then(|gates| serde_json::from_value(gates).ok())
        .unwrap_or_default();
    let mut signals = HashMap::<_, f32>::new();
    for pair in cooccurrence.store_cooccurrence {
        if pair.signal.is_finite() && pair.products[0] != pair.products[1] {
            let mut key = pair.products;
            key.sort_unstable();
            let signal = signals.entry(key).or_default();
            if pair.signal.abs() > signal.abs() {
                *signal = pair.signal;
            }
        }
    }
    let products: HashMap<_, _> = search
        .catalog
        .products
        .into_iter()
        .map(|entry| (entry.id, entry.info))
        .collect();

    // Fix basket evidence before applying any residual. Overlapping boxes may be duplicate proposals.
    let anchors: Vec<_> = search
        .hits
        .iter()
        .zip(&detections)
        .enumerate()
        .filter_map(|(position, (hits, detection))| {
            let top = hits.first()?;
            let class = config.classify_candidate(
                Some(top.similarity),
                hits.get(1).map(|hit| hit.similarity),
                !checkout,
                gates.get(&top.product_id).copied(),
            );
            (checkout && class == MatchClass::Matched && top.similarity >= config.match_floor)
                .then_some((position, detection.bbox, top.product_id, top.similarity))
        })
        .collect();
    let policy = search
        .catalog
        .bandit_config
        .take()
        .and_then(|config| serde_json::from_value::<BanditMode>(config).ok())
        .map_or_else(BanditPolicy::shadow_default, |mode| BanditPolicy { mode });

    detections
        .into_iter()
        .zip(crop_geometry)
        .zip(search.hits)
        .enumerate()
        .map(|(position, ((detection, crop_geometry), raw_hits))| {
            let refined = refined.as_ref().map_or(&raw_hits, |batch| &batch[position]);
            let other_anchors: Vec<_> = anchors
                .iter()
                .filter(|&&(anchor_position, bbox, _, _)| {
                    anchor_position != position
                        && taphoa_recognition::bbox_iou(bbox, detection.bbox) < 0.5
                })
                .collect();
            let [_, _, width, height] = detection.bbox;
            let visibility = (detection.area as f32 / (width * height).max(1.0)).clamp(0.0, 1.0);
            let features: Vec<_> = raw_hits
                .iter()
                .enumerate()
                .map(|(candidate, hit)| {
                    let view_agreement = refined
                        .iter()
                        .find(|view| view.product_id == hit.product_id)
                        .map_or(0.0, |view| view.similarity - hit.similarity);
                    let competing = raw_hits.get(usize::from(candidate == 0));
                    let store_cooccurrence = other_anchors
                        .iter()
                        .filter_map(|&&(_, _, other, _)| {
                            let mut key = [hit.product_id, other];
                            key.sort_unstable();
                            signals.get(&key).copied()
                        })
                        .max_by(|a, b| a.abs().total_cmp(&b.abs()))
                        .unwrap_or_default();
                    CandidateFeatures {
                        visual_similarity: hit.similarity,
                        visual_margin: competing
                            .map_or(1.0, |other| hit.similarity - other.similarity),
                        view_agreement,
                        proposal_quality: detection.score,
                        visible_area: visibility,
                        crop_geometry,
                        barcode_text_signal: 0.0,
                        store_cooccurrence,
                    }
                })
                .collect();
            let order = reranker::rerank_candidates(&weights, &features, config.match_floor);
            let score = |index| score_candidate(&weights, &features[index], config.match_floor);
            let top = order
                .first()
                .map(|&index| score(index))
                .filter(|score| score.is_finite());
            let runner = order.get(1).map(|&index| {
                let rank_score = score(index);
                if rank_score.is_finite() {
                    rank_score
                } else {
                    features[index].visual_similarity
                }
            });
            let class = config.classify_candidate(
                top,
                runner,
                !checkout,
                order
                    .first()
                    .and_then(|&index| gates.get(&raw_hits[index].product_id).copied()),
            );
            let context = BanditContext {
                top_score: top
                    .or_else(|| {
                        order
                            .first()
                            .map(|&index| features[index].visual_similarity)
                    })
                    .unwrap_or_default(),
                margin: top.zip(runner).map_or(1.0, |(top, runner)| top - runner),
                visibility,
                proposal_quality: detection.score,
                basket_confidence: other_anchors
                    .iter()
                    .map(|anchor| anchor.3)
                    .fold(0.0, f32::max)
                    .clamp(0.0, 1.0),
            };
            let baseline = match class {
                MatchClass::Matched => PresentationAction::Accept,
                MatchClass::Ambiguous => PresentationAction::Ask,
                MatchClass::Unknown => PresentationAction::Unknown,
            };
            let decision = policy.decide(context, baseline);
            let observed: Vec<_> = order
                .into_iter()
                .filter(|&index| products.contains_key(&raw_hits[index].product_id))
                .map(|index| {
                    let features = features[index];
                    let rank_score = score(index);
                    ObservedCandidate {
                        product_id: raw_hits[index].product_id,
                        similarity: features.visual_similarity + features.view_agreement,
                        features,
                        rerank_score: rank_score.is_finite().then_some(rank_score),
                    }
                })
                .collect();
            let display_hits: Vec<_> = observed
                .iter()
                .take(display_limit)
                .map(|candidate| VectorHit {
                    product_id: candidate.product_id,
                    similarity: candidate.similarity,
                })
                .collect();
            RatedDetection {
                bbox: detection.bbox,
                score: detection.score,
                area: detection.area,
                embedding: detection.embedding,
                thumbnail: detection.thumbnail,
                mask: detection.mask,
                class,
                system1_top_sim: raw_hits.first().map_or(0.0, |hit| hit.similarity),
                candidates: candidate_displays(&display_hits, &products),
                observation: ProposalObservation {
                    candidates: observed,
                    presentation: PresentationMetadata {
                        context,
                        decision,
                        system1_selected: false,
                    },
                },
            }
        })
        .collect()
}

/// Deduplicates against the baseline, then assigns mask pixels by segment confidence.
pub(crate) fn arrange_display_order(
    rated: Vec<RatedDetection>,
) -> (Vec<RatedDetection>, Vec<RatedDetection>) {
    let kept = classify::dedupe_with_masks(rated.iter().enumerate().collect(), |(_, d)| {
        (
            DedupeKey {
                score: d.score,
                bbox: d.bbox,
                top_product: d.candidates.first().map(|c| c.snapshot.product_id),
                class: d.class,
            },
            d.mask.as_ref().map(classify::DedupeMask::from_gray),
        )
    });
    // Use one output grid for all masks so each pixel can belong to only one detection.
    let mut occupied = kept
        .iter()
        .find_map(|(_, detection)| detection.mask.as_ref())
        .map(|mask| {
            let longest = mask.width().max(mask.height()).max(1);
            let scale = (f64::from(DETECTION_MASK_MAX_SIDE) / f64::from(longest)).min(1.0);
            GrayImage::new(
                (f64::from(mask.width()) * scale).round().max(1.0) as u32,
                (f64::from(mask.height()) * scale).round().max(1.0) as u32,
            )
        });
    let kept: Vec<_> = kept.into_iter().map(|(index, _)| index).collect();
    let mut rated: Vec<_> = rated.into_iter().map(Some).collect();
    let mut weak_unknowns = 0;
    let mut accepted = Vec::with_capacity(kept.len());
    for index in kept {
        let detection = rated[index].as_mut().unwrap();
        let weak_unknown =
            detection.class == MatchClass::Unknown && detection.score < STRONG_PROPOSAL_SCORE;
        if weak_unknown && weak_unknowns == MAX_WEAK_UNKNOWN_DETECTIONS {
            continue;
        }
        if let (Some(mask), Some(occupied)) = (&mut detection.mask, &mut occupied) {
            if mask.dimensions() != occupied.dimensions() {
                *mask = image::imageops::resize(
                    mask,
                    occupied.width(),
                    occupied.height(),
                    FilterType::Nearest,
                );
            }
            if !classify::subtract_mask_overlap(mask, occupied) {
                continue;
            }
        }
        weak_unknowns += usize::from(weak_unknown);
        detection.class = match detection.observation.presentation.decision.executed_action {
            PresentationAction::Accept => MatchClass::Matched,
            PresentationAction::Ask => MatchClass::Ambiguous,
            PresentationAction::Unknown => MatchClass::Unknown,
        };
        accepted.push(index);
    }
    let boxes: Vec<_> = accepted
        .iter()
        .map(|&index| rated[index].as_ref().unwrap().bbox)
        .collect();
    let displayed = classify::order_row_major(&boxes)
        .into_iter()
        .map(|index| rated[accepted[index]].take().unwrap())
        .collect();
    (displayed, rated.into_iter().flatten().collect())
}

impl RatedDetection {
    pub(in crate::recognition) fn apply_system1_choice(
        &mut self,
        candidate: CandidateDisplay,
        class: MatchClass,
    ) {
        self.candidates
            .retain(|vision| vision.snapshot.product_id != candidate.snapshot.product_id);
        self.candidates.insert(0, candidate);
        self.observation.presentation.system1_selected = true;
        self.set_system1_class(class);
    }

    pub(in crate::recognition) fn ask_system1_confirmation(&mut self) {
        self.set_system1_class(MatchClass::Ambiguous);
    }

    fn set_system1_class(&mut self, class: MatchClass) {
        self.class = class;
        let presentation = &mut self.observation.presentation.decision;
        (presentation.executed_action, presentation.feasible_actions) =
            if class == MatchClass::Matched {
                (PresentationAction::Accept, &[PresentationAction::Accept])
            } else {
                (PresentationAction::Ask, &[PresentationAction::Ask])
            };
        presentation.propensity = 1.0;
    }
}
