use super::*;

fn features(visual_similarity: f32, barcode_text_signal: f32) -> CandidateFeatures {
    CandidateFeatures {
        visual_similarity,
        barcode_text_signal,
        ..Default::default()
    }
}

#[test]
fn linear_residual_clamps_context_and_respects_visual_floor() {
    let weights = RerankerWeights {
        barcode_text_signal: 0.1,
        store_cooccurrence: 1.0,
        ..RerankerWeights::global_prior()
    };
    let mut strong = features(0.7, 0.5);
    strong.store_cooccurrence = 5.0;
    assert!((score_candidate(&weights, &strong, 0.6) - 0.77).abs() < 1e-6);
    strong.store_cooccurrence = -5.0;
    assert!((score_candidate(&weights, &strong, 0.6) - 0.73).abs() < 1e-6);
    let mut below = strong;
    below.visual_similarity = 0.59;
    below.store_cooccurrence = 5.0;
    assert_eq!(score_candidate(&weights, &below, 0.6), f32::NEG_INFINITY);
    assert_eq!(
        rerank_candidates(&weights, &[below, strong, strong], 0.6),
        [1, 2, 0]
    );
}

#[test]
fn weighted_partial_view_contribution_cannot_exceed_three_points_or_penalize() {
    let mut weights = RerankerWeights {
        view_agreement: 5.0,
        ..RerankerWeights::global_prior()
    };
    let mut candidate = features(0.7, 0.0);
    candidate.view_agreement = 0.02;
    assert!((score_candidate(&weights, &candidate, 0.6) - 0.73).abs() < 1e-6);
    weights.view_agreement = -5.0;
    assert_eq!(score_candidate(&weights, &candidate, 0.6), 0.7);

    let saturated = PreferenceExample {
        winner_features: CandidateFeatures {
            view_agreement: 0.04,
            ..candidate
        },
        loser_features: CandidateFeatures {
            view_agreement: 0.05,
            ..candidate
        },
        weight: 1.0,
        sku_id: Uuid::nil(),
        session_id: Uuid::nil(),
    };
    assert_eq!(
        fit_pairwise_reranker(&[saturated]).view_agreement,
        RerankerWeights::global_prior().view_agreement
    );
}

#[test]
fn refit_requires_activity_and_fires_on_either_boundary() {
    use chrono::Duration;
    assert!(!should_refit(0, Duration::hours(48)));
    assert!(!should_refit(
        29,
        Duration::hours(24) - Duration::seconds(1)
    ));
    assert!(should_refit(30, Duration::zero()));
    assert!(should_refit(1, Duration::hours(24)));
}

#[test]
fn regularization_and_group_caps_bound_the_effect_of_repeated_examples() {
    let positive = PreferenceExample {
        winner_features: features(0.7, 1.0),
        loser_features: features(0.7, 0.0),
        weight: 1.0,
        sku_id: Uuid::nil(),
        session_id: Uuid::nil(),
    };
    let prior = RerankerWeights::global_prior();
    assert_eq!(fit_pairwise_reranker(&[]), prior);
    let sparse = fit_pairwise_reranker(&[positive]);
    assert!(sparse.barcode_text_signal > prior.barcode_text_signal);
    assert!(sparse.barcode_text_signal - prior.barcode_text_signal < 0.05);

    let examples = |same_sku: bool, same_session: bool| {
        (1..=40)
            .map(|i| PreferenceExample {
                sku_id: if same_sku {
                    Uuid::nil()
                } else {
                    Uuid::from_u128(i)
                },
                session_id: if same_session {
                    Uuid::nil()
                } else {
                    Uuid::from_u128(i)
                },
                ..positive
            })
            .collect::<Vec<_>>()
    };
    let independent = fit_pairwise_reranker(&examples(false, false));
    for capped in [examples(true, false), examples(false, true)] {
        let fitted = fit_pairwise_reranker(&capped);
        assert!(fitted.barcode_text_signal < independent.barcode_text_signal / 3.0);
        let mut duplicates = capped.clone();
        duplicates.extend_from_slice(&capped);
        let repeated = fit_pairwise_reranker(&duplicates);
        assert!((repeated.barcode_text_signal - fitted.barcode_text_signal).abs() < 1e-6);
    }
}

#[test]
fn prototype_requires_three_distinct_explicit_scans_and_sessions() {
    let correction = |scan, session, explicit| PrototypeCorrection {
        scan_id: Uuid::from_u128(scan),
        session_id: Uuid::from_u128(session),
        explicit,
    };
    let mut corrections = vec![
        correction(1, 1, true),
        correction(1, 1, true),
        correction(2, 1, true),
        correction(3, 3, false),
        correction(4, 4, true),
    ];
    assert!(!can_admit_checkout_prototype(&corrections));
    corrections.push(correction(3, 3, true));
    assert!(can_admit_checkout_prototype(&corrections));
    assert!(can_admit_checkout_prototype(&[
        correction(1, 1, true),
        correction(1, 2, true),
        correction(2, 1, true),
        correction(3, 3, true),
    ]));
}

#[test]
fn replay_gate_checks_each_independent_metric() {
    assert!(evaluate_replay_gate(0.9, 0.89, 0, 0.01).passed);
    for verdict in [
        evaluate_replay_gate(0.9, 0.889, 0, 0.01),
        evaluate_replay_gate(0.9, 0.9, 1, 0.01),
        evaluate_replay_gate(0.9, 0.9, 0, 0.0101),
        evaluate_replay_gate(f32::NAN, 0.9, 0, 0.0),
    ] {
        assert!(!verdict.passed);
        assert_eq!(verdict.reasons.len(), 1);
    }
    let rejected = evaluate_replay_gate(0.95, 0.90, 2, 0.02);
    assert!((rejected.macro_recall_delta + 0.05).abs() < 1e-6);
    assert_eq!(rejected.hard_negative_takeovers, 2);
    assert_eq!(rejected.fp_auto_accept_rate, 0.02);
    assert_eq!(rejected.reasons.len(), 3);
}
