mod common;

use axum::http::StatusCode;
use common::world::{World, now_iso, sale_body};
use serde_json::json;
use uuid::Uuid;

async fn observation(w: &World, scan: Uuid, detection: Uuid) -> Uuid {
    let proposal = Uuid::new_v4();
    sqlx::query(
        "INSERT INTO recognition_observations (store_id, proposal_id, scan_id, detection_id, bbox, model_key, presentation)
         VALUES ($1, $2, $3, $4, ARRAY[0, 0, 1, 1]::real[], 'fake', 'accept')",
    )
    .bind(w.store_id)
    .bind(proposal)
    .bind(scan)
    .bind(detection)
    .execute(w.pool())
    .await
    .unwrap();
    proposal
}

fn feedback_path(scan: Uuid) -> String {
    format!("/v1/recognition/scans/{scan}/feedback")
}

#[tokio::test]
#[ignore = "requires DATABASE_URL and REDIS_URL"]
async fn feedback_enforces_scan_ownership() {
    let w = World::new().await;
    let other = World::new().await;
    let (scan, _) = other.scan_fixture().await;
    let reply = w
        .call(
            "POST",
            &feedback_path(scan),
            &w.seller,
            json!({"event_id": Uuid::new_v4(), "cart_revision": 1, "op": "undo"}),
        )
        .await;
    assert_eq!(reply.status, StatusCode::NOT_FOUND);
    assert_eq!(reply.body["code"], "not_found");
}

#[tokio::test]
#[ignore = "requires DATABASE_URL and REDIS_URL"]
async fn feedback_validates_references_and_replays_the_original_event() {
    let w = World::new().await;
    let other = World::new().await;
    let (scan, detection) = w.scan_fixture().await;
    let (other_scan, _) = w.scan_fixture().await;
    let proposal = observation(&w, scan, detection).await;
    let from = w.product("Suggested", 1000, None).await;
    let to = w.product("Corrected", 1000, None).await;
    let foreign = other.product("Foreign", 1000, None).await;
    let path = feedback_path(scan);
    let event_id = Uuid::new_v4();
    let body = json!({
        "event_id": event_id, "cart_id": Uuid::new_v4(), "cart_revision": 3,
        "op": "swap_sku", "proposal_id": proposal,
        "from_product_id": from, "to_product_id": to, "reason": "misread", "weight": 0
    });
    for field in ["from_product_id", "to_product_id"] {
        let mut invalid = body.clone();
        invalid[field] = json!(foreign);
        assert_eq!(
            w.call("POST", &path, &w.seller, invalid).await.status,
            StatusCode::NOT_FOUND
        );
    }
    assert_eq!(
        w.call("POST", &feedback_path(other_scan), &w.seller, body.clone())
            .await
            .status,
        StatusCode::NOT_FOUND
    );
    let (left, right) = tokio::join!(
        w.call("POST", &path, &w.seller, body.clone()),
        w.call("POST", &path, &w.seller, body.clone()),
    );
    let (created, replay) = if left.status == StatusCode::CREATED {
        (left, right)
    } else {
        (right, left)
    };
    assert_eq!(created.status, StatusCode::CREATED, "{}", created.body);
    assert_eq!(replay.status, StatusCode::OK, "{}", replay.body);
    assert_eq!(created.body["source"], "ui_edit");
    assert_eq!(created.body["actor_id"], json!(w.seller_id));
    assert_eq!(created.body["weight"], 1.0);
    assert_eq!(created.body["replayed"], false);
    let mut expected = created.body;
    expected["replayed"] = json!(true);
    assert_eq!(replay.body, expected);

    let mut changed = body.clone();
    changed["to_product_id"] = json!(foreign);
    assert_eq!(
        w.call("POST", &path, &w.seller, changed).await.body,
        expected
    );

    for (path, actor, body) in [
        (feedback_path(other_scan), &w.seller, body.clone()),
        (path.clone(), &w.lead, body.clone()),
        (
            path.clone(),
            &w.seller,
            json!({"event_id": event_id, "cart_revision": 3, "op": "remove_fp"}),
        ),
    ] {
        let reply = w.call("POST", &path, actor, body).await;
        assert_eq!(reply.status, StatusCode::CONFLICT, "{}", reply.body);
        assert!(reply.body.get("actor_id").is_none());
    }
}

#[tokio::test]
#[ignore = "requires DATABASE_URL and REDIS_URL"]
async fn feedback_undo_target_must_share_the_scan_and_cart() {
    let w = World::new().await;
    let (scan, _) = w.scan_fixture().await;
    let (other_scan, _) = w.scan_fixture().await;
    let event_id = Uuid::new_v4();
    let cart_id = Uuid::new_v4();
    let path = feedback_path(scan);
    let original = w
        .call(
            "POST",
            &path,
            &w.seller,
            json!({
                "event_id": event_id, "cart_id": cart_id, "cart_revision": 3, "op": "add_missed"
            }),
        )
        .await;
    assert_eq!(original.status, StatusCode::CREATED, "{}", original.body);
    for (scan, cart, target) in [
        (scan, Some(Uuid::new_v4()), event_id),
        (scan, None, event_id),
        (other_scan, Some(cart_id), event_id),
        (scan, Some(cart_id), Uuid::new_v4()),
    ] {
        let reply = w
            .call(
                "POST",
                &feedback_path(scan),
                &w.seller,
                json!({
                    "event_id": Uuid::new_v4(), "cart_id": cart, "cart_revision": 4,
                    "op": "undo", "target_event_id": target
                }),
            )
            .await;
        assert_eq!(reply.status, StatusCode::BAD_REQUEST, "{}", reply.body);
    }

    let undo = w
        .call(
            "POST",
            &path,
            &w.seller,
            json!({
                "event_id": Uuid::new_v4(), "cart_id": cart_id, "cart_revision": 4,
                "op": "undo", "target_event_id": event_id
            }),
        )
        .await;
    assert_eq!(undo.status, StatusCode::CREATED, "{}", undo.body);
    assert_eq!(undo.body["source"], "ui_edit");
    assert_eq!(undo.body["weight"], 0.0);
    assert_eq!(undo.body["target_event_id"], json!(event_id));

    sqlx::query("UPDATE recognition_feedback_events SET expires_at = now() WHERE store_id = $1 AND event_id = $2")
        .bind(w.store_id).bind(event_id).execute(w.pool()).await.unwrap();
    let expired_target = w
        .call(
            "POST",
            &path,
            &w.seller,
            json!({
                "event_id": Uuid::new_v4(), "cart_id": cart_id, "cart_revision": 5,
                "op": "undo", "target_event_id": event_id
            }),
        )
        .await;
    assert_eq!(
        expired_target.status,
        StatusCode::BAD_REQUEST,
        "{}",
        expired_target.body
    );
}

#[tokio::test]
#[ignore = "requires DATABASE_URL and REDIS_URL"]
async fn expired_observation_rejects_new_feedback_but_allows_exact_replay() {
    let w = World::new().await;
    let (scan, detection) = w.scan_fixture().await;
    let proposal = observation(&w, scan, detection).await;
    let path = feedback_path(scan);
    let body = json!({"event_id": Uuid::new_v4(), "cart_revision": 1, "op": "remove_fp", "proposal_id": proposal});
    let created = w.call("POST", &path, &w.seller, body.clone()).await;
    assert_eq!(created.status, StatusCode::CREATED, "{}", created.body);

    sqlx::query("UPDATE recognition_observations SET expires_at = now() WHERE store_id = $1 AND proposal_id = $2")
        .bind(w.store_id).bind(proposal).execute(w.pool()).await.unwrap();
    let replay = w.call("POST", &path, &w.seller, body.clone()).await;
    assert_eq!(replay.status, StatusCode::OK, "{}", replay.body);
    let mut expected = created.body;
    expected["replayed"] = json!(true);
    assert_eq!(replay.body, expected);

    let mut new_event = body;
    new_event["event_id"] = json!(Uuid::new_v4());
    let rejected = w.call("POST", &path, &w.seller, new_event).await;
    assert_eq!(rejected.status, StatusCode::NOT_FOUND, "{}", rejected.body);
}

#[tokio::test]
#[ignore = "requires DATABASE_URL and REDIS_URL"]
async fn feedback_source_is_assigned_by_the_http_handler() {
    let w = World::new().await;
    let (scan, detection) = w.scan_fixture().await;
    let proposal = observation(&w, scan, detection).await;
    let path = feedback_path(scan);
    let forged = w
        .call(
            "POST",
            &path,
            &w.seller,
            json!({
                "event_id": Uuid::new_v4(), "cart_revision": 4, "op": "checkout_confirm",
                "source": "checkout", "proposal_id": proposal
            }),
        )
        .await;
    assert_eq!(forged.status, StatusCode::BAD_REQUEST);

    for source in ["voice_glm", "checkout", "system", "unrecognized"] {
        let reply = w
            .call(
                "POST",
                &path,
                &w.seller,
                json!({
                    "event_id": Uuid::new_v4(), "cart_revision": 5, "op": "remove_fp",
                    "source": source, "proposal_id": proposal
                }),
            )
            .await;
        assert_eq!(reply.status, StatusCode::CREATED, "{}", reply.body);
        assert_eq!(reply.body["source"], "ui_edit");
    }
}

#[tokio::test]
#[ignore = "requires DATABASE_URL and REDIS_URL"]
async fn feedback_rejects_a_conflicting_insert_winner() {
    use std::time::Duration;

    let w = World::new().await;
    let (scan, _) = w.scan_fixture().await;
    let event_id = Uuid::new_v4();
    let mut winner = w.pool().begin().await.unwrap();
    let pid: i32 = sqlx::query_scalar("SELECT pg_backend_pid()")
        .fetch_one(&mut *winner)
        .await
        .unwrap();
    sqlx::query(
        "INSERT INTO recognition_feedback_events (store_id, event_id, scan_id, actor_id, source, op, weight)
         VALUES ($1,$2,$3,$4,'ui_edit','remove_fp',1)",
    )
    .bind(w.store_id).bind(event_id).bind(scan).bind(w.seller_id)
    .execute(&mut *winner).await.unwrap();
    let path = feedback_path(scan);
    let submit = w.call(
        "POST",
        &path,
        &w.seller,
        json!({
            "event_id": event_id, "cart_revision": 1, "op": "add_missed"
        }),
    );
    let commit = async {
        tokio::time::timeout(Duration::from_secs(5), async {
            loop {
                let blocked: bool = sqlx::query_scalar(
                    "SELECT EXISTS (SELECT FROM pg_stat_activity WHERE $1 = ANY(pg_blocking_pids(pid)))",
                ).bind(pid).fetch_one(w.pool()).await.unwrap();
                if blocked {
                    break;
                }
                tokio::time::sleep(Duration::from_millis(10)).await;
            }
        }).await.unwrap();
        winner.commit().await.unwrap();
    };
    let (reply, ()) = tokio::join!(submit, commit);
    assert_eq!(reply.status, StatusCode::CONFLICT, "{}", reply.body);
}

async fn sale_events(w: &World, sale: Uuid) -> Vec<(String, Uuid, f32, Option<Uuid>)> {
    sqlx::query_as(
        "SELECT op, proposal_id, weight, to_product_id FROM recognition_feedback_events
         WHERE store_id = $1 AND sale_id = $2 AND source = 'checkout' ORDER BY op, proposal_id",
    )
    .bind(w.store_id)
    .bind(sale)
    .fetch_all(w.pool())
    .await
    .unwrap()
}

#[tokio::test]
#[ignore = "requires DATABASE_URL and REDIS_URL"]
async fn checkout_records_only_unchanged_linked_lines_and_voids_each_confirmation() {
    let w = World::new().await;
    let product = w.product("Agreed", 1000, None).await;
    let other_product = w.product("Edited", 1000, None).await;
    let (scan, first) = w.scan_fixture().await;
    let second: Uuid = sqlx::query_scalar(
        "INSERT INTO detections (store_id, scan_id, position, bbox, score, area, match, candidates)
         VALUES ($1, $2, 1, '{1,0,1,1}', 0.9, 100, 'matched', '[]') RETURNING id",
    )
    .bind(w.store_id)
    .bind(scan)
    .fetch_one(w.pool())
    .await
    .unwrap();
    let (legacy_scan, legacy) = w.scan_fixture().await;
    let (edited_scan, edited) = w.scan_fixture().await;
    let mut proposals = [
        observation(&w, scan, first).await,
        observation(&w, scan, second).await,
    ];
    proposals.sort_unstable();
    let edited_proposal = observation(&w, edited_scan, edited).await;
    let mut excluded = Vec::new();
    for (presentation, expired) in [("unknown", false), ("suppressed", false), ("accept", true)] {
        let (scan, detection) = w.scan_fixture().await;
        let proposal = observation(&w, scan, detection).await;
        sqlx::query(
            "UPDATE recognition_observations SET presentation = $2,
            expires_at = CASE WHEN $3 THEN now() - interval '1 second' ELSE expires_at END
            WHERE store_id = $1 AND proposal_id = $4",
        )
        .bind(w.store_id)
        .bind(presentation)
        .bind(expired)
        .bind(proposal)
        .execute(w.pool())
        .await
        .unwrap();
        excluded.push((scan, detection, proposal));
    }
    for (proposal, shown) in proposals
        .into_iter()
        .map(|p| (p, product))
        .chain([(edited_proposal, other_product)])
        .chain(excluded.iter().map(|&(_, _, p)| (p, product)))
    {
        sqlx::query("UPDATE recognition_observations SET candidate_features = $2 WHERE store_id = $1 AND proposal_id = $3")
            .bind(w.store_id).bind(json!([{"product_id": shown}])).bind(proposal)
            .execute(w.pool()).await.unwrap();
    }

    let sale = Uuid::now_v7();
    let mut body = sale_body(sale, &now_iso(), "transfer", &[(product, 1, 1000); 8]);
    let scans: Vec<_> = [scan, legacy_scan, edited_scan]
        .into_iter()
        .chain(excluded.iter().map(|&(scan, _, _)| scan))
        .collect();
    body["scan_ids"] = json!(scans);
    for (i, (detection, supplied)) in [
        (first, None),
        (second, Some(other_product)),
        (legacy, Some(product)),
        (edited, Some(product)),
    ]
    .into_iter()
    .chain(
        excluded
            .iter()
            .map(|&(_, detection, _)| (detection, Some(product))),
    )
    .enumerate()
    {
        body["lines"][i]["detection_id"] = json!(detection);
        if let Some(product_id) = supplied {
            body["lines"][i]["suggested_product_id"] = json!(product_id);
        }
    }
    body["lines"][7]["suggested_product_id"] = json!(product);

    for expected in [StatusCode::CREATED, StatusCode::OK] {
        let reply = w.call("POST", "/v1/sales", &w.seller, body.clone()).await;
        assert_eq!(reply.status, expected, "{}", reply.body);
    }
    let mut expected = proposals
        .map(|proposal| ("checkout_confirm".into(), proposal, 0.1, Some(product)))
        .to_vec();
    assert_eq!(sale_events(&w, sale).await, expected);
    for _ in 0..2 {
        let reply = w
            .call(
                "POST",
                &format!("/v1/sales/{sale}/void"),
                &w.seller,
                json!({"reason": "cancelled"}),
            )
            .await;
        assert_eq!(reply.status, StatusCode::OK, "{}", reply.body);
    }
    expected
        .extend(proposals.map(|proposal| ("checkout_void".into(), proposal, 0.0, Some(product))));
    assert_eq!(sale_events(&w, sale).await, expected);
}

#[tokio::test]
#[ignore = "requires DATABASE_URL and REDIS_URL"]
async fn retention_only_deletes_expired_rows() {
    let w = World::new().await;
    let (scan, first) = w.scan_fixture().await;
    let (other_scan, second) = w.scan_fixture().await;
    let expired = observation(&w, scan, first).await;
    observation(&w, other_scan, second).await;
    let event_id = Uuid::new_v4();
    for id in [event_id, Uuid::new_v4()] {
        let reply = w.call("POST", &feedback_path(scan), &w.seller,
            json!({"event_id": id, "cart_revision": 1, "op": "remove_fp", "proposal_id": expired}),
        ).await;
        assert_eq!(reply.status, StatusCode::CREATED, "{}", reply.body);
    }
    sqlx::query("UPDATE recognition_observations SET expires_at = now() - interval '1 second' WHERE store_id = $1 AND proposal_id = $2")
        .bind(w.store_id).bind(expired).execute(w.pool()).await.unwrap();
    sqlx::query("UPDATE recognition_feedback_events SET expires_at = now() - interval '1 second' WHERE store_id = $1 AND event_id = $2")
        .bind(w.store_id).bind(event_id).execute(w.pool()).await.unwrap();

    taphoa_api::recognition::feedback::purge_expired_feedback_and_observations(w.pool())
        .await
        .unwrap();

    let counts: (i64, i64) = sqlx::query_as(
        "SELECT (SELECT count(*) FROM recognition_observations WHERE store_id = $1),
                (SELECT count(*) FROM recognition_feedback_events WHERE store_id = $1)",
    )
    .bind(w.store_id)
    .fetch_one(w.pool())
    .await
    .unwrap();
    assert_eq!(counts, (1, 1));
}
