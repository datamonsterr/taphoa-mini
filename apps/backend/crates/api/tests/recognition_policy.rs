use serde_json::json;
use sqlx::PgPool;
use taphoa_api::recognition::{
    bandit::rollback_store_policy,
    reranker::{
        PolicyEvaluation, RerankerWeights, evaluate_replay_gate, load_active_policy, publish_policy,
    },
};
use uuid::Uuid;

#[tokio::test]
#[ignore = "real Postgres required"]
async fn policy_publication_and_rollback_are_store_and_model_scoped() {
    let pool = PgPool::connect(&std::env::var("DATABASE_URL").unwrap())
        .await
        .unwrap();
    taphoa_api::MIGRATOR.run(&pool).await.unwrap();
    let mut tx = pool.begin().await.unwrap();
    let store_id: Uuid =
        sqlx::query_scalar("INSERT INTO stores (name) VALUES ('Policy test') RETURNING id")
            .fetch_one(&mut *tx)
            .await
            .unwrap();
    let other_id: Uuid =
        sqlx::query_scalar("INSERT INTO stores (name) VALUES ('Other store') RETURNING id")
            .fetch_one(&mut *tx)
            .await
            .unwrap();
    let weights = RerankerWeights::global_prior();
    let passed = PolicyEvaluation {
        replay_gate: evaluate_replay_gate(0.90, 0.91, 0, 0.0),
        shadow_only: false,
    };
    let failed = PolicyEvaluation {
        replay_gate: evaluate_replay_gate(0.90, 0.85, 0, 0.0),
        shadow_only: false,
    };
    let other = publish_policy(
        &mut tx,
        other_id,
        "test",
        None,
        &weights,
        &json!({}),
        &json!({}),
        None,
        &passed,
    )
    .await
    .unwrap();
    let separate_model = publish_policy(
        &mut tx,
        store_id,
        "other",
        None,
        &weights,
        &json!({}),
        &json!({}),
        None,
        &passed,
    )
    .await
    .unwrap();
    let first = publish_policy(
        &mut tx,
        store_id,
        "test",
        None,
        &weights,
        &json!({}),
        &json!({}),
        None,
        &passed,
    )
    .await
    .unwrap();
    let watermark = chrono::DateTime::<chrono::Utc>::UNIX_EPOCH;
    let next_weights = RerankerWeights {
        visual_margin: 0.1,
        ..weights
    };
    let next = publish_policy(
        &mut tx,
        store_id,
        "test",
        Some(first),
        &next_weights,
        &json!({}),
        &json!({"mode":"shadow"}),
        Some(watermark),
        &passed,
    )
    .await
    .unwrap();

    let active = load_active_policy(&mut tx, store_id, "test")
        .await
        .unwrap()
        .unwrap();
    assert_eq!(active.id, next);
    assert_eq!(active.parent_policy_id, Some(first));
    assert_eq!(active.weights, next_weights);
    assert_eq!(active.feedback_watermark, Some(watermark));
    assert_eq!(active.bandit_config, json!({"mode":"shadow"}));
    assert!(
        publish_policy(
            &mut tx,
            store_id,
            "test",
            Some(separate_model),
            &weights,
            &json!({}),
            &json!({}),
            None,
            &passed
        )
        .await
        .is_err()
    );
    assert!(
        publish_policy(
            &mut tx,
            store_id,
            "test",
            Some(next),
            &weights,
            &json!({}),
            &json!({}),
            None,
            &failed
        )
        .await
        .is_err()
    );
    let shadow = publish_policy(
        &mut tx,
        store_id,
        "test",
        Some(next),
        &weights,
        &json!({}),
        &json!({}),
        None,
        &PolicyEvaluation {
            shadow_only: true,
            ..failed
        },
    )
    .await
    .unwrap();
    for invalid in [other, separate_model, shadow] {
        assert!(
            rollback_store_policy(&mut tx, store_id, "test", Some(invalid))
                .await
                .is_err()
        );
    }
    assert_eq!(
        load_active_policy(&mut tx, store_id, "test")
            .await
            .unwrap()
            .unwrap()
            .id,
        next
    );
    assert_eq!(
        rollback_store_policy(&mut tx, store_id, "test", None)
            .await
            .unwrap(),
        Some(first)
    );
    assert_eq!(
        rollback_store_policy(&mut tx, store_id, "test", Some(next))
            .await
            .unwrap(),
        Some(next)
    );
    assert_eq!(
        rollback_store_policy(&mut tx, store_id, "test", Some(first))
            .await
            .unwrap(),
        Some(first)
    );
    assert_eq!(
        rollback_store_policy(&mut tx, store_id, "test", None)
            .await
            .unwrap(),
        None
    );
    assert!(
        load_active_policy(&mut tx, store_id, "test")
            .await
            .unwrap()
            .is_none()
    );
    tx.rollback().await.unwrap();
}
