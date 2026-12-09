//! Recognition scan endpoints (`POST`/`GET /v1/recognition/scans`) against
//! real PostgreSQL, Redis and S3. Colour→vector `TestEmbedder`,
//! `MockSegmenter` and an in-memory vector index keep the recognition side
//! deterministic; the store, member, product rows and object storage are real.

mod common;
#[path = "recognition_scan_policy/mod.rs"]
mod scan_policy;

use axum::{
    Router,
    body::{Body, to_bytes},
    http::{HeaderMap, Request, StatusCode},
};
use common::Contract;
use serde_json::{Value, json};
use sqlx::PgPool;
use std::sync::Arc;
use taphoa_api::{
    AppState, router,
    storage::{S3Store, StorageConfig},
    vector::{InMemoryVectorIndex, VectorIndex},
};
use taphoa_recognition::{EmbedError, Embedder, MockSegmenter, Segment, Segmenter, crop};
use tokio::sync::Semaphore;
use tower::ServiceExt;
use uuid::Uuid;

/// 384-d unit vector: 128 repetitions of each mean red/green/blue value.
pub struct TestEmbedder;
impl TestEmbedder {
    fn colour_vector(&self, r: f32, g: f32, b: f32) -> Vec<f32> {
        let mut vector = Vec::with_capacity(384);
        for value in [r, g, b] {
            vector.extend(std::iter::repeat_n(value, 128));
        }
        let norm = vector
            .iter()
            .map(|value| f64::from(*value) * f64::from(*value))
            .sum::<f64>()
            .sqrt() as f32;
        vector.iter_mut().for_each(|value| *value /= norm);
        vector
    }
}

impl Embedder for TestEmbedder {
    fn model(&self) -> &str {
        "colour@1"
    }
    fn dim(&self) -> usize {
        384
    }
    fn embed(&self, image: &[u8]) -> Result<Vec<f32>, EmbedError> {
        let image = image::ImageReader::new(std::io::Cursor::new(image))
            .with_guessed_format()
            .expect("known format guess")
            .decode()
            .map_err(|error| EmbedError::InvalidImage(error.to_string()))?;
        let mut sums = [0u64; 3];
        let mut count = 0u64;
        for (_, _, pixel) in image.into_rgba8().enumerate_pixels() {
            let image::Rgba([r, g, b, _]) = *pixel;
            sums[0] += u64::from(r);
            sums[1] += u64::from(g);
            sums[2] += u64::from(b);
            count += 1;
        }
        Ok(self.colour_vector(
            sums[0] as f32 / count as f32,
            sums[1] as f32 / count as f32,
            sums[2] as f32 / count as f32,
        ))
    }
}

/// Solid colour patches under the mock segments.
const RED: [u8; 3] = [255, 0, 0];
const BLUE: [u8; 3] = [0, 0, 255];
const PURPLE: [u8; 3] = [200, 0, 200];
const GREY: [u8; 3] = [30, 30, 30];
const PINK: [u8; 3] = [255, 120, 120];

/// 160×128 PNG with solid patches under the segment boxes:
/// red 0..64×0..64, purple 70..118×0..48, grey 115..147×0..40.
fn draw_photo() -> Vec<u8> {
    let mut image = image::RgbImage::new(160, 128);
    let patch = |image: &mut image::RgbImage, rect: [u32; 4], colour: [u8; 3]| {
        for (x, y, pixel) in image.enumerate_pixels_mut() {
            if (rect[0]..rect[0] + rect[2]).contains(&x)
                && (rect[1]..rect[1] + rect[3]).contains(&y)
            {
                *pixel = image::Rgb(colour);
            }
        }
    };
    patch(&mut image, [0, 0, 64, 64], RED);
    patch(&mut image, [70, 0, 48, 48], PURPLE);
    patch(&mut image, [115, 0, 32, 40], GREY);
    encode_png(image)
}

fn pink_photo() -> Vec<u8> {
    let mut image = image::RgbImage::new(160, 128);
    for (_, _, pixel) in image.enumerate_pixels_mut() {
        *pixel = image::Rgb(PINK);
    }
    encode_png(image)
}

fn encode_png(image: image::RgbImage) -> Vec<u8> {
    let mut png = Vec::new();
    image
        .write_to(&mut std::io::Cursor::new(&mut png), image::ImageFormat::Png)
        .unwrap();
    png
}

fn segment(bbox: [f32; 4], score: f32) -> Segment {
    Segment {
        bbox,
        score,
        area: bbox[2] as u32 * bbox[3] as u32,
    }
}

fn expected_crop_embeddings(photo: &[u8], segments: &[Segment]) -> Vec<Vec<f32>> {
    let image = crop::decode_limited(photo).unwrap().into_rgb8();
    let segmenter = MockSegmenter {
        segments: segments.to_vec(),
    };
    let crops: Vec<_> = segmenter
        .segment_with_masks(photo, None)
        .unwrap()
        .into_iter()
        .map(|(segment, mask)| crop::cutout(&image, &mask.unwrap(), segment.bbox, 0.08).unwrap())
        .collect();
    TestEmbedder.embed_crops(&crops).unwrap()
}

/// Scan segments: two red crops overlap (the smaller duplicate must drop),
/// a purple crop tied between the two products and a grey crop below the
/// floor; equal row heights keep the display order simple.
fn scan_segments() -> Vec<Segment> {
    vec![
        segment([4., 4., 50., 50.], 0.9),
        segment([14., 14., 40., 40.], 0.8),
        segment([75., 10., 30., 30.], 0.85),
        segment([120., 10., 20., 20.], 0.75),
    ]
}

fn pink_segments() -> Vec<Segment> {
    vec![segment([0., 0., 100., 100.], 0.9)]
}

async fn build_state(
    segments: Vec<Segment>,
) -> Option<(Router, AppState, Arc<InMemoryVectorIndex>)> {
    build_state_limited(segments, taphoa_api::ratelimit::RateLimits::default()).await
}

async fn build_state_limited(
    segments: Vec<Segment>,
    limits: taphoa_api::ratelimit::RateLimits,
) -> Option<(Router, AppState, Arc<InMemoryVectorIndex>)> {
    let (Ok(database), Ok(redis)) = (std::env::var("DATABASE_URL"), std::env::var("REDIS_URL"))
    else {
        eprintln!("SKIP recognition integration: set DATABASE_URL and REDIS_URL");
        return None;
    };
    let Some(storage_config) = StorageConfig::from_env().unwrap() else {
        eprintln!("SKIP recognition integration: set all AWS_* storage variables");
        return None;
    };
    let mut state = AppState::connect(Some(&database), Some(&redis), None)
        .await
        .unwrap();
    common::clerk::install(&mut state);
    state.rate_limits = limits;
    let index = Arc::new(InMemoryVectorIndex::default());
    state.client_ip = taphoa_api::ratelimit::ClientIpSource::ForwardedFor { hops: 1 };
    state.embedder = Some(Arc::new(TestEmbedder));
    state.vector_index = Some(index.clone() as Arc<dyn VectorIndex>);
    state.inference_slots = Arc::new(Semaphore::new(1));
    state.segmenter = Some(Arc::new(MockSegmenter { segments }));
    let storage = Arc::new(S3Store::new(&storage_config).await);
    if storage_config.create_bucket {
        storage.ensure_bucket().await.unwrap();
    }
    state.storage = Some(storage);
    state.image_url_ttl = storage_config.url_ttl;
    Some((router(state.clone()), state, index))
}

// Fresh, parseable client addresses isolate auth limits between repeated test runs.
fn unique_ip() -> String {
    let b = Uuid::new_v4().into_bytes();
    format!("10.{}.{}.{}", b[0], b[1], b[2])
}

/// Store + lead member + design device; returns (store, member, token).
async fn create_store(app: &Router) -> (Uuid, Uuid, String) {
    let token = common::clerk::token();
    let created = app
        .clone()
        .oneshot(
            Request::post("/v1/stores").header("authorization",format!("Bearer {token}"))
                .header("content-type", "application/json")
                .header("x-forwarded-for", unique_ip())
                .body(Body::from(
                    json!({"store_name":"Recognition test","display_name":"Lead","device":{"name":"counter","platform":"web","app_version":"1.0"},"bank_account":{"bank_bin":"970436","account_number":"VN123","account_name":"CO BA"}})
                        .to_string(),
                ))
                .unwrap(),
        )
        .await
        .unwrap();
    let (status, body, _) = read(created).await;
    assert_eq!(status, StatusCode::CREATED, "{body}");
    (
        body["store"]["id"].as_str().unwrap().parse().unwrap(),
        body["member"]["id"].as_str().unwrap().parse().unwrap(),
        token,
    )
}

/// Two colour-identified products; a 12-pack unit only on the red one.
async fn seed_products(
    pool: &PgPool,
    store_id: Uuid,
    member_id: Uuid,
    index: &InMemoryVectorIndex,
) -> (Uuid, Uuid) {
    let embedder = TestEmbedder;
    let mut products = Vec::new();
    for (name, price, colour) in [
        ("Nước mắm Phú Quốc", 25_000i64, RED),
        ("Dầu ăn Kinh Đô", 45_000, BLUE),
    ] {
        let id = Uuid::new_v4();
        sqlx::query(
            "INSERT INTO products (id, store_id, name, price, created_by, request_hash) \
             VALUES ($1, $2, $3, $4, $5, '\\x00'::bytea)",
        )
        .bind(id)
        .bind(store_id)
        .bind(name)
        .bind(price)
        .bind(member_id)
        .execute(pool)
        .await
        .unwrap();
        index
            .upsert(
                store_id,
                id,
                Uuid::new_v4(),
                embedder.model(),
                embedder.colour_vector(
                    f32::from(colour[0]),
                    f32::from(colour[1]),
                    f32::from(colour[2]),
                ),
            )
            .await
            .unwrap();
        products.push(id);
    }
    sqlx::query(
        "INSERT INTO product_units (id, store_id, product_id, name, quantity_in_base, price) \
         VALUES ($1, $2, $3, 'lốc', 12, $4)",
    )
    .bind(Uuid::new_v4())
    .bind(store_id)
    .bind(products[0])
    .bind(276_000i64)
    .execute(pool)
    .await
    .unwrap();
    (products[0], products[1])
}

/// Multipart POST to `POST /v1/recognition/scans`; `image` optional to allow
/// the `image_id` path.
async fn post_scan(
    app: &Router,
    token: &str,
    image: Option<&[u8]>,
    extras: &[(&str, &str)],
) -> (StatusCode, Value, HeaderMap) {
    post_recognition(app, token, "/v1/recognition/scans", image, extras).await
}

async fn post_recognition(
    app: &Router,
    token: &str,
    path: &str,
    image: Option<&[u8]>,
    extras: &[(&str, &str)],
) -> (StatusCode, Value, HeaderMap) {
    let mut body = Vec::new();
    for (name, value) in extras {
        body.extend_from_slice(
            format!("--SCAN\r\ncontent-disposition: form-data; name=\"{name}\"\r\n\r\n{value}\r\n")
                .as_bytes(),
        );
    }
    if let Some(bytes) = image {
        body.extend_from_slice(
            "--SCAN\r\ncontent-disposition: form-data; name=\"image\"; filename=\"photo.png\"\r\ncontent-type: image/png\r\n\r\n"
                .as_bytes(),
        );
        body.extend_from_slice(bytes);
        body.extend_from_slice(b"\r\n");
    }
    body.extend_from_slice(b"--SCAN--\r\n");
    let response = app
        .clone()
        .oneshot(
            Request::post(path)
                .header("content-type", "multipart/form-data; boundary=SCAN")
                .header("authorization", format!("Bearer {token}"))
                .header("x-forwarded-for", unique_ip())
                .body(Body::from(body))
                .unwrap(),
        )
        .await
        .unwrap();
    read(response).await
}

async fn read(response: axum::response::Response) -> (StatusCode, Value, HeaderMap) {
    let headers = response.headers().clone();
    let status = response.status();
    let bytes = to_bytes(response.into_body(), 32 << 20).await.unwrap();
    let body = if bytes.is_empty() {
        Value::Null
    } else {
        serde_json::from_slice(&bytes).expect("JSON body")
    };
    (status, body, headers)
}

async fn get_scan(app: &Router, token: &str, scan_id: &str) -> (StatusCode, Value) {
    let response = app
        .clone()
        .oneshot(
            Request::get(format!("/v1/recognition/scans/{scan_id}"))
                .header("authorization", format!("Bearer {token}"))
                .header("x-forwarded-for", unique_ip())
                .body(Body::empty())
                .unwrap(),
        )
        .await
        .unwrap();
    let (status, body, _) = read(response).await;
    (status, body)
}

fn approx(actual: f64, expected: f64) {
    assert!(
        (actual - expected).abs() < 0.02,
        "{actual} is not close to {expected}"
    );
}

/// Scan/time rows on disk: detections in position order, 3 crop thumbnails
/// with purpose `crop`, embeddings stored (dim 384).
async fn assert_persisted(pool: &PgPool, store_id: Uuid, scan_id: &str, red: Uuid) -> (Uuid, i64) {
    let envelope: Value = sqlx::query_scalar("SELECT payload FROM outbox_events WHERE store_id=$1 AND type='scan.completed' AND payload->'data'->>'scan_id'=$2")
        .bind(store_id).bind(scan_id).fetch_one(pool).await.unwrap();
    assert_eq!(envelope["data"]["purpose"], "checkout");
    assert!(envelope["data"]["latency_ms"].as_u64().is_some());
    assert!(matches!(
        envelope["data"]["match_class"].as_str(),
        Some("matched" | "ambiguous" | "unknown")
    ));
    let row: (Uuid, Uuid, i64, Value) = sqlx::query_as(
        "SELECT id, image_id, catalog_version, timings FROM \
         scans WHERE id = $1 AND store_id = $2",
    )
    .bind(scan_id.parse::<Uuid>().unwrap())
    .bind(store_id)
    .fetch_one(pool)
    .await
    .unwrap();
    let detections: Vec<(i16, String, Vec<f32>, Uuid)> = sqlx::query_as(
        "SELECT position, match::TEXT, bbox, crop_image_id \
         FROM detections WHERE scan_id = $1 ORDER BY position",
    )
    .bind(row.0)
    .fetch_all(pool)
    .await
    .unwrap();
    assert_eq!(detections.len(), 3);
    assert!(
        detections
            .iter()
            .enumerate()
            .all(|(index, (position, _, _, _))| *position == index as i16)
    );
    let candidates: Vec<Value> = sqlx::query_as::<_, (Value,)>(
        "SELECT candidates FROM detections WHERE scan_id = $1 ORDER BY position",
    )
    .bind(row.0)
    .fetch_all(pool)
    .await
    .unwrap()
    .into_iter()
    .map(|row| row.0)
    .collect();
    assert!(
        candidates
            .iter()
            .any(|hit| hit[0]["product_id"] == red.to_string())
    );
    let crop_rows: i64 =
        sqlx::query_scalar("SELECT count(*) FROM images WHERE purpose = 'crop' AND store_id = $1")
            .bind(store_id)
            .fetch_one(pool)
            .await
            .unwrap();
    assert_eq!(crop_rows, 3);
    let embedded: i64 = sqlx::query_scalar(
        "SELECT count(*) FROM detections WHERE scan_id = $1 AND embedding IS NOT NULL",
    )
    .bind(row.0)
    .fetch_one(pool)
    .await
    .unwrap();
    assert_eq!(embedded, 3);
    (row.1, row.2)
}

#[tokio::test]
#[ignore = "real services required; DATABASE_URL, REDIS_URL and all AWS_* storage variables"]
async fn scan_orders_classes_candidates_and_persists() {
    let segments = scan_segments();
    let Some((app, state, index)) = build_state(segments.clone()).await else {
        return;
    };
    let pool = state.postgres.clone().unwrap();
    let (store_id, member_id, token) = create_store(&app).await;
    let (red, blue) = seed_products(&pool, store_id, member_id, &index).await;
    let policy_id: i64 = sqlx::query_scalar(
        "INSERT INTO recognition_policies (store_id, model_key) VALUES ($1, 'colour@1') RETURNING id",
    )
    .bind(store_id)
    .fetch_one(&pool)
    .await
    .unwrap();
    sqlx::query(
        "INSERT INTO recognition_store_state (store_id, model_key, epoch, policy_id, is_serving)
         VALUES ($1, 'colour@1', 7, $2, true), ($1, 'other-model', 19, NULL, false)",
    )
    .bind(store_id)
    .bind(policy_id)
    .execute(&pool)
    .await
    .unwrap();

    let photo = draw_photo();
    let (status, body, headers) = post_scan(&app, &token, Some(&photo), &[]).await;
    assert_eq!(status, StatusCode::CREATED, "{body}");
    assert_eq!(headers.get("content-type").unwrap(), "application/json");
    Contract::load().assert_conforms("/v1/recognition/scans", "post", status, &body);

    let scan_id = body["id"].as_str().unwrap().to_owned();
    let detections = body["detections"].as_array().unwrap();
    assert_eq!(
        detections.len(),
        3,
        "the overlapping red crop is dropped: {body}"
    );
    let classes: Vec<&str> = detections
        .iter()
        .map(|detection| detection["match"].as_str().unwrap())
        .collect();
    assert_eq!(classes, ["matched", "ambiguous", "unknown"]);
    let red_candidates = &detections[0]["candidates"].as_array().unwrap();
    assert_eq!(
        red_candidates[0]["product_id"],
        red.to_string(),
        "candidates are similarity-sorted"
    );
    let [r, g, b] = RED.map(f32::from);
    let red_reference = TestEmbedder.colour_vector(r, g, b);
    let red_similarity = expected_crop_embeddings(&photo, &segments[..1])[0]
        .iter()
        .zip(red_reference)
        .map(|(&query, reference)| f64::from(query) * f64::from(reference))
        .sum();
    approx(
        red_candidates[0]["similarity"].as_f64().unwrap(),
        red_similarity,
    );
    assert_eq!(red_candidates[0]["name"], "Nước mắm Phú Quốc");
    assert_eq!(red_candidates[0]["price"], 25_000);
    assert!(red_candidates[0]["default_unit_id"].is_string());

    let purple = &detections[1]["candidates"].as_array().unwrap();
    assert_eq!(purple.len(), 2);
    approx(purple[0]["similarity"].as_f64().unwrap(), 0.707);
    approx(
        purple[0]["similarity"].as_f64().unwrap(),
        purple[1]["similarity"].as_f64().unwrap(),
    );
    let grey = &detections[2]["candidates"].as_array().unwrap();
    approx(grey[0]["similarity"].as_f64().unwrap(), 0.577);

    let left_x: Vec<f64> = detections
        .iter()
        .map(|detection| detection["bbox"][0].as_f64().unwrap())
        .collect();
    assert!(
        left_x[0] < left_x[1] && left_x[1] < left_x[2],
        "display order is left-to-right: {left_x:?}"
    );
    assert_eq!(body["pipeline"]["segmenter"], "mobilesam-onnx@1");
    assert_eq!(body["pipeline"]["embedder"], "colour@1");
    for key in ["segment", "embed", "search", "total"] {
        assert!(
            body["timings_ms"][key].is_i64(),
            "timings_ms.{key} missing: {}",
            body["timings_ms"]
        );
    }
    assert!(body["image"]["id"].is_string());
    assert_eq!(body["mode"], "multi");
    assert_eq!(body["purpose"], "checkout");

    let (image_id, catalog_version) = assert_persisted(&pool, store_id, &scan_id, red).await;
    assert_eq!(body["image"]["id"], image_id.to_string());
    assert_eq!(body["pipeline"]["catalog_version"], catalog_version);
    assert_eq!(body["gallery_epoch"], 7);
    assert_eq!(body["policy_id"], policy_id);
    let mut proposals = std::collections::HashSet::new();
    for (detection, presentation) in detections.iter().zip(["accept", "ask", "unknown"]) {
        let proposal: Uuid = serde_json::from_value(detection["proposal_id"].clone()).unwrap();
        assert!(proposals.insert(proposal));
        let (row, dimensions, ttl): (Value, i32, bool) = sqlx::query_as(
            "SELECT to_jsonb(o) - 'embedding', vector_dims(embedding),
                    expires_at = created_at + interval '30 days'
             FROM recognition_observations o WHERE store_id = $1 AND proposal_id = $2",
        )
        .bind(store_id)
        .bind(proposal)
        .fetch_one(&pool)
        .await
        .unwrap();
        assert_eq!(row["scan_id"], scan_id);
        assert_eq!(row["detection_id"], detection["id"]);
        assert_ne!(row["proposal_id"], detection["id"]);
        assert_eq!(row["presentation"], presentation);
        assert!(row["rendered_at"].is_null());
        assert_eq!(row["propensity"], 1.0);
        let bandit = &row["presentation_metadata"];
        assert_eq!(bandit["executed_action"], presentation);
        assert!(bandit["shadow_action"].is_string());
        assert!(
            bandit["feasible_actions"]
                .as_array()
                .unwrap()
                .contains(&json!(presentation))
        );
        assert!(bandit["context"]["proposal_quality"].is_number());
        assert_eq!(row["model_key"], "colour@1");
        let observed_bbox: [f32; 4] = serde_json::from_value(row["bbox"].clone()).unwrap();
        let response_bbox: [f32; 4] = serde_json::from_value(detection["bbox"].clone()).unwrap();
        assert_eq!(observed_bbox, response_bbox);
        assert_eq!(row["gallery_epoch"], 7);
        assert_eq!(row["policy_id"], policy_id);
        assert_eq!(
            row["feature_version"],
            taphoa_api::recognition::reranker::FEATURE_SCHEMA_VERSION
        );
        assert_eq!(dimensions, 384);
        assert!(ttl);
        assert_eq!(
            row["candidate_features"][0]["product_id"],
            detection["candidates"][0]["product_id"]
        );
    }
    let suppressed: Value = sqlx::query_scalar(
        "SELECT to_jsonb(o) - 'embedding' FROM recognition_observations o
         WHERE store_id = $1 AND scan_id::text = $2 AND presentation = 'suppressed'",
    )
    .bind(store_id)
    .bind(&scan_id)
    .fetch_one(&pool)
    .await
    .unwrap();
    assert!(suppressed["detection_id"].is_null());
    assert!(suppressed["rendered_at"].is_null());
    assert!(suppressed["propensity"].is_null());
    let bbox: [f32; 4] = serde_json::from_value(suppressed["bbox"].clone()).unwrap();
    assert_eq!(bbox, [14.0, 14.0, 40.0, 40.0]);
    assert_eq!(
        suppressed["candidate_features"][0]["product_id"],
        red.to_string()
    );
    assert_eq!(suppressed["policy_id"], policy_id);
    assert_eq!(suppressed["gallery_epoch"], 7);
    // A later gallery publication and exposure purge cannot change a scan's identifiers.
    sqlx::query(
        "UPDATE recognition_store_state SET epoch = 8, policy_id = NULL WHERE store_id = $1",
    )
    .bind(store_id)
    .execute(&pool)
    .await
    .unwrap();
    sqlx::query("DELETE FROM recognition_observations WHERE store_id = $1")
        .bind(store_id)
        .execute(&pool)
        .await
        .unwrap();
    let (status, fetched) = get_scan(&app, &token, &scan_id).await;
    assert_eq!(status, StatusCode::OK, "{fetched}");
    assert_eq!(fetched["gallery_epoch"], 7);
    assert_eq!(fetched["policy_id"], policy_id);
    for (i, detection) in detections.iter().enumerate() {
        assert_eq!(
            fetched["detections"][i]["proposal_id"],
            detection["proposal_id"]
        );
    }

    let latest: i64 =
        sqlx::query_scalar("SELECT COALESCE(max(seq), 0) FROM change_log WHERE store_id = $1")
            .bind(store_id)
            .fetch_one(&pool)
            .await
            .unwrap();
    assert_eq!(catalog_version, latest);
    let _ = blue;
}

#[tokio::test]
#[ignore = "real services required; DATABASE_URL, REDIS_URL and all AWS_* storage variables"]
async fn active_policy_reranks_with_one_basket_signal_and_preserves_the_visual_floor() {
    use taphoa_api::recognition::reranker::{
        FEATURE_SCHEMA_VERSION, RerankerWeights, rollback_store_policy,
    };

    let mut segments = scan_segments();
    segments.push(segment([4., 4., 20., 20.], 0.91));
    let Some((app, state, index)) = build_state(segments).await else {
        return;
    };
    let pool = state.postgres.unwrap();
    let (store_id, member_id, token) = create_store(&app).await;
    let (red, blue) = seed_products(&pool, store_id, member_id, &index).await;
    let mut tx = pool.begin().await.unwrap();
    let policy_id: i64 = sqlx::query_scalar(
        "INSERT INTO recognition_policies (store_id, model_key, feature_schema_version, weights, gates, bandit_config)
         VALUES ($1, 'colour@1', $2, $3, $4, $5) RETURNING id",
    )
    .bind(store_id)
    .bind(FEATURE_SCHEMA_VERSION)
    .bind(json!(RerankerWeights { store_cooccurrence: 1.0, ..RerankerWeights::global_prior() }))
    .bind(json!({"store_cooccurrence": [{"products": [red, blue], "signal": 1.0}]}))
    .bind(json!({"mode": "shadow"}))
    .fetch_one(&mut *tx).await.unwrap();
    sqlx::query(
        "INSERT INTO recognition_store_state (store_id, model_key, policy_id)
                 VALUES ($1, 'colour@1', $2) ON CONFLICT (store_id, model_key)
                 DO UPDATE SET policy_id = EXCLUDED.policy_id",
    )
    .bind(store_id)
    .bind(policy_id)
    .execute(&mut *tx)
    .await
    .unwrap();
    tx.commit().await.unwrap();

    let (status, body, _) = post_scan(&app, &token, Some(&draw_photo()), &[]).await;
    assert_eq!(status, StatusCode::CREATED, "{body}");
    assert_eq!(body["policy_id"], policy_id);
    let detections = body["detections"].as_array().unwrap();
    let purple = detections
        .iter()
        .find(|d| d["match"] == "ambiguous")
        .unwrap();
    assert_eq!(purple["candidates"][0]["product_id"], blue.to_string());
    let grey = detections.iter().find(|d| d["match"] == "unknown").unwrap();
    for (detection, action) in [(purple, "ask"), (grey, "unknown")] {
        let proposal_id: Uuid = serde_json::from_value(detection["proposal_id"].clone()).unwrap();
        let (features, presentation, propensity): (Value, String, f32) = sqlx::query_as(
            "SELECT candidate_features, presentation, propensity FROM recognition_observations
             WHERE store_id = $1 AND proposal_id = $2",
        )
        .bind(store_id)
        .bind(proposal_id)
        .fetch_one(&pool)
        .await
        .unwrap();
        assert_eq!(presentation, action);
        assert_eq!(propensity, 1.0);
        let blue = features
            .as_array()
            .unwrap()
            .iter()
            .find(|candidate| candidate["product_id"] == blue.to_string())
            .unwrap();
        assert_eq!(blue["store_cooccurrence"], 1.0);
        // The candidate similarity includes any agreement from the tight masked crop.
        let delta = blue["rerank_score"]
            .as_f64()
            .zip(blue["similarity"].as_f64())
            .map(|(score, visual)| score - visual);
        if action == "ask" {
            assert!((delta.unwrap() - 0.02).abs() < 1e-6);
        } else {
            assert_eq!(delta, None);
        }
    }
    let mut tx = pool.begin().await.unwrap();
    assert_eq!(
        rollback_store_policy(&mut tx, store_id, "colour@1", None)
            .await
            .unwrap(),
        None
    );
    tx.commit().await.unwrap();
    let (status, body, _) = post_scan(&app, &token, Some(&draw_photo()), &[]).await;
    assert_eq!(status, StatusCode::CREATED, "{body}");
    assert!(body["policy_id"].is_null());
}

#[tokio::test]
#[ignore = "real services required; DATABASE_URL, REDIS_URL and all AWS_* storage variables"]
async fn multi_scan_tight_crops_improve_supported_skus_and_leave_weak_proposals_unknown() {
    struct PartialEmbedder;

    impl Embedder for PartialEmbedder {
        fn model(&self) -> &str {
            TestEmbedder.model()
        }

        fn dim(&self) -> usize {
            TestEmbedder.dim()
        }

        fn embed(&self, _: &[u8]) -> Result<Vec<f32>, EmbedError> {
            panic!("scan crops must be embedded in a batch")
        }

        fn embed_crops(&self, crops: &[image::RgbImage]) -> Result<Vec<Vec<f32>>, EmbedError> {
            Ok(crops
                .iter()
                .map(|crop| {
                    let red: f32 = match crop.dimensions() {
                        (44, 48) => 0.79,
                        (22, 24) => 0.59,
                        (40, 40) | (20, 20) => 1.0,
                        dimensions => panic!("unexpected crop {dimensions:?}"),
                    };
                    TestEmbedder.colour_vector(red, (1.0 - red * red).sqrt(), 0.0)
                })
                .collect())
        }
    }

    let Some((app, mut state, index)) = build_state(vec![
        segment([0.0, 4.0, 40.0, 40.0], 0.9),
        segment([140.0, 4.0, 20.0, 20.0], 0.8),
    ])
    .await
    else {
        return;
    };
    let pool = state.postgres.clone().unwrap();
    let (store_id, member_id, token) = create_store(&app).await;
    let (red, _) = seed_products(&pool, store_id, member_id, &index).await;
    state.embedder = Some(Arc::new(PartialEmbedder));
    let app = router(state);

    let (status, body, _) = post_scan(&app, &token, Some(&draw_photo()), &[("top_k", "1")]).await;
    assert_eq!(status, StatusCode::CREATED, "{body}");
    let detections = body["detections"].as_array().unwrap();
    assert_eq!(detections.len(), 2);
    assert_eq!(detections[0]["match"], "matched");
    assert_eq!(
        detections[0]["candidates"][0]["product_id"],
        red.to_string()
    );
    approx(
        detections[0]["candidates"][0]["similarity"]
            .as_f64()
            .unwrap(),
        0.82,
    );
    assert_eq!(detections[1]["match"], "unknown");
    approx(
        detections[1]["candidates"][0]["similarity"]
            .as_f64()
            .unwrap(),
        0.59,
    );
    assert!(
        detections
            .iter()
            .all(|item| item["candidates"].as_array().unwrap().len() == 1)
    );
}

#[tokio::test]
#[ignore = "real services required; DATABASE_URL, REDIS_URL and all AWS_* storage variables"]
async fn enroll_one_image_and_scan_identical_under_siglip2_matches_above_threshold() {
    let Some((_, mut state, _)) = build_state(vec![segment([0., 0., 160., 128.], 0.9)]).await
    else {
        return;
    };
    let embedder = Arc::new(taphoa_recognition::MockEmbedder768);
    state.embedder = Some(embedder.clone());
    state.recognition = taphoa_api::RecognitionConfig::for_model("siglip2").unwrap();
    let pool = state.postgres.clone().unwrap();
    let pg_index = Arc::new(taphoa_api::recognition::pgvector::PgVectorIndex::new(
        pool.clone(),
    ));
    state.vector_index = Some(pg_index.clone() as Arc<dyn VectorIndex>);
    let app = router(state.clone());

    let (store_id, member_id, token) = create_store(&app).await;
    let product_id = Uuid::new_v4();
    sqlx::query(
        "INSERT INTO products (id, store_id, name, price, created_by, request_hash) \
         VALUES ($1, $2, 'Single Enroll Product', 50000, $3, '\\x00'::bytea)",
    )
    .bind(product_id)
    .bind(store_id)
    .bind(member_id)
    .execute(&pool)
    .await
    .unwrap();

    let image_bytes = pink_photo();
    let image_id = Uuid::new_v4();
    let object_key = format!("stores/{store_id}/products/{product_id}/{image_id}.png");
    state
        .storage
        .as_ref()
        .unwrap()
        .put(&object_key, "image/png", image_bytes.clone())
        .await
        .unwrap();

    sqlx::query(
        "INSERT INTO images (id, store_id, object_key, content_type, byte_size, purpose) \
         VALUES ($1, $2, $3, 'image/png', $4, 'enrollment')",
    )
    .bind(image_id)
    .bind(store_id)
    .bind(&object_key)
    .bind(image_bytes.len() as i64)
    .execute(&pool)
    .await
    .unwrap();

    sqlx::query("INSERT INTO product_images (product_id, image_id, position) VALUES ($1, $2, 0)")
        .bind(product_id)
        .bind(image_id)
        .execute(&pool)
        .await
        .unwrap();

    let vector = embedder.embed(&image_bytes).unwrap();
    pg_index
        .upsert(store_id, product_id, image_id, embedder.model(), vector)
        .await
        .unwrap();

    let (status, body, _) = post_scan(&app, &token, Some(&image_bytes), &[]).await;
    assert_eq!(status, StatusCode::CREATED, "{body}");
    Contract::load().assert_conforms("/v1/recognition/scans", "post", status, &body);

    let detections = body["detections"].as_array().unwrap();
    assert_eq!(
        detections.len(),
        1,
        "expected 1 detection from pink_segments"
    );
    assert_eq!(
        detections[0]["match"], "matched",
        "single-enrolled product must match above threshold when scanned: {body}"
    );
    let candidates = detections[0]["candidates"].as_array().unwrap();
    assert!(!candidates.is_empty(), "candidates must not be empty");
    assert_eq!(candidates[0]["product_id"], product_id.to_string());
    let similarity = candidates[0]["similarity"].as_f64().unwrap();
    assert!(
        similarity >= 0.8201577,
        "similarity {similarity} must be above siglip2 match threshold 0.8201577"
    );
    assert!(
        similarity > 0.95,
        "identical image similarity {similarity} should be near 1.0"
    );
}

#[tokio::test]
#[ignore = "real services required; DATABASE_URL, REDIS_URL and all AWS_* storage variables"]
async fn scan_returns_disjoint_downscaled_png_masks() {
    use base64::{Engine, engine::general_purpose::STANDARD};

    let segments = vec![
        segment([30., 30., 72., 60.], 0.93),
        segment([90., 30., 72., 60.], 0.97),
        segment([110., 40., 24., 30.], 0.91),
    ];
    let (app, _, _) = build_state(segments).await.expect("integration services");
    let (_, _, token) = create_store(&app).await;
    let photo = encode_png(image::RgbImage::new(384, 192));
    let (status, body, _) = post_scan(&app, &token, Some(&photo), &[]).await;
    assert_eq!(status, StatusCode::CREATED, "{body}");
    let detections = body["detections"].as_array().unwrap();
    assert_eq!(detections.len(), 2, "{detections:?}");
    assert_eq!(detections[0]["bbox"][0], 30.0);
    assert_eq!(detections[1]["bbox"][0], 90.0);
    let masks: Vec<_> = detections
        .iter()
        .map(|detection| {
            let mask = &detection["mask"];
            assert_eq!(mask["width"], 256);
            assert_eq!(mask["height"], 128);
            let png = STANDARD
                .decode(mask["png_base64"].as_str().unwrap())
                .unwrap();
            let decoded = image::load_from_memory_with_format(&png, image::ImageFormat::Png)
                .unwrap()
                .into_rgba8();
            assert_eq!(decoded.dimensions(), (256, 128));
            assert!(decoded.pixels().all(|pixel| matches!(pixel[3], 0 | 255)));
            decoded
        })
        .collect();
    assert_eq!(masks[0][(30, 30)][3], 255);
    assert_eq!(masks[0][(62, 30)][3], 0);
    assert_eq!(masks[1][(62, 30)][3], 255);
    assert!(
        masks[0]
            .pixels()
            .zip(masks[1].pixels())
            .all(|(a, b)| a[3] == 0 || b[3] == 0)
    );
    Contract::load().assert_conforms("/v1/recognition/scans", "post", status, &body);
    let (status, fetched) = get_scan(&app, &token, body["id"].as_str().unwrap()).await;
    assert_eq!(status, StatusCode::OK, "{fetched}");
    assert!(fetched["detections"][0].get("mask").is_none());
}

#[tokio::test]
#[ignore = "real services required; DATABASE_URL, REDIS_URL and all AWS_* storage variables"]
async fn scan_caps_weak_unknown_proposals_in_score_order() {
    let segments = (0..12)
        .map(|i| {
            let score = if i == 0 {
                0.97
            } else {
                0.92 + i as f32 * 0.002
            };
            segment([i as f32 * 32., 0., 24., 24.], score)
        })
        .collect();
    let (app, _, _) = build_state(segments).await.expect("integration services");
    let (_, _, token) = create_store(&app).await;
    let photo = encode_png(image::RgbImage::new(384, 48));
    let (status, body, _) = post_scan(&app, &token, Some(&photo), &[]).await;
    assert_eq!(status, StatusCode::CREATED, "{body}");
    let detections = body["detections"].as_array().unwrap();
    assert!(
        detections
            .iter()
            .all(|detection| detection["match"] == "unknown")
    );
    let x: Vec<_> = detections
        .iter()
        .map(|detection| detection["bbox"][0].as_f64().unwrap())
        .collect();
    assert_eq!(x, [0., 128., 160., 192., 224., 256., 288., 320., 352.]);
}

/// Exercise empty/singleton arrays as well as a full 24-detection multi scan.
/// Distinct boxes and mixed colours catch array alignment, ordering and JSONB
/// snapshot regressions; embeddings are read directly because the API hides them.
#[tokio::test]
#[ignore = "real services required; DATABASE_URL, REDIS_URL and all AWS_* storage variables"]
async fn multi_scan_many_detections_round_trips_unchanged() {
    for count in [0, 1, 24] {
        let mut photo = image::RgbImage::new(384, 256);
        let mut segments = Vec::new();
        let colours = [RED, PURPLE, GREY, BLUE];
        for i in 0..count {
            let (x, y) = ((i % 6) * 64, (i / 6) * 64);
            let colour = colours[i as usize % colours.len()];
            for py in y..y + 64 {
                for px in x..x + 64 {
                    photo.put_pixel(px, py, image::Rgb(colour));
                }
            }
            segments.push(segment(
                [x as f32 + 16., y as f32 + 16., 20. + (i % 3) as f32, 24.],
                0.5 + i as f32 * 0.015,
            ));
        }
        // The segmenter order deliberately disagrees with row-major display order.
        let Some((app, state, index)) = build_state(segments.iter().rev().cloned().collect()).await
        else {
            return;
        };
        let pool = state.postgres.clone().unwrap();
        let (store_id, member_id, token) = create_store(&app).await;
        seed_products(&pool, store_id, member_id, &index).await;
        let photo = encode_png(photo);
        let expected_embeddings = expected_crop_embeddings(&photo, &segments);
        let (status, body, _) = post_scan(&app, &token, Some(&photo), &[("mode", "multi")]).await;
        assert_eq!(status, StatusCode::CREATED, "{body}");
        let scan_id = body["id"].as_str().unwrap();
        let posted = body["detections"].as_array().unwrap();
        assert_eq!(posted.len(), count as usize);
        let (status, fetched) = get_scan(&app, &token, scan_id).await;
        assert_eq!(status, StatusCode::OK, "{fetched}");
        assert_eq!(body["gallery_epoch"], 0);
        assert!(body["policy_id"].is_null());
        for key in [
            "id",
            "mode",
            "purpose",
            "pipeline",
            "created_at",
            "gallery_epoch",
            "policy_id",
        ] {
            assert_eq!(fetched[key], body[key], "{key}");
        }
        let stored: Vec<(Value, Option<pgvector::Vector>, Value)> = sqlx::query_as(
            "SELECT to_jsonb(d) - 'embedding', d.embedding, to_jsonb(i) \
             FROM detections d JOIN images i ON i.id = d.crop_image_id \
             WHERE d.scan_id = $1 ORDER BY d.position",
        )
        .bind(scan_id.parse::<Uuid>().unwrap())
        .fetch_all(&pool)
        .await
        .unwrap();
        assert_eq!(stored.len(), posted.len());
        for (position, ((row, embedding, crop), expected)) in
            stored.iter().zip(&segments).enumerate()
        {
            let detection = &posted[position];
            let loaded = &fetched["detections"][position];
            for key in ["id", "match"] {
                assert_eq!(row[key], detection[key], "persisted {key} at {position}");
            }
            for key in ["id", "bbox", "score", "match", "proposal_id"] {
                assert_eq!(loaded[key], detection[key], "GET {key} at {position}");
            }
            assert_eq!(row["position"], position);
            assert_eq!(row["store_id"], store_id.to_string());
            assert_eq!(row["scan_id"], scan_id);
            let bbox: [f32; 4] = serde_json::from_value(row["bbox"].clone()).unwrap();
            assert_eq!(bbox, expected.bbox);
            assert_eq!(
                bbox,
                serde_json::from_value::<[f32; 4]>(detection["bbox"].clone()).unwrap()
            );
            assert!((row["score"].as_f64().unwrap() - f64::from(expected.score)).abs() < 1e-7);
            assert!(
                (row["score"].as_f64().unwrap() - detection["score"].as_f64().unwrap()).abs()
                    < 1e-7
            );
            assert_eq!(row["area"], expected.area);
            assert_eq!(row["crop_image_id"], crop["id"]);
            assert_eq!(crop["store_id"], store_id.to_string());
            assert_eq!(crop["uploaded_by"], member_id.to_string());
            assert_eq!(crop["content_type"], "image/jpeg");
            assert_eq!(crop["purpose"], "crop");
            assert!(crop["byte_size"].as_i64().unwrap() > 0);
            let crop_key = crop["object_key"].as_str().unwrap();
            assert!(detection["crop_url"].as_str().unwrap().contains(crop_key));
            // Presigned URLs are generated afresh; all persisted candidate fields
            // must agree, including their order and optional default unit ids.
            let snapshots = row["candidates"].as_array().unwrap();
            let candidates = detection["candidates"].as_array().unwrap();
            assert_eq!(snapshots.len(), candidates.len());
            for (snapshot, candidate) in snapshots.iter().zip(candidates) {
                for key in ["product_id", "name", "price", "default_unit_id"] {
                    assert_eq!(snapshot[key], candidate[key]);
                }
                // JSONB stores the f32 snapshot through serde_json::Value;
                // the API serializes f32 directly with shorter decimal text.
                assert!(
                    (snapshot["similarity"].as_f64().unwrap()
                        - candidate["similarity"].as_f64().unwrap())
                    .abs()
                        < 1e-7
                );
            }
            assert_eq!(loaded["candidates"], detection["candidates"]);
            assert_eq!(
                embedding.as_ref().unwrap().to_vec(),
                expected_embeddings[position],
            );
        }
        let crops: i64 = sqlx::query_scalar(
            "SELECT count(*) FROM images WHERE store_id = $1 AND purpose = 'crop'",
        )
        .bind(store_id)
        .fetch_one(&pool)
        .await
        .unwrap();
        assert_eq!(crops, i64::from(count));
        let completed: i64 = sqlx::query_scalar(
            "SELECT count(*) FROM outbox_events WHERE store_id = $1 AND type = 'scan.completed' \
             AND payload->'data'->>'scan_id' = $2",
        )
        .bind(store_id)
        .bind(scan_id)
        .fetch_one(&pool)
        .await
        .unwrap();
        assert_eq!(completed, 1);
    }
}

/// Production has a high-latency database connection. Model that occupancy at
/// checkout so an unbounded fan-out exhausts the acquire budget deterministically,
/// even when the local database can execute an empty-store search instantly.
#[tokio::test]
#[ignore = "real services required; DATABASE_URL, REDIS_URL and all AWS_* storage variables"]
async fn multi_scan_uses_one_pool_connection_with_slow_checkouts() {
    use sqlx::postgres::PgPoolOptions;
    use std::time::Duration;
    use taphoa_api::recognition::pgvector::PgVectorIndex;

    let segments = (0..24)
        .map(|i| segment([(i % 6) as f32 * 64., (i / 6) as f32 * 64., 32., 32.], 0.97))
        .collect();
    let (app, mut state, _) = build_state(segments).await.expect("real services required");
    let (store_id, _, token) = create_store(&app).await;
    let pool = PgPoolOptions::new()
        .max_connections(1)
        .min_connections(1)
        .acquire_timeout(Duration::from_millis(500))
        .before_acquire(|_, _| {
            Box::pin(async {
                tokio::time::sleep(Duration::from_millis(50)).await;
                Ok(true)
            })
        })
        .connect(&std::env::var("DATABASE_URL").unwrap())
        .await
        .unwrap();
    state.postgres = Some(pool.clone());
    state.vector_index = Some(Arc::new(PgVectorIndex::new(pool.clone())));
    let app = router(state);
    let photo = encode_png(image::RgbImage::from_pixel(384, 256, image::Rgb(RED)));
    let (status, body, _) = post_scan(&app, &token, Some(&photo), &[("mode", "multi")]).await;
    assert_eq!(status, StatusCode::CREATED, "size-one pool: {body}");
    Contract::load().assert_conforms("/v1/recognition/scans", "post", status, &body);
    let detections = body["detections"].as_array().unwrap();
    assert_eq!(detections.len(), 24);
    for (position, detection) in detections.iter().enumerate() {
        assert_eq!(detection["match"], "unknown");
        assert_eq!(detection["candidates"], json!([]));
        assert_eq!(
            detection["bbox"][0].as_f64().unwrap(),
            ((position % 6) * 64) as f64
        );
        assert_eq!(
            detection["bbox"][1].as_f64().unwrap(),
            ((position / 6) * 64) as f64
        );
    }
    assert!(body["timings_ms"]["search"].as_i64().unwrap() >= 50);
    let (status, fetched) = get_scan(&app, &token, body["id"].as_str().unwrap()).await;
    assert_eq!(status, StatusCode::OK, "{fetched}");
    assert_eq!(fetched["timings_ms"], body["timings_ms"]);
    sqlx::query("DELETE FROM stores WHERE id = $1")
        .bind(store_id)
        .execute(&pool)
        .await
        .unwrap();
}

#[tokio::test]
#[ignore = "real services required; DATABASE_URL, REDIS_URL and all AWS_* storage variables"]
async fn get_scan_and_cross_store_404() {
    let Some((app, state, index)) = build_state(scan_segments()).await else {
        return;
    };
    let pool = state.postgres.clone().unwrap();
    let (store_id, member_id, token) = create_store(&app).await;
    let (red, blue) = seed_products(&pool, store_id, member_id, &index).await;
    let (_, posted, _) = post_scan(&app, &token, Some(&draw_photo()), &[]).await;
    let scan_id = posted["id"].as_str().unwrap().to_owned();
    let _ = (store_id, red, blue);

    let (status, body) = get_scan(&app, &token, &scan_id).await;
    assert_eq!(status, StatusCode::OK, "{body}");
    assert_eq!(body["id"], scan_id);
    Contract::load().assert_conforms("/v1/recognition/scans/{scanId}", "get", status, &body);
    assert_eq!(body["detections"][0]["match"], "matched");
    assert!(body["detections"][0]["crop_url"].is_string());

    let (_, _, other) = create_store(&app).await;
    let (status, body) = get_scan(&app, &other, &scan_id).await;
    assert_eq!(status, StatusCode::NOT_FOUND, "{body}");
    assert_eq!(body["code"], "not_found");

    let (status, body) = get_scan(&app, &token, &Uuid::new_v4().to_string()).await;
    assert_eq!(status, StatusCode::NOT_FOUND, "{body}");
    assert_eq!(body["code"], "not_found");
}

#[tokio::test]
#[ignore = "real services required; DATABASE_URL, REDIS_URL and all AWS_* storage variables"]
async fn request_validation() {
    let Some((app, _, _)) = build_state(scan_segments()).await else {
        return;
    };
    let (_, _, token) = create_store(&app).await;
    let photo = draw_photo();

    let (status, body, _) = post_scan(&app, "not-a-token", Some(&photo), &[]).await;
    assert_eq!(status, StatusCode::UNAUTHORIZED, "{body}");
    let (status, body, _) = post_scan(&app, &token, Some(&photo), &[("mode", "pano")]).await;
    assert_eq!(status, StatusCode::BAD_REQUEST, "{body}");
    let (status, body, _) = post_scan(&app, &token, Some(&photo), &[("top_k", "6")]).await;
    assert_eq!(status, StatusCode::BAD_REQUEST, "{body}");
    let (status, body, _) = post_scan(&app, &token, None, &[("mode", "multi")]).await;
    assert_eq!(status, StatusCode::BAD_REQUEST, "{body}");

    let (status, body, _) = post_scan(&app, &token, Some(&[7u8; 8192]), &[]).await;
    assert_eq!(status, StatusCode::UNSUPPORTED_MEDIA_TYPE, "{body}");
    assert_eq!(body["code"], "unsupported_media_type");

    let response = app
        .clone()
        .oneshot(
            Request::post("/v1/recognition/scans")
                .header("content-type", "multipart/form-data; boundary=SCAN")
                .header("authorization", format!("Bearer {token}"))
                .header("x-forwarded-for", unique_ip())
                .body(Body::from(build_flagged_body("text/plain", &photo)))
                .unwrap(),
        )
        .await
        .unwrap();
    let (status, body, _) = read(response).await;
    assert_eq!(status, StatusCode::UNSUPPORTED_MEDIA_TYPE, "{body}");

    let (status, body, _) = post_scan(&app, &token, Some(&vec![7u8; 11 << 20]), &[]).await;
    assert_eq!(status, StatusCode::PAYLOAD_TOO_LARGE, "{body}");
}

fn build_flagged_body(content_type: &str, bytes: &[u8]) -> Vec<u8> {
    let mut body = Vec::new();
    body.extend_from_slice(
        "--SCAN\r\ncontent-disposition: form-data; name=\"image\"; filename=\"photo.png\"\r\n"
            .as_bytes(),
    );
    body.extend_from_slice(format!("content-type: {content_type}\r\n\r\n").as_bytes());
    body.extend_from_slice(bytes);
    body.extend_from_slice(b"\r\n--SCAN--\r\n");
    body
}

async fn upload_image(app: &Router, token: &str, bytes: &[u8]) -> (StatusCode, Value) {
    let mut body = Vec::new();
    body.extend_from_slice(
        "--SCAN\r\ncontent-disposition: form-data; name=\"purpose\"\r\n\r\ncheckout\r\n".as_bytes(),
    );
    body.extend_from_slice(
        "--SCAN\r\ncontent-disposition: form-data; name=\"image\"; filename=\"photo.png\"\r\ncontent-type: image/png\r\n\r\n"
            .as_bytes(),
    );
    body.extend_from_slice(bytes);
    body.extend_from_slice(b"\r\n--SCAN--\r\n");
    let response = app
        .clone()
        .oneshot(
            Request::post("/v1/images")
                .header("content-type", "multipart/form-data; boundary=SCAN")
                .header("authorization", format!("Bearer {token}"))
                .header("x-forwarded-for", unique_ip())
                .body(Body::from(body))
                .unwrap(),
        )
        .await
        .unwrap();
    let (status, result, _) = read(response).await;
    (status, result)
}

#[tokio::test]
#[ignore = "real services required; DATABASE_URL, REDIS_URL and all AWS_* storage variables"]
async fn image_id_path_reuses_the_row() {
    let Some((app, state, index)) = build_state(vec![segment([20., 20., 60., 60.], 0.9)]).await
    else {
        return;
    };
    let pool = state.postgres.clone().unwrap();
    let (store_id, member_id, token) = create_store(&app).await;
    let (red, blue) = seed_products(&pool, store_id, member_id, &index).await;
    let (status, uploaded) = upload_image(&app, &token, &pink_photo()).await;
    assert_eq!(status, StatusCode::CREATED, "{uploaded}");
    let image_id = uploaded["id"].as_str().unwrap().to_owned();

    let (status, body, _) = post_scan(
        &app,
        &token,
        None,
        &[("image_id", &image_id), ("purpose", "checkout")],
    )
    .await;
    assert_eq!(status, StatusCode::CREATED, "{body}");
    Contract::load().assert_conforms("/v1/recognition/scans", "post", status, &body);
    assert_eq!(body["image"]["id"], image_id, "the uploaded row is reused");
    assert_eq!(body["detections"][0]["match"], "matched");

    let unknown = Uuid::new_v4().to_string();
    let (status, body, _) = post_scan(&app, &token, None, &[("image_id", &unknown)]).await;
    assert_eq!(status, StatusCode::NOT_FOUND, "{body}");
    let (status, body, _) = post_scan(&app, &token, None, &[("image_id", "zz")]).await;
    assert_eq!(status, StatusCode::BAD_REQUEST, "{body}");
    let _ = (red, blue);
}

#[tokio::test]
#[ignore = "real services required; DATABASE_URL and REDIS_URL"]
async fn busy_returns_retry_after() {
    let Some((app, state, _)) = build_state(scan_segments()).await else {
        return;
    };
    let (_, _, token) = create_store(&app).await;
    let permit = state.inference_slots.clone().acquire_owned().await.unwrap();
    let (status, body, headers) = post_scan(&app, &token, Some(&draw_photo()), &[]).await;
    assert_eq!(status, StatusCode::SERVICE_UNAVAILABLE, "{body}");
    assert_eq!(body["code"], "unavailable");
    assert_eq!(headers.get("retry-after"), Some(&"1".parse().unwrap()));
    drop(permit);
    let (status, body, _) = post_scan(&app, &token, Some(&draw_photo()), &[]).await;
    assert_eq!(status, StatusCode::CREATED, "{body}");
}

#[tokio::test]
#[ignore = "real services required; DATABASE_URL, REDIS_URL and all AWS_* storage variables"]
async fn rejected_formats_and_errors_release_the_inference_slot() {
    let Some((app, state, _)) = build_state(scan_segments()).await else {
        return;
    };
    let (_, _, token) = create_store(&app).await;

    // Declared as image/png, but WebP and GIF bytes never reach a decoder: 415 before any work.
    for fake in [&b"RIFF\0\0\0\0WEBPVP8 payload"[..], &b"GIF89a payload"[..]] {
        let (status, body, _) = post_scan(&app, &token, Some(fake), &[]).await;
        assert_eq!(status, StatusCode::UNSUPPORTED_MEDIA_TYPE, "{body}");
        assert_eq!(state.inference_slots.available_permits(), 1);
    }

    // A truncated JPEG passes the magic-byte check and fails inside the blocking task.
    let (status, body, _) = post_scan(&app, &token, Some(b"\xff\xd8\xff\xe0 truncated"), &[]).await;
    assert_eq!(status, StatusCode::BAD_REQUEST, "{body}");
    assert_eq!(
        state.inference_slots.available_permits(),
        1,
        "the permit must be released after an inference error"
    );

    // The slot is still usable.
    let (status, body, _) = post_scan(&app, &token, Some(&draw_photo()), &[]).await;
    assert_eq!(status, StatusCode::CREATED, "{body}");
    assert_eq!(state.inference_slots.available_permits(), 1);
}

#[tokio::test]
#[ignore = "real services required; DATABASE_URL, REDIS_URL and all AWS_* storage variables"]
async fn missing_models_are_unavailable() {
    let Some((_app, mut state, _)) = build_state(scan_segments()).await else {
        return;
    };
    state.segmenter = None;
    let app = router(state.clone());
    let (_, _, token) = create_store(&app).await;
    let (status, body, headers) = post_scan(&app, &token, Some(&draw_photo()), &[]).await;
    assert_eq!(status, StatusCode::SERVICE_UNAVAILABLE, "{body}");
    assert_eq!(body["code"], "unavailable");
    assert!(headers.get("retry-after").is_none());
}

#[tokio::test]
#[ignore = "real services required; DATABASE_URL, REDIS_URL and all AWS_* storage variables"]
async fn scan_can_match_an_unmasked_reference_after_a_weak_cutout_match() {
    let bbox = [20., 20., 40., 40.];
    let proposal = segment(bbox, 0.9);
    let Some((app, state, index)) = build_state(vec![proposal.clone()]).await else {
        return;
    };
    let (store_id, member_id, token) = create_store(&app).await;
    let (red, _) = seed_products(
        state.postgres.as_ref().unwrap(),
        store_id,
        member_id,
        &index,
    )
    .await;
    let photo = encode_png(image::RgbImage::from_fn(80, 80, |x, y| {
        if (20..60).contains(&x) && (20..60).contains(&y) {
            image::Rgb([0; 3])
        } else {
            image::Rgb(RED)
        }
    }));
    let masked = expected_crop_embeddings(&photo, &[proposal]);
    assert!(
        index
            .search(store_id, TestEmbedder.model(), &masked[0], 2)
            .await
            .unwrap()[0]
            .similarity
            < 0.6
    );

    let (status, body, _) = post_scan(&app, &token, Some(&photo), &[("mode", "multi")]).await;
    assert_eq!(status, StatusCode::CREATED, "{body}");
    assert_eq!(body["detections"][0]["match"], "matched", "{body}");
    assert_eq!(
        body["detections"][0]["candidates"][0]["product_id"],
        json!(red)
    );
}

#[tokio::test]
#[ignore = "real services required; DATABASE_URL, REDIS_URL and all AWS_* storage variables"]
async fn enrollment_duplicate_threshold_lowers_match() {
    let Some((app, state, index)) = build_state(pink_segments()).await else {
        return;
    };
    let pool = state.postgres.clone().unwrap();
    let (store_id, member_id, token) = create_store(&app).await;
    let (red, blue) = seed_products(&pool, store_id, member_id, &index).await;
    let photo = pink_photo();

    let (_, checkout, _) = post_scan(&app, &token, Some(&photo), &[]).await;
    assert_eq!(checkout["detections"][0]["match"], "matched", "{checkout}");
    let (_, enrollment, _) =
        post_scan(&app, &token, Some(&photo), &[("purpose", "enrollment")]).await;
    assert_eq!(
        enrollment["detections"][0]["match"], "ambiguous",
        "0.83 must be under the 0.88 duplicate threshold: {enrollment}"
    );
    let _ = (store_id, red, blue);
}

#[tokio::test]
#[ignore = "real services required; DATABASE_URL, REDIS_URL and all AWS_* storage variables"]
async fn scan_without_detector_has_document_signal() {
    let (app, _, _) = build_state(scan_segments())
        .await
        .expect("test services configured");
    let (_, _, token) = create_store(&app).await;
    let (status, body, _) = post_scan(&app, &token, Some(&draw_photo()), &[]).await;
    assert_eq!(status, StatusCode::CREATED, "{body}");
    assert_eq!(
        body["document"],
        json!({"detected":false,"score":0.0,"text_lines":0,"line_boxes":[]})
    );
}

#[tokio::test]
#[ignore = "real services required; DATABASE_URL, REDIS_URL and all AWS_* storage variables"]
async fn scan_fake_document_detector_true_false_and_get() {
    use taphoa_recognition::ocr::{FakeTextDetector, TextBox};
    let (_, mut state, _) = build_state(scan_segments())
        .await
        .expect("test services configured");
    for detected in [true, false] {
        state.text_detector = Some(Arc::new(FakeTextDetector {
            boxes: if detected {
                (0..6)
                    .map(|i| TextBox {
                        bbox: [0., i as f32 * 20., 100., 10.],
                        score: 0.9,
                    })
                    .collect()
            } else {
                vec![]
            },
        }));
        let app = router(state.clone());
        let (_, _, token) = create_store(&app).await;
        let (status, body, _) = post_scan(&app, &token, Some(&draw_photo()), &[]).await;
        assert_eq!(status, StatusCode::CREATED, "{body}");
        assert_eq!(body["document"]["detected"], detected);
        assert_eq!(body["document"]["text_lines"], if detected { 6 } else { 0 });
        let expected_boxes: Vec<_> = if detected {
            (0..6)
                .map(|i| json!([0., i as f32 * 20. / 128., 100. / 160., 10. / 128.]))
                .collect()
        } else {
            vec![]
        };
        assert_eq!(body["document"]["line_boxes"], json!(expected_boxes));
        Contract::load().assert_conforms("/v1/recognition/scans", "post", status, &body);
        let (status, got) = get_scan(&app, &token, body["id"].as_str().unwrap()).await;
        assert_eq!(status, StatusCode::OK);
        assert_eq!(got["document"], body["document"]);
        Contract::load().assert_conforms("/v1/recognition/scans/{scanId}", "get", status, &got);
        // Old timing snapshots keep their detection/count when boxes are absent.
        sqlx::query("UPDATE scans SET timings = timings #- '{document,line_boxes}' WHERE id = $1")
            .bind(body["id"].as_str().unwrap().parse::<Uuid>().unwrap())
            .execute(state.postgres.as_ref().unwrap())
            .await
            .unwrap();
        let (status, legacy) = get_scan(&app, &token, body["id"].as_str().unwrap()).await;
        assert_eq!(status, StatusCode::OK);
        let mut expected = body["document"].clone();
        expected["line_boxes"] = json!([]);
        assert_eq!(legacy["document"], expected);
    }
}

const PROBES: &str = "/v1/recognition/document-probes";

/// Auth uses real membership rows; the preview has no storage or other inference ports.
async fn probe_state(with_detector: bool) -> AppState {
    use taphoa_recognition::ocr::{FakeTextDetector, TextBox};
    let mut state = AppState::connect(
        Some(&std::env::var("DATABASE_URL").expect("DATABASE_URL")),
        Some(&std::env::var("REDIS_URL").expect("REDIS_URL")),
        None,
    )
    .await
    .unwrap();
    common::clerk::install(&mut state);
    state.client_ip = taphoa_api::ratelimit::ClientIpSource::ForwardedFor { hops: 1 };
    if with_detector {
        state.text_detector = Some(Arc::new(FakeTextDetector {
            boxes: (0..6)
                .rev()
                .flat_map(|i| {
                    [
                        TextBox {
                            bbox: [0., i as f32 * 20., 40., 10.],
                            score: 0.9,
                        },
                        TextBox {
                            bbox: [60., i as f32 * 20., 40., 10.],
                            score: 0.9,
                        },
                    ]
                })
                .collect(),
        }));
    }
    state
}

#[tokio::test]
#[ignore = "requires DATABASE_URL and REDIS_URL"]
async fn document_probe_returns_grouped_signal_without_scan_services_or_writes() {
    let state = probe_state(true).await;
    assert!(state.storage.is_none());
    assert!(state.segmenter.is_none());
    assert!(state.embedder.is_none());
    assert!(state.vector_index.is_none());
    let app = router(state.clone());
    let (store_id, _, token) = create_store(&app).await;
    let pool = state.postgres.as_ref().unwrap();
    let counts = || async {
        sqlx::query_as::<_, (i64, i64)>(
            "SELECT (SELECT count(*) FROM scans WHERE store_id=$1), (SELECT count(*) FROM images WHERE store_id=$1)"
        ).bind(store_id).fetch_one(pool).await.unwrap()
    };
    let before = counts().await;
    let png = draw_photo();
    let mut jpeg = std::io::Cursor::new(Vec::new());
    image::load_from_memory(&png)
        .unwrap()
        .write_to(&mut jpeg, image::ImageFormat::Jpeg)
        .unwrap();
    for photo in [&png, jpeg.get_ref()] {
        let (status, body, _) = post_recognition(&app, &token, PROBES, Some(photo), &[]).await;
        assert_eq!(status, StatusCode::OK, "{body}");
        assert_eq!(body["detected"], true);
        assert_eq!(body["text_lines"], 6);
        assert_eq!(body["score"], 1.);
        let expected: Vec<_> = (0..6)
            .map(|i| json!([0., i as f32 * 20. / 128., 100. / 160., 10. / 128.]))
            .collect();
        assert_eq!(body["line_boxes"], json!(expected));
        Contract::load().assert_conforms(PROBES, "post", status, &body);
    }
    assert_eq!(
        counts().await,
        before,
        "probes must not persist scans or images"
    );
}

#[tokio::test]
#[ignore = "requires DATABASE_URL and REDIS_URL"]
async fn document_probe_without_detector_returns_ocr_unavailable() {
    let app = router(probe_state(false).await);
    let (_, _, token) = create_store(&app).await;
    let (status, body, _) = post_recognition(&app, &token, PROBES, Some(&draw_photo()), &[]).await;
    assert_eq!(status, StatusCode::SERVICE_UNAVAILABLE);
    assert_eq!(body["code"], "ocr_unavailable");
    Contract::load().assert_conforms(PROBES, "post", status, &body);
}

#[tokio::test]
#[ignore = "requires DATABASE_URL and REDIS_URL"]
async fn document_probe_enforces_image_limit_and_validates_input() {
    let app = router(probe_state(true).await);
    let (_, _, token) = create_store(&app).await;
    let mut photo = draw_photo();
    photo.resize(512 * 1024, 0);
    let (status, body, _) = post_recognition(&app, &token, PROBES, Some(&photo), &[]).await;
    assert_eq!(status, StatusCode::OK, "exactly 512 KB allowed: {body}");
    photo.push(0);
    let (status, body, _) = post_recognition(&app, &token, PROBES, Some(&photo), &[]).await;
    assert_eq!(status, StatusCode::PAYLOAD_TOO_LARGE, "{body}");
    assert_eq!(body["code"], "payload_too_large");
    Contract::load().assert_conforms(PROBES, "post", status, &body);
    for (image, expected) in [
        (None, StatusCode::BAD_REQUEST),
        (
            Some(b"not an image".as_slice()),
            StatusCode::UNSUPPORTED_MEDIA_TYPE,
        ),
        (
            Some(b"\x89PNG\r\n\x1a\ninvalid".as_slice()),
            StatusCode::UNPROCESSABLE_ENTITY,
        ),
    ] {
        let (status, body, _) = post_recognition(&app, &token, PROBES, image, &[]).await;
        assert_eq!(status, expected, "{body}");
        Contract::load().assert_conforms(PROBES, "post", status, &body);
    }
    let (status, _, _) = post_recognition(&app, "", PROBES, Some(&draw_photo()), &[]).await;
    assert_eq!(status, StatusCode::UNAUTHORIZED);
}

#[tokio::test]
#[ignore = "requires DATABASE_URL and REDIS_URL"]
async fn document_probe_rate_limits_per_member_with_standard_retry_shape() {
    let state = probe_state(true).await;
    let app = router(state.clone());
    let (store_id, _, token) = create_store(&app).await;
    let photo = draw_photo();
    for _ in 0..40 {
        let (status, body, _) = post_recognition(&app, &token, PROBES, Some(&photo), &[]).await;
        assert_eq!(status, StatusCode::OK, "{body}");
    }
    let (status, body, headers) = post_recognition(&app, &token, PROBES, Some(&photo), &[]).await;
    assert_eq!(status, StatusCode::TOO_MANY_REQUESTS, "{body}");
    assert_eq!(
        body,
        json!({"code":"too_many_requests", "error":"rate limit exceeded"})
    );
    let retry: u64 = headers["retry-after"].to_str().unwrap().parse().unwrap();
    assert!((1..=60).contains(&retry));
    Contract::load().assert_conforms(PROBES, "post", status, &body);
    let other_user = common::clerk::user();
    sqlx::query(
        "INSERT INTO members (store_id, display_name, role, clerk_user_id) VALUES ($1, 'Seller', 'seller', $2)",
    )
    .bind(store_id)
    .bind(&other_user)
    .execute(state.postgres.as_ref().unwrap())
    .await
    .unwrap();
    let other_token = common::clerk::clerk_token(&other_user, "sess_probe_seller");
    let (status, body, _) = post_recognition(&app, &other_token, PROBES, Some(&photo), &[]).await;
    assert_eq!(
        status,
        StatusCode::OK,
        "a seller in the same store has its own limit: {body}"
    );
}

#[tokio::test]
#[ignore = "requires DATABASE_URL and REDIS_URL"]
async fn document_probe_works_while_scan_slots_are_exhausted() {
    let state = probe_state(true).await;
    let app = router(state.clone());
    let (_, _, token) = create_store(&app).await;
    let _permit = state.inference_slots.clone().acquire_owned().await.unwrap();
    let (status, body, headers) =
        post_recognition(&app, &token, PROBES, Some(&draw_photo()), &[]).await;
    assert_eq!(status, StatusCode::OK, "{body}");
    assert_eq!(body["detected"], true);
    assert_eq!(body["text_lines"], 6);
    assert!(!headers.contains_key("retry-after"));
    Contract::load().assert_conforms(PROBES, "post", status, &body);
}

#[tokio::test]
#[ignore = "requires DATABASE_URL and REDIS_URL"]
async fn document_probe_pool_full_returns_empty_signal() {
    let state = probe_state(true).await;
    let app = router(state.clone());
    let (_, _, token) = create_store(&app).await;
    let permit = state.probe_slots.clone().acquire_owned().await.unwrap();
    let photo = draw_photo();
    let (status, body, headers) = post_recognition(&app, &token, PROBES, Some(&photo), &[]).await;
    assert_eq!(status, StatusCode::OK, "{body}");
    assert_eq!(
        body,
        json!({"detected":false,"score":0.,"text_lines":0,"line_boxes":[]})
    );
    assert!(!headers.contains_key("retry-after"));
    Contract::load().assert_conforms(PROBES, "post", status, &body);
    assert_eq!(state.inference_slots.available_permits(), 1);
    drop(permit);
    let (status, body, _) = post_recognition(&app, &token, PROBES, Some(&photo), &[]).await;
    assert_eq!(status, StatusCode::OK, "{body}");
    assert_eq!(
        body["detected"], true,
        "pool resumes detection after release"
    );
}

#[tokio::test]
#[ignore = "real services required; DATABASE_URL, REDIS_URL and all AWS_* storage variables"]
async fn scan_works_while_probe_holds_its_slot() {
    use std::sync::{
        Condvar, Mutex,
        atomic::{AtomicBool, Ordering},
    };
    use taphoa_recognition::ocr::{OcrError, TextBox, TextDetector};
    struct BlockingFirstDetection {
        first: AtomicBool,
        started: Arc<tokio::sync::Notify>,
        release: Arc<(Mutex<bool>, Condvar)>,
    }
    impl TextDetector for BlockingFirstDetection {
        fn detect(&self, _: &[u8]) -> Result<Vec<TextBox>, OcrError> {
            if self.first.swap(false, Ordering::SeqCst) {
                self.started.notify_one();
                let (lock, changed) = &*self.release;
                let _guard = changed
                    .wait_timeout_while(
                        lock.lock().unwrap(),
                        std::time::Duration::from_secs(5),
                        |released| !*released,
                    )
                    .unwrap();
            }
            Ok(vec![])
        }
    }
    let (_, mut state, _) = build_state(scan_segments())
        .await
        .expect("test services configured");
    let started = Arc::new(tokio::sync::Notify::new());
    let release = Arc::new((Mutex::new(false), Condvar::new()));
    state.text_detector = Some(Arc::new(BlockingFirstDetection {
        first: AtomicBool::new(true),
        started: started.clone(),
        release: release.clone(),
    }));
    let app = router(state.clone());
    let (_, _, token) = create_store(&app).await;
    let probe = tokio::spawn({
        let app = app.clone();
        let token = token.clone();
        async move { post_recognition(&app, &token, PROBES, Some(&draw_photo()), &[]).await }
    });
    tokio::time::timeout(std::time::Duration::from_secs(2), started.notified())
        .await
        .expect("probe entered its blocking detector");
    assert_eq!(state.probe_slots.available_permits(), 0);
    assert_eq!(state.inference_slots.available_permits(), 1);
    let scan = post_scan(&app, &token, Some(&draw_photo()), &[]).await;
    let probe_permits_during_scan = state.probe_slots.available_permits();
    *release.0.lock().unwrap() = true;
    release.1.notify_all();
    let (probe_status, probe_body, _) = probe.await.unwrap();
    assert_eq!(probe_status, StatusCode::OK, "{probe_body}");
    assert_eq!(probe_permits_during_scan, 0, "probe was still running");
    let (status, body, _) = scan;
    assert_eq!(status, StatusCode::CREATED, "{body}");
    Contract::load().assert_conforms("/v1/recognition/scans", "post", status, &body);
    assert_eq!(state.probe_slots.available_permits(), 1);
}

/// A detector that cannot finish until after the response proves checkout does not
/// await an arbitrarily slow detector. Its admission permit must remain held.
#[tokio::test]
#[ignore = "real services required; DATABASE_URL, REDIS_URL and all AWS_* storage variables"]
async fn slow_detector_times_out_without_releasing_inference_admission() {
    use std::sync::{Condvar, Mutex};
    use taphoa_recognition::ocr::{DocumentSignal, OcrError, TextBox, TextDetector};
    struct StalledDetector(Arc<(Mutex<bool>, Condvar)>);
    impl TextDetector for StalledDetector {
        fn detect(&self, _: &[u8]) -> Result<Vec<TextBox>, OcrError> {
            Ok(vec![])
        }
        fn document_signal(&self, _: &[u8]) -> Result<DocumentSignal, OcrError> {
            let (lock, changed) = &*self.0;
            let guard = lock.lock().unwrap();
            let _guard = changed
                .wait_timeout_while(guard, std::time::Duration::from_secs(3), |released| {
                    !*released
                })
                .unwrap();
            Ok(DocumentSignal {
                detected: true,
                score: 1.,
                text_lines: 8,
                line_boxes: vec![],
            })
        }
    }
    let (_, mut state, _) = build_state(scan_segments())
        .await
        .expect("test services configured");
    let release = Arc::new((Mutex::new(false), Condvar::new()));
    state.text_detector = Some(Arc::new(StalledDetector(release.clone())));
    let app = router(state.clone());
    let (_, _, token) = create_store(&app).await;
    let response = tokio::time::timeout(
        std::time::Duration::from_secs(1),
        post_scan(&app, &token, Some(&draw_photo()), &[]),
    )
    .await;
    let permits_before_release = state.inference_slots.available_permits();
    *release.0.lock().unwrap() = true;
    release.1.notify_all();
    let (status, body, _) = response.expect("scan should return while detector is stalled");
    assert_eq!(status, StatusCode::CREATED, "{body}");
    assert_eq!(
        body["document"],
        json!({"detected":false,"score":0.0,"text_lines":0,"line_boxes":[]})
    );
    assert_eq!(
        permits_before_release, 0,
        "blocking detector still owns admission"
    );
    tokio::time::timeout(std::time::Duration::from_secs(1), async {
        while state.inference_slots.available_permits() != 1 {
            tokio::task::yield_now().await;
        }
    })
    .await
    .unwrap();
}

#[tokio::test]
#[ignore = "real services required; DATABASE_URL, REDIS_URL and all AWS_* storage variables"]
async fn scan_is_rate_limited_per_member() {
    let limits = taphoa_api::ratelimit::RateLimits {
        scan_per_minute: 2,
        ..Default::default()
    };
    let Some((app, _, _)) = build_state_limited(scan_segments(), limits).await else {
        return;
    };
    let (_, _, token) = create_store(&app).await;
    for _ in 0..2 {
        let (status, body, _) = post_scan(&app, &token, Some(&draw_photo()), &[]).await;
        assert_eq!(status, StatusCode::CREATED, "{body}");
    }
    let (status, body, headers) = post_scan(&app, &token, Some(&draw_photo()), &[]).await;
    assert_eq!(status, StatusCode::TOO_MANY_REQUESTS, "{body}");
    assert_eq!(body["code"], "too_many_requests");
    assert!(body["error"].as_str().unwrap().contains("scans"));
    assert!(headers.get("retry-after").is_some());
    // A member of another store has a budget of their own.
    let (_, _, other) = create_store(&app).await;
    let (status, body, _) = post_scan(&app, &other, Some(&draw_photo()), &[]).await;
    assert_eq!(status, StatusCode::CREATED, "{body}");
}

#[tokio::test]
#[ignore = "real services required; DATABASE_URL, REDIS_URL and all AWS_* storage variables"]
async fn scan_succeeds_when_optional_ocr_family_fails_to_load() {
    let (_, mut state, _) = build_state(scan_segments())
        .await
        .expect("test services configured");
    state.models.ocr = Some(taphoa_api::model_holder::ModelHolder::new(
        "ocr",
        std::time::Duration::ZERO,
        || anyhow::bail!("fake OCR family load failure"),
    ));
    let app = router(state);
    let (_, _, token) = create_store(&app).await;
    let (status, body, _) = post_scan(&app, &token, Some(&draw_photo()), &[]).await;
    assert_eq!(status, StatusCode::CREATED, "{body}");
    assert!(!body["detections"].as_array().unwrap().is_empty());
    assert_eq!(
        body["document"],
        json!({"detected":false,"score":0.0,"text_lines":0,"line_boxes":[]})
    );
}

/// Scan on a proxied size-one pool, so every network exchange with Postgres is counted.
/// Returns the exchanges of the second (warm-statement) scan.
async fn counted_scan(detections: usize) -> Vec<String> {
    use sqlx::postgres::PgPoolOptions;
    use taphoa_api::{images::PgImageRepository, recognition::pgvector::PgVectorIndex};

    let segments = (0..detections)
        .map(|i| {
            segment(
                [
                    8. + (i % 6) as f32 * 64.,
                    8. + (i / 6) as f32 * 64.,
                    32.,
                    32.,
                ],
                0.9,
            )
        })
        .collect();
    let (app, mut state, index) = build_state(segments).await.expect("real services required");
    let (store_id, member_id, token) = create_store(&app).await;
    let setup = state.postgres.as_ref().unwrap();
    let (red, _) = seed_products(setup, store_id, member_id, &index).await;
    sqlx::query(
        "INSERT INTO product_prototypes (store_id, product_id, model, embedding, reference_count)
         VALUES ($1, $2, 'colour@1', $3, 1)",
    )
    .bind(store_id)
    .bind(red)
    .bind(pgvector::Vector::from(
        TestEmbedder.colour_vector(255., 0., 0.),
    ))
    .execute(setup)
    .await
    .unwrap();
    let policy_id: i64 = sqlx::query_scalar(
        "WITH revision AS (
             INSERT INTO recognition_policies (store_id, model_key) VALUES ($1, 'colour@1')
             RETURNING id
         )
         INSERT INTO recognition_store_state (store_id, model_key, policy_id)
         SELECT $1, 'colour@1', id FROM revision RETURNING policy_id",
    )
    .bind(store_id)
    .fetch_one(setup)
    .await
    .unwrap();
    let (counter, options) =
        common::pg_counter::PgCounter::start(&std::env::var("DATABASE_URL").unwrap()).await;
    let pool = PgPoolOptions::new()
        .max_connections(1)
        .min_connections(1)
        .connect_with(options)
        .await
        .unwrap();
    state.postgres = Some(pool.clone());
    state.vector_index = Some(Arc::new(PgVectorIndex::new(pool.clone())));
    state.image_repository = Some(Arc::new(PgImageRepository(pool.clone())));
    let app = router(state);
    let photo = encode_png(image::RgbImage::from_pixel(384, 256, image::Rgb(RED)));
    // The first scan fills the connection's prepared-statement cache; a cold statement
    // costs an extra describe exchange once per connection.
    let (status, body, _) = post_scan(&app, &token, Some(&photo), &[("mode", "multi")]).await;
    assert_eq!(status, StatusCode::CREATED, "{body}");
    counter.reset();
    let (status, body, _) = post_scan(&app, &token, Some(&photo), &[("mode", "multi")]).await;
    assert_eq!(status, StatusCode::CREATED, "{body}");
    assert_eq!(body["policy_id"], policy_id);
    let displayed = body["detections"].as_array().unwrap();
    assert_eq!(displayed.len(), detections);
    assert!(
        displayed
            .iter()
            .all(|detection| detection["candidates"][0]["name"] == "Nước mắm Phú Quốc")
    );
    let exchanges = counter.exchanges();
    eprintln!(
        "{detections} detections: {} exchanges\n{}",
        exchanges.len(),
        exchanges
            .iter()
            .enumerate()
            .map(|(i, sql)| format!(
                "  {i:>2}: {}",
                sql.split_whitespace()
                    .collect::<Vec<_>>()
                    .join(" ")
                    .chars()
                    .take(110)
                    .collect::<String>()
            ))
            .collect::<Vec<_>>()
            .join("\n")
    );
    sqlx::query("DELETE FROM stores WHERE id = $1")
        .bind(store_id)
        .execute(&pool)
        .await
        .unwrap();
    exchanges
}

/// Each exchange costs one network round trip (~170 ms to the production database), so the
/// scan path must use a small constant number of them whatever the detection count.
#[tokio::test]
#[ignore = "real services required; DATABASE_URL, REDIS_URL and all AWS_* storage variables"]
async fn scan_database_round_trips_are_constant_and_bounded() {
    let few = counted_scan(3).await;
    let many = counted_scan(24).await;
    let statements = |all: &[String]| all.iter().filter(|sql| *sql != "<ping>").count();
    assert_eq!(
        statements(&few),
        statements(&many),
        "exchange count must not depend on the detection count"
    );
    let searches = |sql: &&String| sql.contains("scan_search_products");
    // Search: one statement, with no BEGIN, SET or COMMIT around it.
    assert_eq!(many.iter().filter(searches).count(), 1);
    assert!(!many.iter().any(|sql| sql.contains("hnsw.")), "{many:#?}");
    assert!(
        !many.iter().any(|sql| sql == "BEGIN" || sql == "COMMIT"),
        "{many:#?}"
    );
    // Persist: images, scan, detections and the outbox event are one atomic statement.
    let persist = |sql: &&String| sql.contains("INTO scans");
    assert_eq!(many.iter().filter(persist).count(), 1);
    // Session lookup, original image row, search, persist.
    assert!(statements(&many) <= 4, "{many:#?}");
}

#[tokio::test]
#[ignore = "real services required; DATABASE_URL, REDIS_URL and all AWS_* storage variables"]
async fn scan_completed_event_has_the_standard_envelope() {
    let Some((app, state, _)) = build_state(scan_segments()).await else {
        return;
    };
    let pool = state.postgres.clone().unwrap();
    let (store_id, member_id, token) = create_store(&app).await;
    let (status, body, _) = post_scan(&app, &token, Some(&draw_photo()), &[]).await;
    assert_eq!(status, StatusCode::CREATED, "{body}");
    let (id, payload, created_at): (i64, Value, chrono::DateTime<chrono::Utc>) = sqlx::query_as(
        "SELECT id, payload, created_at FROM outbox_events \
         WHERE store_id = $1 AND type = 'scan.completed'",
    )
    .bind(store_id)
    .fetch_one(&pool)
    .await
    .unwrap();
    assert_eq!(payload["id"], format!("evt_{id:015}"));
    assert_eq!(payload["type"], "scan.completed");
    assert_eq!(payload["version"], 1);
    assert_eq!(payload["store_id"], store_id.to_string());
    assert_eq!(payload["actor"]["member_id"], member_id.to_string());
    assert!(payload["actor"]["session_id"].is_string());
    let occurred_at = payload["occurred_at"].as_str().unwrap();
    assert!(
        occurred_at.ends_with("+07:00") && occurred_at.len() == 29,
        "{occurred_at}"
    );
    // `occurred_at` is the database clock, formatted exactly as `events::emit` formats it.
    assert_eq!(
        occurred_at,
        created_at
            .with_timezone(&taphoa_api::time::STORE_TZ)
            .to_rfc3339_opts(chrono::SecondsFormat::Millis, false)
    );
    assert!(payload.get("cursor").is_none());
    // Same envelope shape as a row written by `emit`.
    let mut tx = pool.begin().await.unwrap();
    let emitted = taphoa_api::events::emit(
        &mut tx,
        taphoa_api::events::Event {
            store_id,
            actor: Some((member_id, "sess".into())),
            typ: "scan.completed",
            version: 1,
            data: json!({}),
            change: None,
        },
    )
    .await
    .unwrap();
    tx.commit().await.unwrap();
    let keys = |value: &Value| {
        value
            .as_object()
            .unwrap()
            .keys()
            .cloned()
            .collect::<Vec<_>>()
    };
    assert_eq!(keys(&payload), keys(&emitted.payload));
    assert_eq!(keys(&payload["actor"]), keys(&emitted.payload["actor"]));
    assert!(emitted.id > id);
    assert_eq!(payload["data"]["scan_id"], body["id"]);
    assert_eq!(
        payload["data"]["detections"],
        body["detections"].as_array().unwrap().len()
    );
    assert_eq!(payload["data"]["mode"], "multi");
    assert_eq!(payload["data"]["purpose"], "checkout");
    assert_eq!(payload["data"]["model"], "colour@1");
    assert_eq!(payload["data"]["escalated"], false);
    assert_eq!(payload["data"]["api_provider"], "off");
    assert_eq!(payload["data"]["estimated_cost_usd"], 0.0);
    sqlx::query("DELETE FROM stores WHERE id = $1")
        .bind(store_id)
        .execute(&pool)
        .await
        .unwrap();
}

#[tokio::test]
#[ignore = "real services required; DATABASE_URL, REDIS_URL and all AWS_* storage variables"]
async fn scan_system1_applies_choice_and_falls_back_on_timeout_or_http_500() {
    use std::{
        sync::atomic::{AtomicUsize, Ordering},
        time::Duration,
    };
    use taphoa_api::recognition::system1::{System1, TypesafeJev};

    let (app, mut state, index) = build_state(scan_segments())
        .await
        .expect("local scan services");
    let pool = state.postgres.clone().unwrap();
    let (store_id, member_id, token) = create_store(&app).await;
    let (red, blue) = seed_products(&pool, store_id, member_id, &index).await;
    let mut scene = image::load_from_memory(&draw_photo()).unwrap().into_rgb8();
    for y in 0..40 {
        for x in 115..147 {
            scene.put_pixel(x, y, image::Rgb([0, 255, 0]));
        }
    }
    let photo = encode_png(scene);
    let (status, baseline, _) = post_scan(&app, &token, Some(&photo), &[]).await;
    assert_eq!(status, StatusCode::CREATED);

    let calls = Arc::new(AtomicUsize::new(0));
    let counter = calls.clone();
    let mock = Router::new().route(
        "/{mode}",
        axum::routing::post(
            move |axum::extract::Path(mode): axum::extract::Path<String>,
                  axum::Json(body): axum::Json<Value>| {
                let counter = counter.clone();
                async move {
                    use axum::response::IntoResponse;
                    counter.fetch_add(1, Ordering::SeqCst);
                    if mode == "timeout" {
                        std::future::pending::<()>().await;
                    }
                    if mode == "error" {
                        return StatusCode::INTERNAL_SERVER_ERROR.into_response();
                    }
                    let items = body["state"]["items"].as_object().unwrap();
                    assert!(items.len() > 1, "one call includes the basket");
                    let mut answers = serde_json::Map::new();
                    for (item, proposal) in items {
                        let veto = proposal["norm_bbox"][0].as_f64().unwrap() >= 0.4;
                        let index = item.strip_prefix("item_").unwrap();
                        answers.insert(
                            format!("fg_{index}"),
                            json!({"noul": if veto { 0.0 } else { 1.0 }}),
                        );
                        let question = format!("sku_{index}");
                        if let Some(criteria) = body["questions"][&question]["criteria"].as_object()
                        {
                            let choice = if index == "0" && criteria.contains_key("p1") {
                                "p1"
                            } else {
                                "p0"
                            };
                            answers.insert(question, json!({"choice":choice}));
                        }
                    }
                    axum::Json(json!({"model":"jev-1.14.0","answers":answers})).into_response()
                }
            },
        ),
    );
    let listener = tokio::net::TcpListener::bind("127.0.0.1:0").await.unwrap();
    let address = listener.local_addr().unwrap();
    tokio::spawn(async move { axum::serve(listener, mock).await.unwrap() });

    let fingerprint = |scan: &Value| {
        scan["detections"]
            .as_array()
            .unwrap()
            .iter()
            .map(|d| json!([d["bbox"], d["match"], d["candidates"]]))
            .collect::<Vec<_>>()
    };
    for (route, reason) in [
        ("ok", Value::Null),
        ("timeout", json!("timeout")),
        ("error", json!("provider_error")),
    ] {
        state.system1 = System1::new(
            Arc::new(
                TypesafeJev::new(
                    &format!("http://{address}/{route}"),
                    "mock-key",
                    "jev-1.14.0",
                )
                .unwrap(),
            ),
            0.72,
            Duration::from_secs(3),
            100_000,
            0.001,
        );
        let app = router(state.clone());
        let (status, body, _) = post_scan(&app, &token, Some(&photo), &[]).await;
        assert_eq!(status, StatusCode::CREATED, "{route}: {body}");
        let scan_id = body["id"].as_str().unwrap();
        let (status, loaded) = get_scan(&app, &token, scan_id).await;
        assert_eq!(status, StatusCode::OK);
        assert_eq!(fingerprint(&body), fingerprint(&loaded));
        if reason.is_null() {
            let detection = &body["detections"][0];
            assert_eq!(detection["match"], "matched");
            assert_eq!(detection["candidates"][0]["product_id"], blue.to_string());
            assert_eq!(detection["candidates"][1]["product_id"], red.to_string());
            let detections = body["detections"].as_array().unwrap();
            assert!(
                detections.iter().any(|detection| {
                    detection["bbox"][0].as_f64() == Some(75.0) && detection["match"] == "ambiguous"
                }),
                "{body}"
            );
            assert!(
                !detections
                    .iter()
                    .any(|detection| detection["bbox"][0].as_f64() == Some(120.0)),
                "{body}"
            );
        } else {
            assert_eq!(fingerprint(&body), fingerprint(&baseline), "{route}");
        }
        let event: Value = sqlx::query_scalar(
            "SELECT payload->'data' FROM outbox_events WHERE store_id=$1
             AND type='scan.completed' AND payload->'data'->>'scan_id'=$2",
        )
        .bind(store_id)
        .bind(scan_id)
        .fetch_one(&pool)
        .await
        .unwrap();
        assert_eq!(event["escalated"], true, "{route}: {event}");
        assert_eq!(event["api_provider"], "typesafe");
        assert_eq!(event["estimated_cost_usd"], 0.001);
        assert!(event["api_latency_ms"].is_u64());
        assert_eq!(event["fallback_reason"], reason);
    }
    assert_eq!(calls.load(Ordering::SeqCst), 3);
    sqlx::query("DELETE FROM stores WHERE id=$1")
        .bind(store_id)
        .execute(&pool)
        .await
        .unwrap();
}

/// Outbox ids are allocated after the store lock (tests/emit_order.rs): a scan persisted
/// while another transaction holds the store lock must wait for it and get a larger id.
#[tokio::test]
#[ignore = "real services required; DATABASE_URL, REDIS_URL and all AWS_* storage variables"]
async fn scan_persist_waits_for_the_store_lock_and_allocates_its_outbox_id_after_it() {
    let Some((app, state, _)) = build_state(scan_segments()).await else {
        return;
    };
    let pool = state.postgres.clone().unwrap();
    let (store_id, member_id, token) = create_store(&app).await;
    let mut holder = pool.begin().await.unwrap();
    let held = taphoa_api::events::emit(
        &mut holder,
        taphoa_api::events::Event {
            store_id,
            actor: Some((member_id, "sess".into())),
            typ: "store.changed",
            version: 1,
            data: json!({"fields":["held"]}),
            change: Some(("store", store_id, "upsert")),
        },
    )
    .await
    .unwrap();
    let scan_app = app.clone();
    let scan_token = token.clone();
    let scan =
        tokio::spawn(
            async move { post_scan(&scan_app, &scan_token, Some(&draw_photo()), &[]).await },
        );
    tokio::time::sleep(std::time::Duration::from_millis(1500)).await;
    assert!(!scan.is_finished(), "persist must block on the store lock");
    holder.commit().await.unwrap();
    let (status, body, _) = tokio::time::timeout(std::time::Duration::from_secs(10), scan)
        .await
        .expect("scan proceeds after the lock holder commits")
        .unwrap();
    assert_eq!(status, StatusCode::CREATED, "{body}");
    let scan_event: i64 = sqlx::query_scalar(
        "SELECT id FROM outbox_events WHERE store_id = $1 AND type = 'scan.completed'",
    )
    .bind(store_id)
    .fetch_one(&pool)
    .await
    .unwrap();
    assert!(scan_event > held.id, "{scan_event} must follow {}", held.id);
    sqlx::query("DELETE FROM stores WHERE id = $1")
        .bind(store_id)
        .execute(&pool)
        .await
        .unwrap();
}

#[tokio::test]
#[ignore = "real services required; DATABASE_URL, REDIS_URL and all AWS_* storage variables"]
async fn model_backfill_preserves_current_curated_prototype() {
    use taphoa_api::catalog::index_jobs::enqueue_model_backfill;

    let (app, state, index) = build_state(vec![]).await.expect("local scan services");
    let pool = state.postgres.as_ref().unwrap();
    let (store, member, _) = create_store(&app).await;
    let (product, _) = seed_products(pool, store, member, &index).await;
    let model = "curated-backfill-regression";
    let mut images = Vec::new();
    for position in 0_i16..3 {
        let image = Uuid::new_v4();
        images.push(image);
        sqlx::query("INSERT INTO images (id,store_id,object_key,content_type,byte_size,purpose) VALUES ($1,$2,$3,'image/png',1,'enrollment')")
            .bind(image).bind(store).bind(format!("tests/{image}.png")).execute(pool).await.unwrap();
        if position < 2 {
            sqlx::query(
                "INSERT INTO product_images (product_id,image_id,position) VALUES ($1,$2,$3)",
            )
            .bind(product)
            .bind(image)
            .bind(position)
            .execute(pool)
            .await
            .unwrap();
        }
    }
    sqlx::query("INSERT INTO product_prototypes (store_id,product_id,model,reference_count) VALUES ($1,$2,$3,1)")
        .bind(store).bind(product).bind(model).execute(pool).await.unwrap();
    assert_eq!(
        enqueue_model_backfill(pool, model, Some(store))
            .await
            .unwrap(),
        0,
        "a curated profile can use a subset of the gallery"
    );
    sqlx::query(
        "UPDATE product_prototypes pp SET reference_image_ids=ARRAY(
             SELECT image_id FROM product_images WHERE product_id=$1 ORDER BY image_id
         ) WHERE pp.product_id=$1 AND pp.model=$2",
    )
    .bind(product)
    .bind(model)
    .execute(pool)
    .await
    .unwrap();
    sqlx::query("UPDATE product_images SET image_id=$3 WHERE product_id=$1 AND image_id=$2")
        .bind(product)
        .bind(images[1])
        .bind(images[2])
        .execute(pool)
        .await
        .unwrap();
    assert_eq!(
        enqueue_model_backfill(pool, model, Some(store))
            .await
            .unwrap(),
        1,
        "a same-size replacement invalidates the image set"
    );
    sqlx::query("DELETE FROM products WHERE store_id=$1")
        .bind(store)
        .execute(pool)
        .await
        .unwrap();
    sqlx::query("DELETE FROM stores WHERE id=$1")
        .bind(store)
        .execute(pool)
        .await
        .unwrap();
}

#[tokio::test]
#[ignore = "requires CI Postgres, Redis, S3 and ONNX Runtime"]
async fn edge_scan_reindexes_references_and_excludes_same_dim_legacy_vectors() {
    use taphoa_api::{
        catalog::index_jobs::{self, WorkerConfig},
        config::Config,
        models::LazyModels,
        recognition::pgvector::PgVectorIndex,
    };
    if std::env::var_os("ORT_DYLIB_PATH").is_none() {
        eprintln!("SKIP edge scan fixture: set ORT_DYLIB_PATH");
        return;
    }
    let (_, mut state, in_memory) = build_state(vec![]).await.expect("CI services");
    let fixtures =
        std::path::Path::new(env!("CARGO_MANIFEST_DIR")).join("../recognition/tests/fixtures");
    let config = Config::from_lookup(|key| match key {
        "CLERK_ISSUER" => Some("https://test.clerk.accounts.dev".into()),
        "EDGE_MODELS_CARD" => Some(fixtures.join("edge-models.json").display().to_string()),
        "MODEL_DIR" => Some(fixtures.display().to_string()),
        "EMBEDDER" | "SEGMENTER" => Some("edge".into()),
        _ => None,
    })
    .unwrap();
    state.embedder = None;
    state.segmenter = None;
    state.models = LazyModels::from_config(&config).unwrap();
    let pool = state.postgres.as_ref().unwrap();
    let index = Arc::new(PgVectorIndex::new(pool.clone()));
    state.vector_index = Some(index.clone());
    let app = router(state.clone());
    let (store, member, token) = create_store(&app).await;
    let (product, legacy_product) = seed_products(pool, store, member, &in_memory).await;
    let photo = encode_png(image::RgbImage::from_pixel(80, 40, image::Rgb(RED)));
    let storage = state.storage.as_ref().unwrap();
    let image = Uuid::new_v4();
    let key = format!("tests/{image}.png");
    storage.put(&key, "image/png", photo.clone()).await.unwrap();
    sqlx::query(
        "INSERT INTO images (id, store_id, object_key, content_type, byte_size)
                 VALUES ($1, $2, $3, 'image/png', $4)",
    )
    .bind(image)
    .bind(store)
    .bind(&key)
    .bind(photo.len() as i64)
    .execute(pool)
    .await
    .unwrap();
    sqlx::query("INSERT INTO product_images (product_id, image_id, position) VALUES ($1, $2, 0)")
        .bind(product)
        .bind(image)
        .execute(pool)
        .await
        .unwrap();
    sqlx::query(
        "INSERT INTO recognition_imports (store_id,id,actor_id,product_id,request_hash,capture_ms,frame_count,state,published_model_key,expires_at)
         VALUES ($1,$2,$3,$4,'\\x00'::bytea,1000,3,'published','same-dimension-legacy',now()+interval '1 hour')",
    )
    .bind(store).bind(Uuid::new_v4()).bind(member).bind(product).execute(pool).await.unwrap();
    let embedder = state.model_embedder().await.unwrap().unwrap();
    let vector = embedder.embed(&photo).unwrap();
    index
        .upsert(
            store,
            legacy_product,
            image,
            "same-dimension-legacy",
            vector.clone(),
        )
        .await
        .unwrap();
    assert!(
        index
            .search(store, embedder.model(), &vector, 5)
            .await
            .unwrap()
            .is_empty()
    );

    assert_eq!(
        index_jobs::enqueue_model_backfill(pool, embedder.model(), Some(store))
            .await
            .unwrap(),
        1
    );
    assert_eq!(
        index_jobs::enqueue_model_backfill(pool, embedder.model(), Some(store))
            .await
            .unwrap(),
        0
    );
    assert!(
        index_jobs::process_next_for_store(
            pool,
            state.embedding_holder().unwrap(),
            storage.clone(),
            state.inference_slots.clone(),
            &WorkerConfig::default(),
            &state,
            store
        )
        .await
        .unwrap()
    );
    assert_eq!(
        index_jobs::enqueue_model_backfill(pool, embedder.model(), Some(store))
            .await
            .unwrap(),
        0
    );
    let hits = index
        .search(store, embedder.model(), &vector, 5)
        .await
        .unwrap();
    assert_eq!(
        hits.iter().map(|hit| hit.product_id).collect::<Vec<_>>(),
        [product]
    );

    let (status, body, _) = post_scan(&app, &token, Some(&photo), &[]).await;
    assert_eq!(status, StatusCode::CREATED, "{body}");
    let detections = body["detections"].as_array().unwrap();
    assert_eq!(detections.len(), 2, "{body}");
    assert!(detections.iter().all(|d| d["mask"].is_null()));
    assert!(body.to_string().contains(&product.to_string()), "{body}");
    assert!(
        !body.to_string().contains(&legacy_product.to_string()),
        "{body}"
    );
    sqlx::query("DELETE FROM products WHERE store_id=$1")
        .bind(store)
        .execute(pool)
        .await
        .unwrap();
    sqlx::query("DELETE FROM stores WHERE id=$1")
        .bind(store)
        .execute(pool)
        .await
        .unwrap();
}

#[tokio::test]
#[ignore = "requires a real edge worker, the Gallery v2 parity basket and CI services"]
async fn edge_scan_uses_real_worker_for_five_item_basket() {
    let Some(basket) = std::env::var_os("EDGE_SCAN_BASKET") else {
        eprintln!("SKIP real edge scan: set EDGE_SCAN_BASKET to vn_test_0015.png");
        return;
    };
    let (_, mut state, _) = build_state(vec![]).await.expect("CI services");
    let config = taphoa_api::config::Config::from_lookup(|key| match key {
        "CLERK_ISSUER" => Some("https://test.clerk.accounts.dev".into()),
        "EMBEDDER" | "SEGMENTER" => Some("edge".into()),
        "EDGE_MODELS_CARD" | "MODEL_DIR" | "INFERENCE_URL" | "INFERENCE_TOKEN" => {
            std::env::var(key).ok()
        }
        _ => None,
    })
    .unwrap();
    let card = config.edge_card.as_ref().unwrap();
    state.embedder = None;
    state.segmenter = None;
    let remote = taphoa_api::remote_models::RemoteModels::from_config(&config, state.clone())
        .unwrap()
        .expect("configure INFERENCE_URL and INFERENCE_TOKEN");
    let (_stop, shutdown) = tokio::sync::watch::channel(false);
    let monitor = remote.spawn_monitor(shutdown);
    tokio::time::timeout(std::time::Duration::from_secs(5), async {
        while !remote.healthy() {
            tokio::time::sleep(std::time::Duration::from_millis(25)).await;
        }
    })
    .await
    .expect("edge worker became healthy");
    state.remote_models = Some(remote);
    let app = router(state);
    let (_, _, token) = create_store(&app).await;
    let photo = std::fs::read(basket).unwrap();
    let (status, body, _) = post_scan(&app, &token, Some(&photo), &[("mode", "multi")]).await;
    assert_eq!(status, StatusCode::CREATED, "{body}");
    assert_eq!(body["pipeline"]["segmenter"], card.detector.model.id);
    assert_eq!(body["pipeline"]["embedder"], card.embedder.model.id);
    let detections = body["detections"].as_array().unwrap();
    assert_eq!(detections.len(), 5, "{body}");
    assert!(detections.iter().all(|d| d["mask"].is_null()));
    monitor.abort();
}

#[test]
fn startup_rejects_invalid_system1_configuration() {
    let cases: &[(&[(&str, &str)], &str)] = &[
        (
            &[
                ("SYSTEM1_PROVIDER", "typesafe"),
                ("TYPESAFE_API_KEY", "fixture-key"),
                ("JEV_URL", "not-a-url"),
            ],
            "invalid System-1 provider URL",
        ),
        (
            &[
                ("SYSTEM1_PROVIDER", "typesafe"),
                ("TYPESAFE_API_KEY", "fixture-key"),
                ("SYSTEM1_HIGH_THRESHOLD", "invalid"),
            ],
            "SYSTEM1_HIGH_THRESHOLD",
        ),
        (
            &[
                ("SYSTEM1_PROVIDER", "off"),
                (
                    "EDGE_MODELS_CARD",
                    "/nonexistent/taphoa-test-edge-card.json",
                ),
            ],
            "EDGE_MODELS_CARD",
        ),
    ];
    for (config, expected) in cases {
        let output = std::process::Command::new(
            std::env::var("CARGO_BIN_EXE_taphoa-api")
                .unwrap_or_else(|_| env!("CARGO_BIN_EXE_taphoa-api").to_string()),
        )
        .env_clear()
        .env("CLERK_ISSUER", "https://test.clerk.accounts.dev")
        .env("DATABASE_URL", "invalid-url")
        .envs(config.iter().copied())
        .output()
        .unwrap();
        let stderr = String::from_utf8_lossy(&output.stderr);
        assert!(!output.status.success());
        assert!(stderr.contains(expected), "{stderr}");
    }
}
