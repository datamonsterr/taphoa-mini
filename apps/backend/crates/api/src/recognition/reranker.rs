//! Store-local pairwise ranking and immutable recognition policy revisions.
use anyhow::{Result, ensure};
use chrono::{DateTime, Duration, Utc};
use serde::{Deserialize, Serialize};
use serde_json::Value;
use sqlx::{PgConnection, Postgres, Transaction, types::Json};
use std::collections::{HashMap, HashSet};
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

fn feature_score(weights: &[f64; 8], features: &[f64; 8]) -> (f64, bool) {
    let cooccurrence = weights[7] * features[7];
    let cap = f64::from(MAX_COOCCURRENCE_DELTA);
    let residual: f64 = weights[..7]
        .iter()
        .zip(&features[..7])
        .map(|(weight, value)| weight * value)
        .sum();
    (
        features[0] + residual + cooccurrence.clamp(-cap, cap),
        cooccurrence.abs() <= cap,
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
            let squared_norm: f64 = winner[..7]
                .iter()
                .zip(&loser[..7])
                .map(|(winner, loser)| (winner - loser).powi(2))
                .sum();
            let cooccurrence_norm = (winner[7].abs() + loser[7].abs()).powi(2);
            weight * (squared_norm + cooccurrence_norm)
        })
        .sum();
    let step = 1.0 / (2.0 * L2_LAMBDA + 0.25 * curvature / normalizer);
    for _ in 0..REFIT_STEPS {
        let mut gradient: [f64; 8] =
            std::array::from_fn(|index| 2.0 * L2_LAMBDA * (weights[index] - prior[index]));
        for (winner, loser, weight) in &examples {
            let (win_score, win_cooccurrence) = feature_score(&weights, winner);
            let (lose_score, lose_cooccurrence) = feature_score(&weights, loser);
            let scale = weight / (normalizer * (1.0 + (win_score - lose_score).exp()));
            for index in 0..7 {
                gradient[index] -= scale * (winner[index] - loser[index]);
            }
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
pub struct PolicyEvaluation {
    pub replay_gate: ReplayGateVerdict,
    pub shadow_only: bool,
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

/// Publish a replay-approved revision. Shadow-only revisions are stored for evaluation
/// without moving the serving pointer.
#[allow(clippy::too_many_arguments)]
pub async fn publish_policy(
    tx: &mut Transaction<'_, Postgres>,
    store_id: Uuid,
    model_key: &str,
    parent_policy_id: Option<i64>,
    weights: &RerankerWeights,
    gates: &Value,
    bandit_config: &Value,
    feedback_watermark: Option<DateTime<Utc>>,
    eval_metrics: &PolicyEvaluation,
) -> Result<i64> {
    let verdict = &eval_metrics.replay_gate;
    ensure!(
        eval_metrics.shadow_only
            || (verdict.passed
                && verdict.reasons.is_empty()
                && replay_reasons(
                    verdict.macro_recall_delta,
                    verdict.hard_negative_takeovers,
                    verdict.fp_auto_accept_rate
                )
                .is_empty()),
        "recognition policy failed replay"
    );
    let coefficients: [f64; 8] = (*weights).into();
    ensure!(
        coefficients.iter().all(|weight| weight.is_finite()),
        "invalid reranker weights"
    );
    let policy_id: Option<i64> = sqlx::query_scalar(
        "WITH revision AS (
            INSERT INTO recognition_policies
                (store_id, model_key, parent_policy_id, feature_schema_version, weights, gates, bandit_config, feedback_watermark, eval_metrics)
            SELECT $1, $2, $3, $4, $5, $6, $7, $8, $9
            WHERE $3 IS NULL OR EXISTS (
                SELECT 1 FROM recognition_policies
                WHERE store_id = $1 AND model_key = $2 AND id = $3
                  AND NOT eval_metrics @> '{\"shadow_only\":true}'::jsonb)
            RETURNING id
        ), activated AS (
            INSERT INTO recognition_store_state (store_id, model_key, policy_id)
            SELECT $1, $2, id FROM revision WHERE NOT $10
            ON CONFLICT (store_id, model_key) DO UPDATE
            SET policy_id = EXCLUDED.policy_id, updated_at = now()
        )
        SELECT id FROM revision",
    )
    .bind(store_id).bind(model_key).bind(parent_policy_id).bind(FEATURE_SCHEMA_VERSION)
    .bind(Json(weights)).bind(gates).bind(bandit_config).bind(feedback_watermark)
    .bind(Json(eval_metrics)).bind(eval_metrics.shadow_only)
    .fetch_optional(&mut **tx).await?;
    policy_id.ok_or_else(|| {
        anyhow::anyhow!("parent recognition policy is not eligible for this store and model")
    })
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
