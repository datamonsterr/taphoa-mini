use super::*;

const AMBIGUOUS: BanditContext = BanditContext {
    top_score: 0.72,
    margin: 0.01,
    visibility: 0.1,
    proposal_quality: 0.2,
    basket_confidence: 0.0,
};

#[test]
fn utility_is_audited_per_outcome() {
    use BanditOutcome::*;
    assert_eq!(
        [CorrectAccept, FalseAccept, MissedItem, Prompt].map(BanditOutcome::utility),
        [1.0, -3.0, -2.0, -0.15]
    );
}

#[test]
fn shadow_records_a_different_action_without_changing_the_logged_action() {
    use PresentationAction::*;
    let policy = BanditPolicy::default();
    let decision = policy.decide(AMBIGUOUS, Ask);
    assert_eq!(decision.executed_action, Ask);
    assert_eq!(decision.shadow_action, Unknown);
    assert_eq!(decision.propensity, 1.0);
    assert_eq!(decision.feasible_actions, [Ask, Unknown]);
    for baseline in [Accept, Unknown] {
        let decision = policy.decide(AMBIGUOUS, baseline);
        assert_eq!(decision.executed_action, baseline);
        assert_eq!(decision.feasible_actions, [baseline]);
    }
}

#[test]
fn canary_caps_exploration_and_never_changes_accepts_or_unknowns() {
    use PresentationAction::*;
    let policy = BanditPolicy {
        mode: BanditMode::Canary {
            max_explore_rate: 0.5,
        },
    };
    let explore = policy.decide_with_draw(AMBIGUOUS, Ask, 0.009);
    assert_eq!(explore.executed_action, Unknown);
    assert_eq!(explore.propensity, 0.01);
    let exploit = policy.decide_with_draw(AMBIGUOUS, Ask, 0.01);
    assert_eq!(exploit.executed_action, Ask);
    assert_eq!(exploit.propensity, 0.99);
    for baseline in [Accept, Unknown] {
        let fixed = policy.decide_with_draw(AMBIGUOUS, baseline, 0.0);
        assert_eq!(fixed.executed_action, baseline);
        assert_eq!(fixed.propensity, 1.0);
    }
    let ineligible = policy.decide_with_draw(
        BanditContext {
            top_score: f32::NAN,
            ..AMBIGUOUS
        },
        Ask,
        0.0,
    );
    assert_eq!(ineligible.executed_action, Ask);
    assert_eq!(ineligible.propensity, 1.0);
}

#[test]
fn ips_and_dr_match_analytical_values_and_report_support() {
    use PresentationAction::*;
    let logged = [
        LoggedBanditDecision {
            context: AMBIGUOUS,
            executed_action: Ask,
            propensity: 0.25,
            reward: 1.0,
            predicted_rewards: [0.0, 0.5, 0.25],
        },
        LoggedBanditDecision {
            context: AMBIGUOUS,
            executed_action: Unknown,
            propensity: 0.75,
            reward: 0.25,
            predicted_rewards: [0.0, 0.75, 0.25],
        },
    ];
    let always_ask = |_: &BanditContext| [0.0, 1.0, 0.0];
    assert_eq!(evaluate_ips(&logged, always_ask, 10.0).estimate, 2.0);
    assert_eq!(evaluate_dr(&logged, always_ask, 10.0).estimate, 1.625);
    let ips = evaluate_ips(&logged, always_ask, 2.0);
    assert_eq!(ips.estimate, 1.0);
    assert_eq!(ips.effective_sample_size, 1.0);
    assert_eq!(ips.clipped_count, 1);
    assert_eq!(evaluate_dr(&logged, always_ask, 2.0).estimate, 1.125);

    let always_accept = |_: &BanditContext| [1.0, 0.0, 0.0];
    assert_eq!(
        evaluate_dr(&logged, always_accept, 2.0).unsupported_count,
        2
    );

    let unsupported = [
        LoggedBanditDecision {
            propensity: 0.0,
            ..logged[0]
        },
        LoggedBanditDecision {
            propensity: 1.0,
            ..logged[1]
        },
    ];
    for estimate in [
        evaluate_ips(&unsupported, always_ask, 2.0),
        evaluate_dr(&unsupported, always_ask, 2.0),
    ] {
        assert_eq!(estimate.skipped_count, 2);
        assert_eq!(estimate.unsupported_count, 1);
        assert_eq!(estimate.effective_sample_size, 0.0);
    }
}
