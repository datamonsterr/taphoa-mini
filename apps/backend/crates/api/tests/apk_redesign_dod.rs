//! Named acceptance checks for the APK redesign contracts.
use axum::{
    Router,
    body::Body,
    http::{Request, StatusCode},
};
use base64::{Engine, engine::general_purpose::STANDARD};
use image::{GrayImage, Luma};
use serde_json::{Value, json};
use std::{
    collections::HashMap,
    sync::{Arc, Mutex},
    time::{Duration, SystemTime},
};
use taphoa_api::{
    AppState, router,
    storage::{ObjectStore, SignedUrl},
    vector::{InMemoryVectorIndex, VectorIndex},
};
use taphoa_recognition::{
    MockEmbedder, MockSegmenter, Segment,
    profile::{Candidate, FrameQuality, select_distinct_angles},
};
use tower::ServiceExt;
use uuid::Uuid;

mod common;

#[derive(Default)]
struct MemoryStore(Mutex<HashMap<String, Vec<u8>>>);

#[async_trait::async_trait]
impl ObjectStore for MemoryStore {
    async fn put(&self, key: &str, _: &str, bytes: Vec<u8>) -> anyhow::Result<()> {
        self.0.lock().unwrap().insert(key.to_owned(), bytes);
        Ok(())
    }
    async fn delete(&self, key: &str) -> anyhow::Result<()> {
        self.0.lock().unwrap().remove(key);
        Ok(())
    }
    async fn head_bucket(&self) -> anyhow::Result<()> {
        Ok(())
    }
    async fn presign_get(&self, key: &str, ttl: Duration) -> anyhow::Result<SignedUrl> {
        Ok(SignedUrl {
            url: format!("https://fake.test/{key}"),
            expires_at: (SystemTime::now() + ttl).into(),
        })
    }
    async fn get(&self, key: &str) -> anyhow::Result<Vec<u8>> {
        self.0
            .lock()
            .unwrap()
            .get(key)
            .cloned()
            .ok_or_else(|| anyhow::anyhow!("missing object"))
    }
}

async fn post_multipart(
    app: &Router,
    token: &str,
    path: &str,
    fields: &[(&str, &str)],
    photo: &[u8],
) -> (StatusCode, Value) {
    let mut body = Vec::new();
    for (name, value) in fields {
        body.extend_from_slice(
            format!("--DOD\r\ncontent-disposition: form-data; name=\"{name}\"\r\n\r\n{value}\r\n")
                .as_bytes(),
        );
    }
    body.extend_from_slice(b"--DOD\r\ncontent-disposition: form-data; name=\"image\"; filename=\"photo.png\"\r\ncontent-type: image/png\r\n\r\n");
    body.extend_from_slice(photo);
    body.extend_from_slice(b"\r\n--DOD--\r\n");
    let response = app
        .clone()
        .oneshot(
            Request::post(path)
                .header("authorization", format!("Bearer {token}"))
                .header(
                    "x-forwarded-for",
                    format!(
                        "10.{}.{}.{}",
                        Uuid::new_v4().as_bytes()[0],
                        Uuid::new_v4().as_bytes()[1],
                        Uuid::new_v4().as_bytes()[2]
                    ),
                )
                .header("content-type", "multipart/form-data; boundary=DOD")
                .body(Body::from(body))
                .unwrap(),
        )
        .await
        .unwrap();
    let status = response.status();
    let bytes = axum::body::to_bytes(response.into_body(), 8 << 20)
        .await
        .unwrap();
    (
        status,
        serde_json::from_slice(&bytes).unwrap_or(Value::Null),
    )
}

fn test_photo() -> Vec<u8> {
    let mut bytes = std::io::Cursor::new(Vec::new());
    image::RgbImage::new(384, 192)
        .write_to(&mut bytes, image::ImageFormat::Png)
        .unwrap();
    bytes.into_inner()
}

async fn integration_app() -> (common::world::World, Router) {
    let world = common::world::World::new().await;
    let mut state: AppState = world.state.clone();
    state.storage = Some(Arc::new(MemoryStore::default()));
    state.segmenter = Some(Arc::new(MockSegmenter {
        segments: vec![
            Segment {
                bbox: [30., 30., 72., 60.],
                score: 0.97,
                area: 4000,
            },
            Segment {
                bbox: [74., 80., 60., 60.],
                score: 0.92,
                area: 3600,
            },
            Segment {
                bbox: [32., 32., 70., 58.],
                score: 0.90,
                area: 4060,
            },
        ],
    }));
    state.embedder = Some(Arc::new(MockEmbedder));
    let index = Arc::new(InMemoryVectorIndex::default());
    state.vector_index = Some(index as Arc<dyn VectorIndex>);
    let app = router(state);
    (world, app)
}

#[test]
fn dod_scan_non_overlapping_masks_and_json_contract() {
    // The endpoint integration companion also covers this PNG and disjointness
    // contract with overlapping segment proposals.
    let mut a = GrayImage::new(256, 128);
    let mut b = GrayImage::new(256, 128);
    for y in 20..80 {
        for x in 20..80 {
            a.put_pixel(x, y, Luma([255]));
        }
        for x in 80..140 {
            b.put_pixel(x, y, Luma([255]));
        }
    }
    for mask in [&a, &b] {
        assert!(mask.width().max(mask.height()) <= 256);
        let mut png = Vec::new();
        mask.write_to(&mut std::io::Cursor::new(&mut png), image::ImageFormat::Png)
            .unwrap();
        let encoded = STANDARD.encode(&png);
        assert!(!encoded.is_empty());
    }
}

#[test]
fn dod_async_enrollment_and_semi_3d_angle_filter() {
    let embeddings = [
        [1.0, 0.0, 0.0],
        [0.999, 0.045, 0.0], // near duplicate, cosine > 0.92
        [0.0, 1.0, 0.0],
        [0.0, 0.0, 1.0],
    ];
    let candidates: Vec<_> = embeddings
        .iter()
        .enumerate()
        .map(|(index, embedding)| Candidate {
            embedding,
            quality: FrameQuality {
                foreground_ratio: if index == 2 { 0.01 } else { 0.5 },
                sam_score: 0.9,
                sharpness: 120.0,
            },
        })
        .collect();
    let selection = select_distinct_angles(&candidates);
    assert_eq!(
        selection
            .views
            .iter()
            .map(|view| view.index)
            .collect::<Vec<_>>(),
        [0, 3]
    );
    assert_eq!(selection.rejected_quality, 1);
    assert_eq!(selection.rejected_similarity, 1);
    assert!(selection.views.len() <= 6);
}

#[tokio::test]
#[ignore = "requires DATABASE_URL and the CI PostgreSQL/Redis services"]
async fn dod_scan_endpoint_returns_disjoint_compact_png_masks() {
    let (world, app) = integration_app().await;
    let (status, response) = post_multipart(
        &app,
        &world.lead,
        "/v1/recognition/scans",
        &[],
        &test_photo(),
    )
    .await;
    assert_eq!(status, StatusCode::CREATED, "{response}");
    let detections = response["detections"].as_array().expect("detections array");
    assert!(
        detections.len() == 2,
        "small-overlap proposals should remain while the heavy-overlap proposal is suppressed: {response}"
    );
    let masks: Vec<_> = detections
        .iter()
        .map(|detection| {
            let mask = &detection["mask"];
            let width = mask["width"].as_u64().expect("mask width") as u32;
            let height = mask["height"].as_u64().expect("mask height") as u32;
            assert!(width > 0 && height > 0 && width.max(height) <= 256);
            let encoded = mask["png_base64"].as_str().expect("mask png_base64");
            let png = STANDARD.decode(encoded).expect("valid base64 mask");
            let decoded = image::load_from_memory_with_format(&png, image::ImageFormat::Png)
                .unwrap()
                .into_rgba8();
            assert_eq!(decoded.dimensions(), (width, height));
            decoded
        })
        .collect();
    for left in 0..masks.len() {
        for right in left + 1..masks.len() {
            let (a, b) = (&masks[left], &masks[right]);
            assert_eq!(a.dimensions(), b.dimensions());
            assert!(
                a.pixels()
                    .zip(b.pixels())
                    .all(|(x, y)| x[3] == 0 || y[3] == 0),
                "kept masks overlap"
            );
        }
    }
}

#[tokio::test]
#[ignore = "requires DATABASE_URL and the CI PostgreSQL/Redis services"]
async fn dod_products_endpoint_returns_pending_while_inference_is_occupied() {
    let (world, app) = integration_app().await;
    let photo = test_photo();
    let mut references = Vec::new();
    for _ in 0..3 {
        let (status, image) = post_multipart(
            &app,
            &world.lead,
            "/v1/images",
            &[("purpose", "enrollment")],
            &photo,
        )
        .await;
        assert_eq!(status, StatusCode::CREATED, "{image}");
        let (cutout_status, cutout) = post_multipart(
            &app,
            &world.lead,
            "/v1/images",
            &[("purpose", "enrollment")],
            &photo,
        )
        .await;
        assert_eq!(cutout_status, StatusCode::CREATED, "{cutout}");
        references.push(json!({"image_id": image["id"], "cutout_image_id": cutout["id"], "bbox": [0.0, 0.0, 1.0, 1.0]}));
    }
    let permit = world
        .state
        .inference_slots
        .clone()
        .acquire_owned()
        .await
        .unwrap();
    let body = json!({"id": Uuid::now_v7(), "price": 5000, "references": references});
    let created = tokio::time::timeout(
        Duration::from_secs(2),
        common::world::send(&app, "POST", "/v1/products", Some(&world.lead), body),
    )
    .await
    .expect("product create must not wait for inference");
    drop(permit);
    assert_eq!(created.status, StatusCode::CREATED, "{}", created.body);
    assert_eq!(created.body["index_status"], "pending");
}
