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

    let mut changed = body;
    changed["to_product_id"] = json!(foreign);
    assert_eq!(
        w.call("POST", &path, &w.seller, changed).await.body,
        expected
    );

    let undo = w
        .call(
            "POST",
            &path,
            &w.seller,
            json!({
                "event_id": Uuid::new_v4(), "cart_revision": 4, "op": "undo",
                "source": "voice_glm", "target_event_id": event_id
            }),
        )
        .await;
    assert_eq!(undo.status, StatusCode::CREATED, "{}", undo.body);
    assert_eq!(undo.body["source"], "voice_glm");
    assert_eq!(undo.body["weight"], 0.0);
    assert_eq!(undo.body["target_event_id"], json!(event_id));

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
    observation(&w, edited_scan, edited).await;

    let sale = Uuid::now_v7();
    let mut body = sale_body(sale, &now_iso(), "transfer", &[(product, 1, 1000); 5]);
    body["scan_ids"] = json!([scan, legacy_scan, edited_scan]);
    for (i, (detection, suggestion)) in [
        (first, product),
        (second, product),
        (legacy, product),
        (edited, other_product),
    ]
    .into_iter()
    .enumerate()
    {
        body["lines"][i]["detection_id"] = json!(detection);
        body["lines"][i]["suggested_product_id"] = json!(suggestion);
    }
    body["lines"][4]["suggested_product_id"] = json!(product);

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
