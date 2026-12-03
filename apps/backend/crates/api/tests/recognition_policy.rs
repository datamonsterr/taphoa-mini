use serde_json::json;
use sqlx::{PgConnection, PgPool};
use taphoa_api::recognition::{
    bandit::rollback_store_policy,
    reranker::{FEATURE_SCHEMA_VERSION, RerankerWeights, load_active_policy},
};
use uuid::Uuid;

#[tokio::test]
#[ignore = "real Postgres required"]
async fn policy_rollback_is_store_and_model_scoped() {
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
    let other = seed_fixture_policy(&mut tx, other_id, "test", None, false).await;
    let separate_model = seed_fixture_policy(&mut tx, store_id, "other", None, false).await;
    let first = seed_fixture_policy(&mut tx, store_id, "test", None, false).await;
    let next = seed_fixture_policy(&mut tx, store_id, "test", Some(first), false).await;
    let shadow = seed_fixture_policy(&mut tx, store_id, "test", Some(next), true).await;
    sqlx::query("INSERT INTO recognition_store_state (store_id, model_key, policy_id) VALUES ($1, 'test', $2)")
        .bind(store_id).bind(next).execute(&mut *tx).await.unwrap();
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

async fn seed_fixture_policy(
    conn: &mut PgConnection,
    store: Uuid,
    model: &str,
    parent: Option<i64>,
    shadow: bool,
) -> i64 {
    sqlx::query_scalar(
        "INSERT INTO recognition_policies (store_id, model_key, parent_policy_id, feature_schema_version, eval_metrics)
         VALUES ($1, $2, $3, $4, $5) RETURNING id",
    )
    .bind(store).bind(model).bind(parent).bind(FEATURE_SCHEMA_VERSION)
    .bind(json!({"shadow_only": shadow})).fetch_one(conn).await.unwrap()
}

const MODEL: &str = "dinov2-vits14-onnx@1/112";

struct RefitFixture {
    store: Uuid,
    member: Uuid,
    image: Uuid,
    correct: Uuid,
    other: Uuid,
    policy: i64,
}

impl RefitFixture {
    async fn new(pool: &PgPool, now: chrono::DateTime<chrono::Utc>) -> Self {
        let store =
            sqlx::query_scalar("INSERT INTO stores (name) VALUES ('Refit test') RETURNING id")
                .fetch_one(pool)
                .await
                .unwrap();
        let member = sqlx::query_scalar(
            "INSERT INTO members (store_id, clerk_user_id, display_name, role)
             VALUES ($1, 'fixture_' || gen_random_uuid()::text, 'Seller', 'seller') RETURNING id",
        )
        .bind(store)
        .fetch_one(pool)
        .await
        .unwrap();
        let [image, correct, other] = std::array::from_fn(|_| Uuid::new_v4());
        sqlx::query(
            "INSERT INTO images (id, store_id, object_key, content_type, byte_size)
             VALUES ($1, $2, $3, 'image/jpeg', 100)",
        )
        .bind(image)
        .bind(store)
        .bind(image.to_string())
        .execute(pool)
        .await
        .unwrap();
        sqlx::query(
            "INSERT INTO products (id, store_id, name, price, request_hash, created_by, created_at)
             VALUES ($1, $3, 'Correct SKU', 100, '', $4, $5), ($2, $3, 'Other SKU', 100, '', $4, $5)",
        )
        .bind(correct).bind(other).bind(store).bind(member).bind(now - chrono::Duration::days(7))
        .execute(pool).await.unwrap();
        let policy = sqlx::query_scalar(
            "INSERT INTO recognition_policies (store_id, model_key, weights, gates, bandit_config, feedback_watermark)
             VALUES ($1, $2, $3, $4, $5, $6) RETURNING id",
        )
        .bind(store).bind(MODEL).bind(json!(RerankerWeights::global_prior())).bind(refit_gates())
        .bind(refit_bandit()).bind(now - chrono::Duration::days(2))
        .fetch_one(pool).await.unwrap();
        sqlx::query(
            "INSERT INTO recognition_store_state (store_id, model_key, policy_id, epoch)
             VALUES ($1, $2, $3, 4)",
        )
        .bind(store)
        .bind(MODEL)
        .bind(policy)
        .execute(pool)
        .await
        .unwrap();
        Self {
            store,
            member,
            image,
            correct,
            other,
            policy,
        }
    }

    async fn scan(&self, pool: &PgPool, at: chrono::DateTime<chrono::Utc>) -> Uuid {
        sqlx::query_scalar(
            "INSERT INTO scans
                 (store_id, image_id, member_id, mode, purpose, segmenter, embedder, catalog_version, timings, created_at)
             VALUES ($1, $2, $3, 'single', 'checkout', 'test', $4, 0, '{}', $5) RETURNING id",
        )
        .bind(self.store).bind(self.image).bind(self.member).bind(MODEL).bind(at)
        .fetch_one(pool).await.unwrap()
    }

    #[allow(clippy::too_many_arguments)]
    async fn observation(
        &self,
        pool: &PgPool,
        scan: Uuid,
        cart: Uuid,
        at: chrono::DateTime<chrono::Utc>,
        candidates: &[(Uuid, f32, f32)],
        op: &str,
        product: Option<Uuid>,
    ) {
        use taphoa_api::recognition::reranker::CandidateFeatures;
        let features: Vec<_> = candidates
            .iter()
            .map(|&(id, visual, text)| {
                let mut value = json!(CandidateFeatures {
                    visual_similarity: visual,
                    barcode_text_signal: text,
                    ..Default::default()
                });
                value["product_id"] = json!(id);
                value
            })
            .collect();
        let proposal = Uuid::new_v4();
        sqlx::query(
            "INSERT INTO recognition_observations
                (store_id, scan_id, proposal_id, model_key, bbox, policy_id, feature_version, candidate_features,
                 presentation, created_at, expires_at)
             VALUES ($1, $2, $3, $4, ARRAY[0,0,10,10]::real[], $5, $6, $7, 'ask', $8, $9)",
        )
        .bind(self.store).bind(scan).bind(proposal).bind(MODEL).bind(self.policy)
        .bind(FEATURE_SCHEMA_VERSION).bind(json!(features)).bind(at)
        .bind(at + chrono::Duration::days(30)).execute(pool).await.unwrap();
        sqlx::query(
            "INSERT INTO recognition_feedback_events
                (store_id, scan_id, proposal_id, event_id, actor_id, cart_id, source, op, weight, to_product_id,
                 created_at, expires_at)
             VALUES ($1, $2, $3, gen_random_uuid(), $4, $5, 'ui_edit', $6, 1, $7, $8, $9)",
        )
        .bind(self.store).bind(scan).bind(proposal).bind(self.member).bind(cart).bind(op).bind(product)
        .bind(at + chrono::Duration::minutes(1)).bind(at + chrono::Duration::days(90))
        .execute(pool).await.unwrap();
    }

    async fn training(&self, pool: &PgPool, now: chrono::DateTime<chrono::Utc>, paired: bool) {
        let at = now - chrono::Duration::hours(1);
        for _ in 0..4 {
            let scan = self.scan(pool, at).await;
            let candidates = [(self.other, 0.83, 0.0), (self.correct, 0.82, 1.0)];
            self.observation(
                pool,
                scan,
                Uuid::new_v4(),
                at,
                &candidates[..if paired { 2 } else { 1 }],
                "swap_sku",
                Some(self.correct),
            )
            .await;
        }
    }

    async fn replay(&self, pool: &PgPool, now: chrono::DateTime<chrono::Utc>, degrades: bool) {
        let at = now - chrono::Duration::days(4);
        let correct = [
            (self.correct, 0.94, 0.0),
            (self.other, 0.88, if degrades { 1.0 } else { 0.0 }),
        ];
        let positive = self.scan(pool, at).await;
        self.observation(
            pool,
            positive,
            Uuid::new_v4(),
            at,
            &correct,
            "swap_sku",
            Some(self.correct),
        )
        .await;
        let negative = self.scan(pool, at).await;
        self.observation(
            pool,
            negative,
            Uuid::new_v4(),
            at,
            &[(self.other, 0.72, 0.0)],
            "remove_fp",
            None,
        )
        .await;
    }

    async fn active(&self, pool: &PgPool) -> taphoa_api::recognition::reranker::StoredPolicy {
        load_active_policy(&mut pool.acquire().await.unwrap(), self.store, MODEL)
            .await
            .unwrap()
            .unwrap()
    }

    async fn cleanup(&self, pool: &PgPool) {
        sqlx::query("DELETE FROM stores WHERE id = $1")
            .bind(self.store)
            .execute(pool)
            .await
            .unwrap();
    }
}

fn refit_gates() -> serde_json::Value {
    json!({"store_cooccurrence": []})
}

fn refit_bandit() -> serde_json::Value {
    json!({"mode":"shadow","max_explore_rate":0.05})
}

async fn refit_pool() -> PgPool {
    let pool = PgPool::connect(&std::env::var("DATABASE_URL").unwrap())
        .await
        .unwrap();
    taphoa_api::MIGRATOR.run(&pool).await.unwrap();
    pool
}

#[tokio::test]
#[ignore = "real Postgres required"]
async fn production_refit_publishes_a_fitted_child_once_with_its_own_evaluation() {
    use chrono::{Duration, Utc};
    use taphoa_api::recognition::reranker::{RefitOutcome, run_store_policy_refit};

    let pool = refit_pool().await;
    let now = Utc::now() + Duration::days(3);
    let fixture = RefitFixture::new(&pool, now).await;
    fixture.training(&pool, now, true).await;
    fixture.replay(&pool, now, false).await;
    let (first, second) = tokio::join!(
        run_store_policy_refit(&pool, fixture.store, MODEL, now),
        run_store_policy_refit(&pool, fixture.store, MODEL, now),
    );
    let active = fixture.active(&pool).await;
    assert!(
        matches!(first.as_ref().unwrap(), RefitOutcome::Published(id) if *id == active.id)
            && matches!(second.as_ref().unwrap(), RefitOutcome::Skipped)
            || matches!(second.as_ref().unwrap(), RefitOutcome::Published(id) if *id == active.id)
                && matches!(first.as_ref().unwrap(), RefitOutcome::Skipped)
    );
    assert_eq!(active.parent_policy_id, Some(fixture.policy));
    assert!(active.weights.barcode_text_signal > 0.07);
    assert_eq!(
        active.feedback_watermark.map(|x| x.timestamp_micros()),
        Some(now.timestamp_micros())
    );
    assert_eq!(active.gates, refit_gates());
    assert_eq!(active.bandit_config, refit_bandit());
    assert_eq!(active.eval_metrics["replay_gate"]["passed"], true);
    assert_eq!(
        active.eval_metrics["prototype_admission"][0]["product_id"],
        json!(fixture.correct)
    );
    assert_eq!(
        active.eval_metrics["prototype_admission"][0]["eligible"],
        true
    );
    assert_eq!(
        sqlx::query_scalar::<_, i64>(
            "SELECT epoch FROM recognition_store_state WHERE store_id = $1"
        )
        .bind(fixture.store)
        .fetch_one(&pool)
        .await
        .unwrap(),
        4
    );
    fixture.cleanup(&pool).await;
}

#[tokio::test]
#[ignore = "real Postgres required"]
async fn production_refit_skips_processed_feedback_after_policy_rollback() {
    use chrono::{Duration, Utc};
    use taphoa_api::recognition::reranker::{RefitOutcome, run_store_policy_refit};

    let pool = refit_pool().await;
    let now = Utc::now();
    let fixture = RefitFixture::new(&pool, now).await;
    fixture.training(&pool, now, true).await;
    fixture.replay(&pool, now, false).await;
    let outcome = run_store_policy_refit(&pool, fixture.store, MODEL, now)
        .await
        .unwrap();
    assert!(matches!(outcome, RefitOutcome::Published(_)), "{outcome:?}");

    let mut tx = pool.begin().await.unwrap();
    let parent = rollback_store_policy(&mut tx, fixture.store, MODEL, None)
        .await
        .unwrap();
    assert_eq!(parent, Some(fixture.policy));
    tx.commit().await.unwrap();

    let outcome = run_store_policy_refit(&pool, fixture.store, MODEL, now + Duration::minutes(1))
        .await
        .unwrap();
    assert!(matches!(outcome, RefitOutcome::Skipped), "{outcome:?}");
    assert_eq!(fixture.active(&pool).await.id, fixture.policy);
    fixture.cleanup(&pool).await;
}

#[tokio::test]
#[ignore = "real Postgres required"]
async fn daily_retention_refits_the_policy_for_a_model_with_new_feedback() {
    let pool = refit_pool().await;
    let now = chrono::Utc::now();
    let fixture = RefitFixture::new(&pool, now).await;
    fixture.training(&pool, now, true).await;
    fixture.replay(&pool, now, false).await;

    taphoa_api::retention::run_once(&pool).await.unwrap();

    let active = fixture.active(&pool).await;
    assert_eq!(active.parent_policy_id, Some(fixture.policy));
    assert_eq!(active.eval_metrics["replay_gate"]["passed"], true);
    fixture.cleanup(&pool).await;
}

#[tokio::test]
#[ignore = "real Postgres required"]
async fn production_refit_blocks_a_hard_negative_takeover_and_keeps_the_active_pointer() {
    use chrono::{Duration, Utc};
    use taphoa_api::recognition::reranker::{RefitOutcome, run_store_policy_refit};

    let pool = refit_pool().await;
    let now = Utc::now() + Duration::days(3);
    let fixture = RefitFixture::new(&pool, now).await;
    fixture.training(&pool, now, true).await;
    fixture.replay(&pool, now, true).await;
    let RefitOutcome::Rejected(evaluation) =
        run_store_policy_refit(&pool, fixture.store, MODEL, now)
            .await
            .unwrap()
    else {
        panic!("refit must reject regression on independent historical rows");
    };
    assert!(!evaluation.replay_gate.passed);
    assert_eq!(evaluation.replay_gate.macro_recall_delta, -1.0);
    assert_eq!(evaluation.replay_gate.hard_negative_takeovers, 1);
    assert_eq!(fixture.active(&pool).await.id, fixture.policy);
    fixture.cleanup(&pool).await;
}

#[tokio::test]
#[ignore = "real Postgres required"]
async fn production_refit_fails_closed_without_training_pairs_or_disjoint_replay() {
    use chrono::{Duration, Utc};
    use taphoa_api::recognition::reranker::{RefitOutcome, run_store_policy_refit};

    let pool = refit_pool().await;
    let now = Utc::now() + Duration::days(3);
    for (training, replay, reason) in [
        (false, true, "no pairwise training examples"),
        (true, false, "insufficient independent replay"),
    ] {
        let fixture = RefitFixture::new(&pool, now).await;
        fixture.training(&pool, now, training).await;
        if replay {
            fixture.replay(&pool, now, false).await;
        }
        let RefitOutcome::Rejected(evaluation) =
            run_store_policy_refit(&pool, fixture.store, MODEL, now)
                .await
                .unwrap()
        else {
            panic!("refit must fail closed");
        };
        assert!(
            evaluation
                .replay_gate
                .reasons
                .iter()
                .any(|item| item.contains(reason))
        );
        assert_eq!(fixture.active(&pool).await.id, fixture.policy);
        fixture.cleanup(&pool).await;
    }
}
