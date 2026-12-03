//! Store-local pairwise ranking and immutable recognition policy revisions.
use super::{
    classify::{self, MatchClass, RecognitionConfig},
    feedback::{FeedbackEvent, FeedbackOp, FeedbackSource, resolve_effective_feedback},
    gallery_cache::MAX_PARTIAL_VIEW_BOOST,
};
use anyhow::{Result, ensure};
use chrono::{DateTime, Duration, Utc};
use serde::{Deserialize, Serialize};
use serde_json::Value;
use sqlx::{PgConnection, PgPool, Postgres, Transaction, types::Json};
use std::collections::{BTreeMap, HashMap, HashSet};
use uuid::Uuid;

pub const MAX_COOCCURRENCE_DELTA: f32 = 0.02;
pub const MIN_CORRECTIONS_FOR_REFIT: usize = 30;
pub const NIGHTLY_REFIT_HOURS: i64 = 24;
pub const MIN_INDEPENDENT_CORRECTIONS_FOR_PROTOTYPE: usize = 3;
pub const MAX_MACRO_RECALL_REGRESSION: f32 = 0.01;
pub const MAX_HARD_NEGATIVE_TAKEOVERS: usize = 0;
pub const MAX_FP_AUTO_ACCEPT_RATE: f32 = 0.01;
pub const FEATURE_SCHEMA_VERSION: i32 = 2;

const MAX_SKU_WEIGHT: f64 = 4.0;
const MAX_SESSION_WEIGHT: f64 = 2.0;
const L2_LAMBDA: f64 = 0.25;
const REFIT_STEPS: usize = 240;

#[derive(Debug, Default, Clone, Copy, PartialEq, Serialize, Deserialize)]
pub struct CandidateFeatures {
    pub visual_similarity: f32,
    pub visual_margin: f32,
    pub view_agreement: f32,
    pub proposal_quality: f32,
    pub visible_area: f32,
    pub crop_geometry: f32,
    pub barcode_text_signal: f32,
    pub store_cooccurrence: f32,
}

#[derive(Debug, Clone, Copy, PartialEq, Serialize, Deserialize)]
#[serde(default)]
pub struct RerankerWeights {
    pub visual_similarity: f32,
    pub visual_margin: f32,
    pub view_agreement: f32,
    pub proposal_quality: f32,
    pub visible_area: f32,
    pub crop_geometry: f32,
    pub barcode_text_signal: f32,
    pub store_cooccurrence: f32,
}

impl Default for RerankerWeights {
    fn default() -> Self {
        Self::global_prior()
    }
}

impl RerankerWeights {
    pub const fn global_prior() -> Self {
        Self {
            visual_similarity: 0.0,
            visual_margin: 0.0,
            // The initial view feature is the existing, bounded second-view boost.
            view_agreement: 1.0,
            proposal_quality: 0.0,
            visible_area: 0.0,
            crop_geometry: 0.0,
            barcode_text_signal: 0.0,
            store_cooccurrence: 0.0,
        }
    }
}

impl From<CandidateFeatures> for [f64; 8] {
    fn from(value: CandidateFeatures) -> Self {
        [
            f64::from(value.visual_similarity),
            f64::from(value.visual_margin),
            f64::from(value.view_agreement),
            f64::from(value.proposal_quality),
            f64::from(value.visible_area),
            f64::from(value.crop_geometry),
            f64::from(value.barcode_text_signal),
            f64::from(value.store_cooccurrence),
        ]
    }
}

impl From<RerankerWeights> for [f64; 8] {
    fn from(value: RerankerWeights) -> Self {
        [
            f64::from(value.visual_similarity),
            f64::from(value.visual_margin),
            f64::from(value.view_agreement),
            f64::from(value.proposal_quality),
            f64::from(value.visible_area),
            f64::from(value.crop_geometry),
            f64::from(value.barcode_text_signal),
            f64::from(value.store_cooccurrence),
        ]
    }
}

fn feature_score(weights: &[f64; 8], features: &[f64; 8]) -> (f64, [bool; 2]) {
    let partial_view = weights[2] * features[2];
    let view_cap = f64::from(MAX_PARTIAL_VIEW_BOOST);
    let cooccurrence = weights[7] * features[7];
    let context_cap = f64::from(MAX_COOCCURRENCE_DELTA);
    let residual: f64 = [0, 1, 3, 4, 5, 6]
        .into_iter()
        .map(|index| weights[index] * features[index])
        .sum();
    (
        features[0]
            + residual
            + partial_view.clamp(0.0, view_cap)
            + cooccurrence.clamp(-context_cap, context_cap),
        [
            (0.0..=view_cap).contains(&partial_view),
            cooccurrence.abs() <= context_cap,
        ],
    )
}

/// Ineligible products remain available as diagnostic candidates and sort below eligible ones.
pub fn score_candidate(
    weights: &RerankerWeights,
    features: &CandidateFeatures,
    match_floor: f32,
) -> f32 {
    if !match_floor.is_finite()
        || !features.visual_similarity.is_finite()
        || features.visual_similarity < match_floor
    {
        return f32::NEG_INFINITY;
    }
    let (score, _) = feature_score(&(*weights).into(), &(*features).into());
    let score = score as f32;
    if score.is_finite() {
        score
    } else {
        f32::NEG_INFINITY
    }
}

/// Returns source indices in score order, with visual similarity and input order breaking ties.
pub fn rerank_candidates(
    weights: &RerankerWeights,
    candidates: &[CandidateFeatures],
    match_floor: f32,
) -> Vec<usize> {
    let scores: Vec<_> = candidates
        .iter()
        .map(|features| score_candidate(weights, features, match_floor))
        .collect();
    let mut order: Vec<_> = (0..candidates.len()).collect();
    order.sort_by(|&a, &b| {
        scores[b].total_cmp(&scores[a]).then_with(|| {
            candidates[b]
                .visual_similarity
                .total_cmp(&candidates[a].visual_similarity)
        })
    });
    order
}

pub fn should_refit(
    localized_corrections_since_watermark: usize,
    elapsed_since_watermark: Duration,
) -> bool {
    localized_corrections_since_watermark >= MIN_CORRECTIONS_FOR_REFIT
        || (localized_corrections_since_watermark > 0
            && elapsed_since_watermark >= Duration::hours(NIGHTLY_REFIT_HOURS))
}

#[derive(Debug, Clone, Copy)]
pub struct PreferenceExample {
    pub winner_features: CandidateFeatures,
    pub loser_features: CandidateFeatures,
    pub weight: f32,
    pub sku_id: Uuid,
    pub session_id: Uuid,
}

/// Minimize weighted pairwise logistic loss with an L2 penalty around the global prior.
/// Scale each example by the tighter of its two group budgets before computing the loss.
pub fn fit_pairwise_reranker(examples: &[PreferenceExample]) -> RerankerWeights {
    let mut sku_totals = HashMap::<_, f64>::new();
    let mut session_totals = HashMap::<_, f64>::new();
    let examples: Vec<_> = examples
        .iter()
        .filter_map(|example| {
            let winner: [f64; 8] = example.winner_features.into();
            let loser: [f64; 8] = example.loser_features.into();
            let weight = f64::from(example.weight);
            if !weight.is_finite()
                || weight <= 0.0
                || !winner.iter().chain(&loser).all(|x| x.is_finite())
            {
                return None;
            }
            *sku_totals.entry(example.sku_id).or_default() += weight;
            *session_totals.entry(example.session_id).or_default() += weight;
            Some((example, winner, loser, weight))
        })
        .collect();
    let examples: Vec<_> = examples
        .into_iter()
        .map(|(example, winner, loser, weight)| {
            let scale = (MAX_SKU_WEIGHT / sku_totals[&example.sku_id])
                .min(MAX_SESSION_WEIGHT / session_totals[&example.session_id])
                .min(1.0);
            (winner, loser, weight * scale)
        })
        .collect();
    // Keep an isolated correction small even when it is the entire store dataset.
    let normalizer = examples
        .iter()
        .map(|(_, _, weight)| weight)
        .sum::<f64>()
        .max(MIN_CORRECTIONS_FOR_REFIT as f64);
    let prior: [f64; 8] = RerankerWeights::global_prior().into();
    let mut weights = prior;
    let curvature: f64 = examples
        .iter()
        .map(|(winner, loser, weight)| {
            let squared_norm: f64 = [0, 1, 3, 4, 5, 6]
                .into_iter()
                .map(|index| (winner[index] - loser[index]).powi(2))
                .sum();
            let view_norm = (winner[2].abs() + loser[2].abs()).powi(2);
            let cooccurrence_norm = (winner[7].abs() + loser[7].abs()).powi(2);
            weight * (squared_norm + view_norm + cooccurrence_norm)
        })
        .sum();
    let step = 1.0 / (2.0 * L2_LAMBDA + 0.25 * curvature / normalizer);
    for _ in 0..REFIT_STEPS {
        let mut gradient: [f64; 8] =
            std::array::from_fn(|index| 2.0 * L2_LAMBDA * (weights[index] - prior[index]));
        for (winner, loser, weight) in &examples {
            let (win_score, [win_view, win_cooccurrence]) = feature_score(&weights, winner);
            let (lose_score, [lose_view, lose_cooccurrence]) = feature_score(&weights, loser);
            let scale = weight / (normalizer * (1.0 + (win_score - lose_score).exp()));
            for index in [0, 1, 3, 4, 5, 6] {
                gradient[index] -= scale * (winner[index] - loser[index]);
            }
            let view_gradient = f64::from(win_view) * winner[2] - f64::from(lose_view) * loser[2];
            gradient[2] -= scale * view_gradient;
            let cooccurrence_gradient =
                f64::from(win_cooccurrence) * winner[7] - f64::from(lose_cooccurrence) * loser[7];
            gradient[7] -= scale * cooccurrence_gradient;
        }
        for index in 0..8 {
            weights[index] -= step * gradient[index];
        }
    }
    let [
        visual_similarity,
        visual_margin,
        view_agreement,
        proposal_quality,
        visible_area,
        crop_geometry,
        barcode_text_signal,
        store_cooccurrence,
    ] = weights.map(|weight| weight as f32);
    RerankerWeights {
        visual_similarity,
        visual_margin,
        view_agreement,
        proposal_quality,
        visible_area,
        crop_geometry,
        barcode_text_signal,
        store_cooccurrence,
    }
}

#[derive(Debug, Clone, Copy)]
pub struct PrototypeCorrection {
    pub scan_id: Uuid,
    pub session_id: Uuid,
    pub explicit: bool,
}

/// Require a matching of explicit corrections whose scan and session IDs are both distinct.
pub fn can_admit_checkout_prototype(corrections: &[PrototypeCorrection]) -> bool {
    fn match_scan(
        scan: Uuid,
        by_scan: &HashMap<Uuid, Vec<Uuid>>,
        matched: &mut HashMap<Uuid, Uuid>,
        visited: &mut HashSet<Uuid>,
    ) -> bool {
        for &session in &by_scan[&scan] {
            if visited.insert(session)
                && matched
                    .get(&session)
                    .copied()
                    .is_none_or(|previous| match_scan(previous, by_scan, matched, visited))
            {
                matched.insert(session, scan);
                return true;
            }
        }
        false
    }

    let mut by_scan = HashMap::<_, Vec<_>>::new();
    for correction in corrections.iter().filter(|correction| correction.explicit) {
        by_scan
            .entry(correction.scan_id)
            .or_default()
            .push(correction.session_id);
    }
    let mut matched = HashMap::new();
    for &scan in by_scan.keys() {
        if match_scan(scan, &by_scan, &mut matched, &mut HashSet::new())
            && matched.len() >= MIN_INDEPENDENT_CORRECTIONS_FOR_PROTOTYPE
        {
            return true;
        }
    }
    false
}

#[derive(Debug, Clone, PartialEq, Serialize, Deserialize)]
pub struct ReplayGateVerdict {
    pub passed: bool,
    pub macro_recall_delta: f32,
    pub hard_negative_takeovers: usize,
    pub fp_auto_accept_rate: f32,
    pub reasons: Vec<String>,
}

fn replay_reasons(delta: f32, takeovers: usize, fp_rate: f32) -> Vec<String> {
    let mut reasons = Vec::new();
    // Subtracting two f32 recalls incurs up to half a unit of absolute rounding error.
    if !(-MAX_MACRO_RECALL_REGRESSION - f32::EPSILON / 2.0..=1.0).contains(&delta) {
        reasons.push("macro recall fell by more than one percentage point or is invalid".into());
    }
    if takeovers > MAX_HARD_NEGATIVE_TAKEOVERS {
        reasons.push("new hard-negative takeovers".into());
    }
    if !(0.0..=MAX_FP_AUTO_ACCEPT_RATE).contains(&fp_rate) {
        reasons.push("false-positive auto-accept rate exceeds 1% or is invalid".into());
    }
    reasons
}

pub fn evaluate_replay_gate(
    baseline_macro_recall: f32,
    candidate_macro_recall: f32,
    hard_negative_takeovers: usize,
    fp_auto_accept_rate: f32,
) -> ReplayGateVerdict {
    let macro_recall_delta = if (0.0..=1.0).contains(&baseline_macro_recall)
        && (0.0..=1.0).contains(&candidate_macro_recall)
    {
        candidate_macro_recall - baseline_macro_recall
    } else {
        f32::NAN
    };
    let reasons = replay_reasons(
        macro_recall_delta,
        hard_negative_takeovers,
        fp_auto_accept_rate,
    );
    ReplayGateVerdict {
        passed: reasons.is_empty(),
        macro_recall_delta,
        hard_negative_takeovers,
        fp_auto_accept_rate,
        reasons,
    }
}

#[derive(Debug, Clone, Serialize)]
pub struct PrototypeAdmission {
    pub product_id: Uuid,
    pub eligible: bool,
}

#[derive(Debug, Clone, Serialize)]
pub struct PolicyEvaluation {
    pub replay_gate: ReplayGateVerdict,
    pub shadow_only: bool,
    pub training_pairs: usize,
    pub replay_positives: usize,
    pub replay_false_positives: usize,
    pub prototype_admission: Vec<PrototypeAdmission>,
}

#[derive(Debug, Clone, sqlx::FromRow)]
pub struct StoredPolicy {
    pub id: i64,
    pub parent_policy_id: Option<i64>,
    pub feature_schema_version: i32,
    #[sqlx(json)]
    pub weights: RerankerWeights,
    pub gates: Value,
    pub bandit_config: Value,
    pub feedback_watermark: Option<DateTime<Utc>>,
    pub eval_metrics: Value,
}

#[derive(Debug)]
pub enum RefitOutcome {
    Skipped,
    Rejected(PolicyEvaluation),
    Published(i64),
}

#[derive(Deserialize)]
struct ObservedCandidate {
    product_id: Uuid,
    #[serde(flatten)]
    features: CandidateFeatures,
}

#[derive(sqlx::FromRow)]
struct RefitObservation {
    proposal_id: Uuid,
    scan_id: Uuid,
    bbox: Vec<f32>,
    created_at: DateTime<Utc>,
    candidate_features: Value,
}

struct LabeledObservation {
    event: FeedbackEvent,
    observed_at: DateTime<Utc>,
    group: Uuid,
    expected: Option<Uuid>,
    candidates: Vec<ObservedCandidate>,
}

impl LabeledObservation {
    fn explicit(&self) -> bool {
        matches!(
            self.event.source,
            FeedbackSource::UiEdit | FeedbackSource::VoiceGlm
        ) && matches!(
            self.event.op,
            FeedbackOp::SwapSku | FeedbackOp::AddMissed | FeedbackOp::RemoveFp
        )
    }

    fn preferences(&self, floor: f32) -> impl Iterator<Item = PreferenceExample> + '_ {
        let winner = self.candidates.iter().find(|candidate| {
            self.expected == Some(candidate.product_id)
                && candidate.features.visual_similarity >= floor
        });
        self.candidates.iter().filter_map(move |loser| {
            let winner = winner?;
            (loser.product_id != winner.product_id && loser.features.visual_similarity >= floor)
                .then_some(PreferenceExample {
                    winner_features: winner.features,
                    loser_features: loser.features,
                    weight: self.event.weight,
                    sku_id: winner.product_id,
                    session_id: self.group,
                })
        })
    }

    fn replay(&self, weights: &RerankerWeights, config: RecognitionConfig) -> (Option<Uuid>, bool) {
        let features: Vec<_> = self
            .candidates
            .iter()
            .map(|candidate| candidate.features)
            .collect();
        let order = rerank_candidates(weights, &features, config.match_floor);
        let score = |index| score_candidate(weights, &features[index], config.match_floor);
        let top = order
            .first()
            .map(|&index| score(index))
            .filter(|value| value.is_finite());
        let runner = order.get(1).map(|&index| {
            let rank_score = score(index);
            if rank_score.is_finite() {
                rank_score
            } else {
                features[index].visual_similarity
            }
        });
        let accepted = classify::classify(
            top,
            runner,
            config.match_threshold,
            config.match_margin,
            config.match_floor,
        ) == MatchClass::Matched;
        (top.map(|_| self.candidates[order[0]].product_id), accepted)
    }
}

// Groups are connected components of scan and cart/sale IDs, including superseded events.
// This keeps every crop of a scan and every revision of a cart on the same side of replay.
fn feedback_groups(events: &[FeedbackEvent]) -> HashMap<Uuid, Uuid> {
    fn root(parents: &mut HashMap<Uuid, Uuid>, mut scan: Uuid) -> Uuid {
        while let Some(&parent) = parents.get(&scan) {
            if let Some(&grandparent) = parents.get(&parent) {
                parents.insert(scan, grandparent);
            }
            scan = parent;
        }
        scan
    }

    let mut parents = HashMap::new();
    let mut sessions = HashMap::new();
    for event in events {
        for session in [event.cart_id, event.sale_id].into_iter().flatten() {
            if let Some(previous) = sessions.insert(session, event.scan_id) {
                let previous = root(&mut parents, previous);
                let current = root(&mut parents, event.scan_id);
                if previous != current {
                    parents.insert(previous.max(current), previous.min(current));
                }
            }
        }
    }
    events
        .iter()
        .map(|event| (event.scan_id, root(&mut parents, event.scan_id)))
        .collect()
}

fn localized_labels(
    observations: Vec<RefitObservation>,
    mut events: Vec<FeedbackEvent>,
    products: &HashMap<Uuid, DateTime<Utc>>,
) -> Vec<LabeledObservation> {
    let by_proposal: HashMap<_, _> = observations
        .iter()
        .map(|observation| ((observation.scan_id, observation.proposal_id), observation))
        .collect();
    let mut by_box: HashMap<_, Option<Uuid>> = HashMap::new();
    let bbox_key = |bbox: &[f32]| {
        <[f32; 4]>::try_from(bbox)
            .ok()
            .map(|values| values.map(|v| if v == 0.0 { 0 } else { v.to_bits() }))
    };
    for observation in &observations {
        if let Some(bbox) = bbox_key(&observation.bbox) {
            by_box
                .entry((observation.scan_id, bbox))
                .and_modify(|proposal| *proposal = None)
                .or_insert(Some(observation.proposal_id));
        }
    }
    for event in &mut events {
        // Resolve exact, unambiguous boxes before edit history so bbox and proposal edits agree.
        if event.proposal_id.is_none()
            && let Some(bbox) = event.bbox.as_deref().and_then(bbox_key)
        {
            event.proposal_id = by_box.get(&(event.scan_id, bbox)).copied().flatten();
        }
    }

    let groups = feedback_groups(&events);
    resolve_effective_feedback(&events)
        .into_iter()
        .filter_map(|label| {
            let event = label.event;
            let observation = by_proposal.get(&(event.scan_id, event.proposal_id?))?;
            if event.created_at < observation.created_at
                || !event.weight.is_finite()
                || event.weight <= 0.0
            {
                return None;
            }
            let expected = match event.op {
                FeedbackOp::RemoveFp
                    if matches!(
                        event.source,
                        FeedbackSource::UiEdit | FeedbackSource::VoiceGlm
                    ) =>
                {
                    None
                }
                FeedbackOp::SwapSku | FeedbackOp::AddMissed | FeedbackOp::CheckoutConfirm => Some(
                    event
                        .to_product_id
                        .filter(|product| products.contains_key(product))?,
                ),
                _ => return None,
            };
            let mut candidates: Vec<ObservedCandidate> =
                serde_json::from_value(observation.candidate_features.clone()).ok()?;
            if !candidates.iter().all(|candidate| {
                let features: [f64; 8] = candidate.features.into();
                features.iter().all(|value| value.is_finite())
            }) {
                return None;
            }
            candidates.retain(|candidate| products.contains_key(&candidate.product_id));
            Some(LabeledObservation {
                group: groups[&event.scan_id],
                event,
                observed_at: observation.created_at,
                expected,
                candidates,
            })
        })
        .collect()
}

fn fit_and_replay(
    rows: &[LabeledObservation],
    products: &HashMap<Uuid, DateTime<Utc>>,
    baseline: RerankerWeights,
    watermark: Option<DateTime<Utc>>,
    now: DateTime<Utc>,
    config: RecognitionConfig,
) -> Option<(RerankerWeights, PolicyEvaluation)> {
    let is_recent = |row: &LabeledObservation| watermark.is_none_or(|at| row.event.created_at > at);
    let recent: Vec<_> = rows.iter().filter(|row| is_recent(row)).collect();
    let corrections = recent.iter().filter(|row| row.explicit()).count();
    let elapsed = watermark.map_or(Duration::MAX, |at| now - at);
    if !should_refit(corrections, elapsed) {
        return None;
    }

    let mut by_product: BTreeMap<_, Vec<_>> = BTreeMap::new();
    for row in rows.iter().filter(|row| row.explicit()) {
        if let Some(product_id) = row.expected {
            let evidence = by_product.entry(product_id).or_default();
            if let Some(session_id) = row.event.cart_id.or(row.event.sale_id) {
                evidence.push(PrototypeCorrection {
                    scan_id: row.event.scan_id,
                    session_id,
                    explicit: true,
                });
            }
        }
    }
    let prototype_admission = by_product
        .into_iter()
        .map(|(product_id, evidence)| PrototypeAdmission {
            product_id,
            eligible: can_admit_checkout_prototype(&evidence),
        })
        .collect();

    let old_sku_cutoff = watermark
        .or_else(|| recent.iter().map(|row| row.observed_at).min())
        .unwrap_or(now);
    let replayable = |row: &&LabeledObservation| {
        !row.candidates.is_empty()
            && row
                .expected
                .is_none_or(|product| products[&product] <= old_sku_cutoff)
    };
    let training_groups: HashSet<_> = recent
        .iter()
        .filter(|row| row.preferences(config.match_floor).next().is_some())
        .map(|row| row.group)
        .collect();
    let mut replay: Vec<_> = rows
        .iter()
        .filter(|row| !is_recent(row) && !training_groups.contains(&row.group))
        .filter(replayable)
        .collect();
    let mut holdout_groups = HashSet::new();
    // Cold starts and thin historical data reserve whole groups before fitting.
    // Pick the oldest available example of each missing class without scoring it.
    for positive in [true, false] {
        if !replay.iter().any(|row| row.expected.is_some() == positive)
            && let Some(row) = recent
                .iter()
                .copied()
                .filter(replayable)
                .filter(|row| row.expected.is_some() == positive)
                .min_by_key(|row| (row.observed_at, row.event.event_id))
        {
            holdout_groups.insert(row.group);
        }
    }
    replay.extend(
        rows.iter()
            .filter(|row| holdout_groups.contains(&row.group))
            .filter(|row| {
                !replay
                    .iter()
                    .any(|previous| previous.event.event_id == row.event.event_id)
            })
            .filter(replayable)
            .collect::<Vec<_>>(),
    );

    let examples: Vec<_> = recent
        .iter()
        .filter(|row| !holdout_groups.contains(&row.group))
        .flat_map(|row| row.preferences(config.match_floor))
        .collect();
    let mut weights = baseline;
    let replay_positives = replay.iter().filter(|row| row.expected.is_some()).count();
    let replay_false_positives = replay.len() - replay_positives;
    let mut verdict = evaluate_replay_gate(0.0, 0.0, 0, 0.0);
    if examples.is_empty() {
        verdict.reasons.push("no pairwise training examples".into());
    }
    if replay_positives == 0 || replay_false_positives == 0 {
        verdict.reasons.push(
            "insufficient independent replay (requires old-SKU and false-positive examples)".into(),
        );
    }
    if verdict.reasons.is_empty() {
        weights = fit_pairwise_reranker(&examples);
        verdict = replay_verdict(&replay, &baseline, &weights, config);
    }
    verdict.passed = verdict.reasons.is_empty();
    Some((
        weights,
        PolicyEvaluation {
            replay_gate: verdict,
            shadow_only: false,
            training_pairs: examples.len(),
            replay_positives,
            replay_false_positives,
            prototype_admission,
        },
    ))
}

fn replay_verdict(
    replay: &[&LabeledObservation],
    baseline: &RerankerWeights,
    candidate: &RerankerWeights,
    config: RecognitionConfig,
) -> ReplayGateVerdict {
    let mut per_sku = BTreeMap::<_, [usize; 3]>::new();
    let mut hard_negative_takeovers = 0;
    let mut false_positives = 0;
    let mut auto_accepted_false_positives = 0;
    for row in replay {
        let (old_top, old_accept) = row.replay(baseline, config);
        let (new_top, new_accept) = row.replay(candidate, config);
        if let Some(expected) = row.expected {
            let [total, old_correct, new_correct] = per_sku.entry(expected).or_default();
            *total += 1;
            *old_correct += usize::from(old_top == Some(expected));
            *new_correct += usize::from(new_top == Some(expected));
            hard_negative_takeovers += usize::from(
                new_top.is_some()
                    && new_top != Some(expected)
                    && (old_top == Some(expected)
                        || new_accept && (!old_accept || old_top != new_top)),
            );
        } else {
            false_positives += 1;
            auto_accepted_false_positives += usize::from(new_accept);
        }
    }
    let macro_recall = |index: usize| {
        per_sku
            .values()
            .map(|counts| counts[index] as f64 / counts[0] as f64)
            .sum::<f64>() as f32
            / per_sku.len() as f32
    };
    evaluate_replay_gate(
        macro_recall(1),
        macro_recall(2),
        hard_negative_takeovers,
        auto_accepted_false_positives as f32 / false_positives as f32,
    )
}

/// Fit one checkout policy from retained feedback and publish only after independent replay.
/// The state row serializes the entire read/fit/publish cycle against concurrent refits and rollback.
pub async fn run_store_policy_refit(
    pool: &PgPool,
    store_id: Uuid,
    model_key: &str,
    now: DateTime<Utc>,
) -> Result<RefitOutcome> {
    let mut tx = pool.begin().await?;
    sqlx::query(
        "INSERT INTO recognition_store_state (store_id, model_key) VALUES ($1, $2)
                 ON CONFLICT (store_id, model_key) DO NOTHING",
    )
    .bind(store_id)
    .bind(model_key)
    .execute(&mut *tx)
    .await?;
    sqlx::query(
        "SELECT 1 FROM recognition_store_state WHERE store_id = $1 AND model_key = $2 FOR UPDATE",
    )
    .bind(store_id)
    .bind(model_key)
    .fetch_one(&mut *tx)
    .await?;
    let active = load_active_policy(&mut tx, store_id, model_key).await?;
    let watermark = sqlx::query_scalar(
        "SELECT MAX(feedback_watermark) FROM recognition_policies WHERE store_id = $1 AND model_key = $2",
    )
    .bind(store_id)
    .bind(model_key)
    .fetch_one(&mut *tx)
    .await?;
    let observations = sqlx::query_as(
        "SELECT o.proposal_id, o.scan_id, o.bbox, o.created_at, o.candidate_features
         FROM recognition_observations o JOIN scans s ON (s.store_id, s.id) = (o.store_id, o.scan_id)
         WHERE o.store_id = $1 AND o.model_key = $2 AND o.feature_version = $4
           AND s.purpose = 'checkout' AND o.created_at <= $3 AND o.expires_at > $3
           AND EXISTS (
              SELECT 1 FROM recognition_feedback_events f
              WHERE (f.store_id, f.scan_id) = (o.store_id, o.scan_id)
                AND f.created_at <= $3 AND f.expires_at > $3
           )",
    )
    .bind(store_id).bind(model_key).bind(now).bind(FEATURE_SCHEMA_VERSION)
    .fetch_all(&mut *tx).await?;
    let scans: Vec<_> = observations
        .iter()
        .map(|row: &RefitObservation| row.scan_id)
        .collect::<HashSet<_>>()
        .into_iter()
        .collect();
    let events = sqlx::query_as(
        "SELECT * FROM recognition_feedback_events
         WHERE store_id = $1 AND scan_id = ANY($2) AND created_at <= $3 AND expires_at > $3",
    )
    .bind(store_id)
    .bind(scans)
    .bind(now)
    .fetch_all(&mut *tx)
    .await?;
    let products =
        sqlx::query_as("SELECT id, created_at FROM products WHERE store_id = $1 AND NOT archived")
            .bind(store_id)
            .fetch_all(&mut *tx)
            .await?
            .into_iter()
            .collect();
    let serving_policy = active.as_ref().filter(|policy| {
        (1..=FEATURE_SCHEMA_VERSION).contains(&policy.feature_schema_version)
            && policy.eval_metrics.get("shadow_only") != Some(&Value::Bool(true))
    });
    let baseline =
        serving_policy.map_or_else(RerankerWeights::global_prior, |policy| policy.weights);
    let config = RecognitionConfig::from_env()?;
    let result = tokio::task::spawn_blocking(move || {
        let rows = localized_labels(observations, events, &products);
        fit_and_replay(&rows, &products, baseline, watermark, now, config)
    })
    .await?;
    let Some((weights, evaluation)) = result else {
        tx.rollback().await?;
        return Ok(RefitOutcome::Skipped);
    };
    if !evaluation.replay_gate.passed {
        tx.rollback().await?;
        return Ok(RefitOutcome::Rejected(evaluation));
    }

    let id = publish_policy(
        &mut tx,
        store_id,
        model_key,
        active.as_ref(),
        &weights,
        now,
        &evaluation,
    )
    .await?;
    tx.commit().await?;
    Ok(RefitOutcome::Published(id))
}

async fn publish_policy(
    tx: &mut Transaction<'_, Postgres>,
    store_id: Uuid,
    model_key: &str,
    active: Option<&StoredPolicy>,
    weights: &RerankerWeights,
    feedback_watermark: DateTime<Utc>,
    evaluation: &PolicyEvaluation,
) -> Result<i64> {
    let empty = serde_json::json!({});
    let (parent, gates, bandit) = active.map_or((None, &empty, &empty), |policy| {
        (Some(policy.id), &policy.gates, &policy.bandit_config)
    });
    let id = sqlx::query_scalar(
        "WITH revision AS (
             INSERT INTO recognition_policies
                 (store_id, model_key, parent_policy_id, feature_schema_version, weights, gates, bandit_config, feedback_watermark, eval_metrics)
             VALUES ($1, $2, $3, $4, $5, $6, $7, $8, $9) RETURNING id
         )
         UPDATE recognition_store_state s SET policy_id = revision.id, updated_at = now()
         FROM revision WHERE s.store_id = $1 AND s.model_key = $2
         RETURNING revision.id",
    )
    .bind(store_id).bind(model_key).bind(parent).bind(FEATURE_SCHEMA_VERSION)
    .bind(Json(weights)).bind(gates).bind(bandit).bind(feedback_watermark).bind(Json(evaluation))
    .fetch_one(&mut **tx).await?;
    Ok(id)
}

pub async fn load_active_policy(
    conn: &mut PgConnection,
    store_id: Uuid,
    model_key: &str,
) -> Result<Option<StoredPolicy>> {
    Ok(sqlx::query_as(
        "SELECT p.id, p.parent_policy_id, p.feature_schema_version, p.weights, p.gates,
                p.bandit_config, p.feedback_watermark, p.eval_metrics
         FROM recognition_store_state s JOIN recognition_policies p
           ON (p.store_id, p.model_key, p.id) = (s.store_id, s.model_key, s.policy_id)
         WHERE s.store_id = $1 AND s.model_key = $2",
    )
    .bind(store_id)
    .bind(model_key)
    .fetch_optional(conn)
    .await?)
}

/// Update the serving pointer in one statement. An omitted target rolls back to the active
/// revision's parent and clears the pointer when the active revision is a root.
pub async fn rollback_store_policy(
    tx: &mut Transaction<'_, Postgres>,
    store_id: Uuid,
    model_key: &str,
    target_policy_id: Option<i64>,
) -> Result<Option<i64>> {
    let (has_state, updated, policy_id): (bool, bool, Option<i64>) = sqlx::query_as(
        "WITH locked AS MATERIALIZED (
             SELECT policy_id FROM recognition_store_state
             WHERE store_id = $1 AND model_key = $2 FOR UPDATE
         ), target AS (
             SELECT COALESCE($3, active.parent_policy_id) AS id
             FROM locked LEFT JOIN recognition_policies active
               ON (active.store_id, active.model_key, active.id) = ($1, $2, locked.policy_id)
             WHERE $3 IS NOT NULL OR locked.policy_id IS NULL OR active.id IS NOT NULL
         ), updated AS (
             UPDATE recognition_store_state AS s
             SET policy_id = target.id, updated_at = now()
             FROM target
             WHERE s.store_id = $1 AND s.model_key = $2
               AND (target.id IS NULL OR EXISTS (
                   SELECT 1 FROM recognition_policies
                   WHERE store_id = $1 AND model_key = $2 AND id = target.id
                     AND NOT eval_metrics @> '{\"shadow_only\":true}'::jsonb))
             RETURNING s.policy_id
         )
         SELECT EXISTS (SELECT 1 FROM locked), EXISTS (SELECT 1 FROM updated),
                (SELECT policy_id FROM updated)",
    )
    .bind(store_id)
    .bind(model_key)
    .bind(target_policy_id)
    .fetch_one(&mut **tx)
    .await?;
    ensure!(
        updated || (!has_state && target_policy_id.is_none()),
        "target recognition policy is not eligible for this store and model"
    );
    Ok(policy_id)
}

#[cfg(test)]
#[path = "reranker_tests.rs"]
mod tests;
