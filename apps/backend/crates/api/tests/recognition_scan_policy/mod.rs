use super::*;
use taphoa_api::recognition::reranker::rollback_store_policy;
use taphoa_recognition::{MaskedSegment, SegmentError, Segmenter, work::WorkControl};

struct MaskSegmenter(Vec<MaskedSegment>);

impl Segmenter for MaskSegmenter {
    fn segment(&self, _: &[u8]) -> Result<Vec<Segment>, SegmentError> {
        Ok(self.0.iter().map(|(segment, _)| segment.clone()).collect())
    }

    fn segment_with_masks(
        &self,
        _: &[u8],
        _: Option<&WorkControl>,
    ) -> Result<Vec<MaskedSegment>, SegmentError> {
        Ok(self.0.clone())
    }
}

#[tokio::test]
#[ignore = "real services required; DATABASE_URL, REDIS_URL and all AWS_* storage variables"]
async fn multi_checkout_keeps_matched_proposal_over_ambiguous_duplicate() {
    let frame = segment([0., 0., 160., 120.], 1.01354);
    let pack = segment([50., 14., 61., 91.], 0.99740);
    let logo = segment([57., 46., 44., 30.], 1.01624);
    let (app, state, index) = build_state(vec![frame.clone(), pack.clone(), logo.clone()])
        .await
        .expect("real services required");
    let pool = state.postgres.unwrap();
    let (store_id, member_id, token) = create_store(&app).await;
    let (red, _) = seed_products(&pool, store_id, member_id, &index).await;

    // Reproduce the fake camera proposals. The contained logo has the highest SAM
    // score, but its crop yields only an ambiguous match for the same SKU.
    let photo = encode_png(image::RgbImage::from_fn(160, 120, |x, y| {
        let colour = if (53..105).contains(&x) && (43..79).contains(&y) {
            [210, 0, 200]
        } else {
            RED
        };
        image::Rgb(colour)
    }));
    let (status, scan, _) = post_scan(
        &app,
        &token,
        Some(&photo),
        &[("mode", "multi"), ("purpose", "checkout")],
    )
    .await;
    assert_eq!(status, StatusCode::CREATED, "{scan}");
    let detections = scan["detections"].as_array().unwrap();
    assert_eq!(detections.len(), 1, "{scan}");
    assert_eq!(detections[0]["match"], "matched", "{scan}");
    assert_eq!(
        detections[0]["candidates"][0]["product_id"],
        red.to_string()
    );
    assert_eq!(detections[0]["bbox"], json!(frame.bbox));

    let suppressed: Vec<Vec<f32>> = sqlx::query_scalar(
        "SELECT bbox FROM recognition_observations
         WHERE store_id = $1 AND scan_id = $2 AND presentation = 'suppressed'
         ORDER BY bbox",
    )
    .bind(store_id)
    .bind(serde_json::from_value::<Uuid>(scan["id"].clone()).unwrap())
    .fetch_all(&pool)
    .await
    .unwrap();
    assert_eq!(suppressed, [pack.bbox, logo.bbox]);
}

#[tokio::test]
#[ignore = "real services required; DATABASE_URL, REDIS_URL and all AWS_* storage variables"]
async fn scan_suppresses_duplicate_when_only_masks_overlap_enough() {
    let (app, mut state, index) = build_state(Vec::new())
        .await
        .expect("real services required");
    let pool = state.postgres.clone().unwrap();
    let (store_id, member_id, token) = create_store(&app).await;
    seed_products(&pool, store_id, member_id, &index).await;

    let mask = |edge_x| {
        let mut mask = image::GrayImage::from_fn(160, 128, |x, y| {
            image::Luma([if (38..54).contains(&x) && (4..54).contains(&y) {
                255
            } else {
                0
            }])
        });
        mask.put_pixel(edge_x, 4, image::Luma([255]));
        mask
    };
    let first = Segment {
        area: 801,
        ..segment([4., 4., 50., 50.], 0.97)
    };
    // Equal crop sizes keep both candidates in the same match class. The boxes
    // overlap by only 16 of their 50 columns, while the foreground is nearly identical.
    let second = Segment {
        area: 801,
        ..segment([38., 4., 50., 50.], 0.93)
    };
    state.segmenter = Some(Arc::new(MaskSegmenter(vec![
        (first, Some(mask(4))),
        (second, Some(mask(87))),
    ])));
    let app = router(state);
    let (status, scan, _) = post_scan(&app, &token, Some(&draw_photo()), &[]).await;
    assert_eq!(status, StatusCode::CREATED, "{scan}");
    assert_eq!(scan["detections"].as_array().unwrap().len(), 1);
    let observation: (Vec<f32>, Option<i32>) = sqlx::query_as(
        "SELECT bbox, vector_dims(embedding) FROM recognition_observations
         WHERE store_id = $1 AND scan_id = $2 AND presentation = 'suppressed'",
    )
    .bind(store_id)
    .bind(serde_json::from_value::<Uuid>(scan["id"].clone()).unwrap())
    .fetch_one(&pool)
    .await
    .unwrap();
    assert_eq!(observation, (vec![38., 4., 50., 50.], Some(384)));
}

#[tokio::test]
#[ignore = "real services required; DATABASE_URL, REDIS_URL and all AWS_* storage variables"]
async fn scan_records_active_canary_action_and_rollback_restores_shadow() {
    let (app, state, index) = build_state(vec![segment([75., 10., 30., 30.], 0.85)])
        .await
        .expect("real services required");
    let pool = state.postgres.unwrap();
    let (store_id, member_id, token) = create_store(&app).await;
    seed_products(&pool, store_id, member_id, &index).await;
    let (baseline, canary): (i64, i64) = sqlx::query_as(
        "WITH baseline AS (
             INSERT INTO recognition_policies (store_id, model_key, gates, bandit_config)
             VALUES ($1, 'colour@1', '{}', '{}') RETURNING id
         ), canary AS (
             INSERT INTO recognition_policies (store_id, model_key, parent_policy_id, gates, bandit_config)
             SELECT $1, 'colour@1', id, '{}', $2 FROM baseline RETURNING id
         ), active AS (
             INSERT INTO recognition_store_state (store_id, model_key, policy_id)
             SELECT $1, 'colour@1', id FROM canary RETURNING policy_id
         )
         SELECT baseline.id, active.policy_id FROM baseline CROSS JOIN active",
    )
    .bind(store_id)
    .bind(json!({"mode": "canary", "max_explore_rate": 0.01}))
    .fetch_one(&pool)
    .await
    .unwrap();

    let photo = draw_photo();
    let (status, scan, _) = post_scan(&app, &token, Some(&photo), &[]).await;
    assert_eq!(status, StatusCode::CREATED, "{scan}");
    assert_eq!(scan["policy_id"], canary);
    let detection = &scan["detections"][0];
    let (action, propensity) = match detection["match"].as_str() {
        Some("ambiguous") => ("ask", 0.99),
        Some("unknown") => ("unknown", 0.01),
        _ => panic!("unexpected canary match class: {detection}"),
    };
    let proposal_id: Uuid = serde_json::from_value(detection["proposal_id"].clone()).unwrap();
    let observed: (String, String, f32, bool) = sqlx::query_as(
        "SELECT presentation, presentation_metadata->>'executed_action', propensity,
                rendered_at IS NULL
         FROM recognition_observations WHERE store_id = $1 AND proposal_id = $2",
    )
    .bind(store_id)
    .bind(proposal_id)
    .fetch_one(&pool)
    .await
    .unwrap();
    assert_eq!(observed, (action.into(), action.into(), propensity, true));
    let (status, fetched) = get_scan(&app, &token, scan["id"].as_str().unwrap()).await;
    assert_eq!(status, StatusCode::OK, "{fetched}");
    assert_eq!(fetched["detections"][0]["match"], detection["match"]);

    let mut tx = pool.begin().await.unwrap();
    assert_eq!(
        rollback_store_policy(&mut tx, store_id, "colour@1", None)
            .await
            .unwrap(),
        Some(baseline)
    );
    tx.commit().await.unwrap();
    let (status, scan, _) = post_scan(&app, &token, Some(&photo), &[]).await;
    assert_eq!(status, StatusCode::CREATED, "{scan}");
    assert_eq!(scan["policy_id"], baseline);
    assert_eq!(scan["detections"][0]["match"], "ambiguous");
    let proposal_id: Uuid =
        serde_json::from_value(scan["detections"][0]["proposal_id"].clone()).unwrap();
    let observed: (String, String, f32) = sqlx::query_as(
        "SELECT presentation, presentation_metadata->>'executed_action', propensity
         FROM recognition_observations WHERE store_id = $1 AND proposal_id = $2",
    )
    .bind(store_id)
    .bind(proposal_id)
    .fetch_one(&pool)
    .await
    .unwrap();
    assert_eq!(observed, ("ask".into(), "ask".into(), 1.0));
}
