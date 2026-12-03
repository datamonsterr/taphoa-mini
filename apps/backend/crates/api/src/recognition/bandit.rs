//! Constrained presentation policy and off-policy estimators.
use serde::{Deserialize, Serialize};

pub use super::reranker::rollback_store_policy;

pub const MAX_CANARY_EXPLORE_RATE: f32 = 0.01;

#[derive(Debug, Clone, Copy, PartialEq, Eq, Serialize, Deserialize)]
#[serde(rename_all = "snake_case")]
pub enum PresentationAction {
    Accept,
    Ask,
    Unknown,
}

impl PresentationAction {
    pub fn as_str(self) -> &'static str {
        match self {
            Self::Accept => "accept",
            Self::Ask => "ask",
            Self::Unknown => "unknown",
        }
    }
}

#[derive(Debug, Clone, Copy, PartialEq, Eq)]
pub enum BanditOutcome {
    CorrectAccept,
    FalseAccept,
    MissedItem,
    Prompt,
}

impl BanditOutcome {
    pub fn utility(self) -> f32 {
        match self {
            Self::CorrectAccept => 1.0,
            Self::FalseAccept => -3.0,
            Self::MissedItem => -2.0,
            Self::Prompt => -0.15,
        }
    }
}

#[derive(Debug, Clone, Copy, Serialize, Deserialize)]
pub struct BanditContext {
    pub top_score: f32,
    pub margin: f32,
    pub visibility: f32,
    pub proposal_quality: f32,
    pub basket_confidence: f32,
}

#[derive(Debug, Default, Clone, Copy, PartialEq, Serialize, Deserialize)]
#[serde(tag = "mode", rename_all = "snake_case")]
pub enum BanditMode {
    #[default]
    Shadow,
    Canary {
        max_explore_rate: f32,
    },
}

#[derive(Debug, Default, Clone, Copy)]
pub struct BanditPolicy {
    pub mode: BanditMode,
}

#[derive(Debug, Clone, Copy, Serialize)]
pub struct BanditDecision {
    pub executed_action: PresentationAction,
    pub shadow_action: PresentationAction,
    /// Exact probability of the executed action under the logging policy.
    pub propensity: f32,
    pub feasible_actions: &'static [PresentationAction],
}

impl BanditPolicy {
    pub fn shadow_default() -> Self {
        Self::default()
    }

    pub fn decide(
        &self,
        context: BanditContext,
        baseline_action: PresentationAction,
    ) -> BanditDecision {
        let draw = match self.mode {
            BanditMode::Shadow => 0.0,
            BanditMode::Canary { .. } => rand::random::<f64>(),
        };
        self.decide_with_draw(context, baseline_action, draw)
    }

    fn decide_with_draw(
        &self,
        context: BanditContext,
        baseline_action: PresentationAction,
        draw: f64,
    ) -> BanditDecision {
        use PresentationAction::*;
        let eligible = baseline_action == Ask
            && [
                context.top_score,
                context.margin,
                context.visibility,
                context.proposal_quality,
                context.basket_confidence,
            ]
            .iter()
            .all(|value| value.is_finite());
        let feasible_actions: &[_] = match baseline_action {
            Accept => &[Accept],
            Ask if eligible => &[Ask, Unknown],
            Ask => &[Ask],
            Unknown => &[Unknown],
        };
        let shadow_action = if eligible
            && (context.visibility < 0.25 || context.proposal_quality < 0.35)
            && context.margin < 0.05
            && context.basket_confidence < 0.5
        {
            Unknown
        } else {
            baseline_action
        };
        let explore_rate = match self.mode {
            BanditMode::Canary { max_explore_rate } if eligible && max_explore_rate.is_finite() => {
                max_explore_rate.clamp(0.0, MAX_CANARY_EXPLORE_RATE)
            }
            _ => 0.0,
        };
        let (executed_action, propensity) = if draw < f64::from(explore_rate) {
            (Unknown, explore_rate)
        } else {
            (baseline_action, 1.0 - explore_rate)
        };
        BanditDecision {
            executed_action,
            shadow_action,
            propensity,
            feasible_actions,
        }
    }
}

#[derive(Debug, Clone, Copy)]
pub struct LoggedBanditDecision {
    pub context: BanditContext,
    pub executed_action: PresentationAction,
    pub propensity: f32,
    pub reward: f32,
    /// Predicted rewards in [Accept, Ask, Unknown] order.
    pub predicted_rewards: [f32; 3],
}

#[derive(Debug, Default, Clone, Copy, PartialEq)]
pub struct OffPolicyEstimate {
    pub estimate: f64,
    pub effective_sample_size: f64,
    pub clipped_count: usize,
    pub skipped_count: usize,
    pub unsupported_count: usize,
}

/// `candidate_policy` returns probabilities in [Accept, Ask, Unknown] order.
/// The estimate averages over supported rows, including sampled action mismatches.
/// The constrained logger supports only the sampled action when its propensity is one.
/// Stochastic review logs support Ask and Unknown.
pub fn evaluate_ips(
    logged: &[LoggedBanditDecision],
    candidate_policy: impl Fn(&BanditContext) -> [f32; 3],
    clip_max: f32,
) -> OffPolicyEstimate {
    evaluate(logged, candidate_policy, clip_max, false)
}

/// Direct-model expectation plus a clipped importance-weighted residual on supported rows.
pub fn evaluate_dr(
    logged: &[LoggedBanditDecision],
    candidate_policy: impl Fn(&BanditContext) -> [f32; 3],
    clip_max: f32,
) -> OffPolicyEstimate {
    evaluate(logged, candidate_policy, clip_max, true)
}

fn evaluate(
    logged: &[LoggedBanditDecision],
    candidate_policy: impl Fn(&BanditContext) -> [f32; 3],
    clip_max: f32,
    doubly_robust: bool,
) -> OffPolicyEstimate {
    let mut result = OffPolicyEstimate::default();
    if !clip_max.is_finite() || clip_max <= 0.0 {
        result.skipped_count = logged.len();
        return result;
    }
    let mut sum = 0.0;
    let mut weight_sum = 0.0;
    let mut squared_weights = 0.0;
    for row in logged {
        let probabilities = candidate_policy(&row.context);
        let action = row.executed_action as usize;
        let target = f64::from(probabilities[action]);
        if !(row.propensity > 0.0 && row.propensity <= 1.0 && row.reward.is_finite())
            || (row.executed_action == PresentationAction::Accept && row.propensity != 1.0)
            || !probabilities.iter().all(|p| (0.0..=1.0).contains(p))
            || (probabilities.iter().sum::<f32>() - 1.0).abs() > 1e-6
            || (doubly_robust && !row.predicted_rewards.iter().all(|value| value.is_finite()))
        {
            result.skipped_count += 1;
            continue;
        }
        let unsupported = if row.propensity == 1.0 {
            probabilities
                .iter()
                .enumerate()
                .any(|(index, &p)| index != action && p > 0.0)
        } else {
            probabilities[PresentationAction::Accept as usize] > 0.0
        };
        if unsupported {
            result.unsupported_count += 1;
            result.skipped_count += 1;
            continue;
        }
        let ratio = target / f64::from(row.propensity);
        let weight = ratio.min(f64::from(clip_max));
        result.clipped_count += usize::from(weight < ratio);
        weight_sum += weight;
        squared_weights += weight * weight;
        let reward = f64::from(row.reward);
        sum += if doubly_robust {
            let direct: f64 = probabilities
                .iter()
                .zip(row.predicted_rewards)
                .map(|(&p, q)| f64::from(p) * f64::from(q))
                .sum();
            direct + weight * (reward - f64::from(row.predicted_rewards[action]))
        } else {
            weight * reward
        };
    }
    let supported = logged.len() - result.skipped_count;
    if supported > 0 {
        result.estimate = sum / supported as f64;
    }
    if squared_weights > 0.0 {
        result.effective_sample_size = weight_sum * weight_sum / squared_weights;
    }
    result
}

#[cfg(test)]
#[path = "bandit_tests.rs"]
mod tests;
