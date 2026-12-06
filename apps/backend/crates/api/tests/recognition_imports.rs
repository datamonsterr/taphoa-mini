//! Staged enrollment through the API against Postgres and temporary object storage.
mod common;

use axum::{
    Router,
    body::{Body, to_bytes},
    http::{Request, StatusCode},
};
use common::world::{Reply, World, send};
use serde_json::{Value, json};
use sha2::{Digest, Sha256};
use std::{io::Cursor, sync::Arc};
use taphoa_api::{
    InMemoryVectorIndex, VectorIndex, router,
    storage::{MemoryObjectStore, ObjectStore},
};
use taphoa_recognition::{Embedder, MockEmbedder, crop::crop_with_padding};
use tower::ServiceExt;
use uuid::Uuid;

const IMPORTS: &str = "/v1/recognition/imports";
const BBOX: [f32; 4] = [0.1, 0.2, 0.5, 0.5];
const MAX_BYTES: usize = 1 << 20;

fn manifest(id: Uuid, bytes: &[u8]) -> Value {
    let sha256 = hex::encode_upper(Sha256::digest(bytes));
    let frames: Vec<_> = (0..3)
        .map(|ordinal| {
            json!({
                "ordinal": ordinal, "timestamp_ms": ordinal * 500,
                "bbox": BBOX, "bytes": bytes.len(), "sha256": sha256,
            })
        })
        .collect();
    json!({"id": id, "capture_ms": 1000, "frames": frames})
}

async fn put(app: &Router, token: &str, path: &str, bytes: Vec<u8>) -> (StatusCode, Value) {
    let response = app
        .clone()
        .oneshot(
            Request::put(path)
                .header("authorization", format!("Bearer {token}"))
                .header("content-type", "image/png")
                .body(Body::from(bytes))
                .unwrap(),
        )
        .await
        .unwrap();
    let status = response.status();
    let bytes = to_bytes(response.into_body(), 4096).await.unwrap();
    (
        status,
        serde_json::from_slice(&bytes).unwrap_or(Value::Null),
    )
}

fn assert_status(reply: &Reply, expected: StatusCode) {
    assert_eq!(reply.status, expected, "{}", reply.body);
}

#[tokio::test]
#[ignore = "requires DATABASE_URL"]
async fn staged_manifest_upload_and_purge_status() {
    let mut world = World::new().await;
    let storage = Arc::new(MemoryObjectStore::default());
    world.state.temp_storage = Some(storage.clone());
    let app = router(world.state.clone());
    let id = Uuid::new_v4();
    let bytes = vec![7, 8, 9];
    let body = manifest(id, &bytes);
    let post = |body| send(&app, "POST", IMPORTS, Some(&world.lead), body);
    assert_status(
        &send(&app, "POST", IMPORTS, Some(&world.seller), body.clone()).await,
        StatusCode::FORBIDDEN,
    );
    for (field, value) in [
        ("/capture_ms", json!(0)),
        ("/capture_ms", json!(20_001)),
        ("/frames/1/ordinal", json!(0)),
        ("/frames/0/bytes", json!(0)),
        ("/frames/0/bytes", json!(MAX_BYTES + 1)),
        ("/frames/0/timestamp_ms", json!(-1)),
        ("/frames/2/timestamp_ms", json!(1001)),
        ("/frames/2/sha256", json!("z".repeat(64))),
        ("/frames/2/sha256", json!("0".repeat(63))),
        ("/frames/2/bbox", json!([-0.1, 0.0, 0.5, 0.5])),
        ("/frames/2/bbox", json!([0.0, -0.1, 0.5, 0.5])),
        ("/frames/2/bbox", json!([0.0, 0.0, 0.0, 0.5])),
        ("/frames/2/bbox", json!([0.0, 0.0, 0.5, 0.0])),
        ("/frames/2/bbox", json!([0.5, 0.0, 0.6, 0.5])),
        ("/frames/2/bbox", json!([0.0, 0.5, 0.5, 0.6])),
    ] {
        let mut invalid = body.clone();
        *invalid.pointer_mut(field).unwrap() = value;
        assert_status(&post(invalid).await, StatusCode::BAD_REQUEST);
    }
    let mut fewer = body.clone();
    fewer["frames"].as_array_mut().unwrap().pop();
    assert_status(&post(fewer).await, StatusCode::BAD_REQUEST);
    let mut capped = body.clone();
    capped["id"] = json!(Uuid::new_v4());
    capped["frames"] = json!(
        (0..15)
            .map(|ordinal| json!({
                "ordinal": ordinal, "timestamp_ms": 20_000,
                "bbox": [0.5, 0.0, 0.5009, 1.0], "bytes": MAX_BYTES,
                "sha256": "0".repeat(64),
            }))
            .collect::<Vec<_>>()
    );
    capped["capture_ms"] = json!(20_000);
    let max_import = post(capped.clone()).await;
    assert_status(&max_import, StatusCode::CREATED);
    assert_eq!(max_import.body["frame_count"], 15);
    assert_eq!(max_import.body["upload_slots"][14]["ordinal"], 14);
    let mut extra = capped["frames"][14].clone();
    extra["ordinal"] = json!(15);
    capped["id"] = json!(Uuid::new_v4());
    capped["frames"].as_array_mut().unwrap().push(extra);
    assert_status(&post(capped).await, StatusCode::BAD_REQUEST);

    let (a, b) = tokio::join!(post(body.clone()), post(body.clone()));
    let (created, replay) = if a.status == StatusCode::CREATED {
        (a, b)
    } else {
        (b, a)
    };
    assert_status(&created, StatusCode::CREATED);
    assert_status(&replay, StatusCode::OK);
    assert_eq!(created.body, replay.body);
    assert_eq!(created.body["state"], "uploading");
    assert_eq!(created.body["uploaded_frames"], 0);
    assert_eq!(created.body["frame_count"], 3);
    let mut different = body;
    different["capture_ms"] = json!(1200);
    assert_status(&post(different).await, StatusCode::CONFLICT);

    let status_path = format!("{IMPORTS}/{id}");
    let path = format!("{status_path}/frames/0");
    let key = format!("imports-temp/{}/{id}/0", world.store_id);
    let sha256 = hex::encode(Sha256::digest(&bytes));
    let slots = created.body["upload_slots"].as_array().unwrap();
    assert_eq!(slots.len(), 3);
    assert_eq!(slots[0]["upload_path"], path);
    assert_eq!(slots[0]["sha256"], sha256);
    assert_eq!(
        put(&app, &world.seller, &path, bytes.clone()).await.0,
        StatusCode::FORBIDDEN
    );
    assert_eq!(
        put(&world.app, &world.lead, &path, bytes.clone()).await.0,
        StatusCode::SERVICE_UNAVAILABLE
    );
    assert_eq!(
        put(&app, &world.lead, &path, vec![0; MAX_BYTES + 1])
            .await
            .0,
        StatusCode::PAYLOAD_TOO_LARGE
    );
    assert_eq!(
        put(&app, &world.lead, &path, vec![0; MAX_BYTES + 65_536])
            .await
            .0,
        StatusCode::PAYLOAD_TOO_LARGE
    );
    assert_eq!(
        put(&app, &world.lead, &path, vec![7, 8]).await.0,
        StatusCode::BAD_REQUEST
    );
    assert_eq!(
        put(&app, &world.lead, &path, vec![1, 2, 3]).await.0,
        StatusCode::UNPROCESSABLE_ENTITY
    );
    assert!(!storage.exists(&key).await.unwrap());

    let (status, uploaded) = put(&app, &world.lead, &path, bytes.clone()).await;
    assert_eq!(status, StatusCode::OK, "{uploaded}");
    assert_eq!(uploaded["bytes"], 3);
    assert_eq!(uploaded["sha256"], sha256);
    assert_eq!(uploaded["import_id"], json!(id));
    assert_eq!(uploaded["ordinal"], 0);
    assert!(uploaded["uploaded_at"].is_string());
    assert_eq!(storage.get(&key).await.unwrap(), bytes);
    storage.delete(&key).await.unwrap();
    let (status, retry) = put(&app, &world.lead, &path, bytes.clone()).await;
    assert_eq!(status, StatusCode::OK);
    assert_eq!(uploaded, retry);
    assert_eq!(storage.get(&key).await.unwrap(), bytes);

    let other = World::new().await;
    assert_status(
        &send(&app, "GET", &status_path, Some(&other.lead), Value::Null).await,
        StatusCode::NOT_FOUND,
    );
    assert_eq!(
        put(&app, &other.lead, &path, bytes.clone()).await.0,
        StatusCode::NOT_FOUND
    );
    let get = || send(&app, "GET", &status_path, Some(&world.seller), Value::Null);
    let pending = get().await;
    assert_status(&pending, StatusCode::OK);
    assert_eq!(pending.body["state"], "uploading");
    assert_eq!(pending.body["purge_status"], "pending");
    assert_eq!(pending.body["uploaded_frames"], 1);
    assert_eq!(pending.body["purge_attempts"], 0);
    assert_eq!(pending.body["media_purged_at"], Value::Null);
    sqlx::query("UPDATE recognition_imports SET state = 'ready', purge_attempts = 1, purge_error = 'unavailable' WHERE store_id = $1 AND id = $2")
        .bind(world.store_id).bind(id).execute(world.pool()).await.unwrap();
    let failed = get().await;
    assert_eq!(failed.body["state"], "ready");
    assert_eq!(failed.body["purge_status"], "failed");
    assert_eq!(failed.body["purge_attempts"], 1);
    assert_eq!(failed.body["purge_error"], "unavailable");
    assert_eq!(
        put(&app, &world.lead, &path, bytes.clone()).await.0,
        StatusCode::CONFLICT
    );
    sqlx::query(
        "UPDATE recognition_imports SET media_purged_at = now() WHERE store_id = $1 AND id = $2",
    )
    .bind(world.store_id)
    .bind(id)
    .execute(world.pool())
    .await
    .unwrap();
    let purged = get().await;
    assert_eq!(purged.body["state"], "ready");
    assert_eq!(purged.body["purge_status"], "purged");
    assert!(purged.body["media_purged_at"].is_string());
    sqlx::query("UPDATE recognition_imports SET state = 'uploading', expires_at = now() WHERE store_id = $1 AND id = $2")
        .bind(world.store_id).bind(id).execute(world.pool()).await.unwrap();
    assert_eq!(
        put(&app, &world.lead, &path, bytes).await.0,
        StatusCode::GONE
    );
}

fn png(image: image::RgbImage) -> Vec<u8> {
    let mut output = Cursor::new(Vec::new());
    image
        .write_to(&mut output, image::ImageFormat::Png)
        .unwrap();
    output.into_inner()
}

#[tokio::test]
#[ignore = "requires DATABASE_URL"]
async fn staged_product_creation_reuses_duplicate_check_and_queues_fitter() {
    let mut world = World::new().await;
    let index = Arc::new(InMemoryVectorIndex::default());
    let image = image::RgbImage::from_fn(30, 40, |x, y| image::Rgb([x as u8, y as u8, 100]));
    let [x, y, w, h] = BBOX;
    let (width, height) = (image.width() as f32, image.height() as f32);
    let pixel_bbox = [x * width, y * height, w * width, h * height];
    let cropped = png(crop_with_padding(&image, pixel_bbox, 0.08).unwrap());
    let bytes = png(image);
    let duplicate = world.product("Duplicate", 100, None).await;
    index
        .upsert(
            world.store_id,
            duplicate,
            Uuid::new_v4(),
            MockEmbedder.model(),
            MockEmbedder.embed(&cropped).unwrap(),
        )
        .await
        .unwrap();
    world.state.vector_index = Some(index);
    world.state.embedder = Some(Arc::new(MockEmbedder));
    world.state.temp_storage = Some(Arc::new(MemoryObjectStore::default()));
    let app = router(world.state.clone());
    let import = Uuid::new_v4();
    let product = Uuid::new_v4();
    let image_id = Uuid::new_v4();
    sqlx::query("INSERT INTO images (id, store_id, object_key, content_type, byte_size) VALUES ($1, $2, $3, 'image/png', 1)")
        .bind(image_id).bind(world.store_id).bind(format!("test/{image_id}.png"))
        .execute(world.pool()).await.unwrap();
    let mut body = json!({
        "id": product, "recognition_import_id": import, "price": 200, "image_ids": [],
    });
    let create = |body| send(&app, "POST", "/v1/products", Some(&world.lead), body);
    assert_status(&create(body.clone()).await, StatusCode::NOT_FOUND);
    assert_status(
        &send(
            &app,
            "POST",
            IMPORTS,
            Some(&world.lead),
            manifest(import, &bytes),
        )
        .await,
        StatusCode::CREATED,
    );
    assert_status(&create(body.clone()).await, StatusCode::CONFLICT);
    for ordinal in 0..3 {
        let path = format!("{IMPORTS}/{import}/frames/{ordinal}");
        assert_eq!(
            put(&app, &world.lead, &path, bytes.clone()).await.0,
            StatusCode::OK
        );
    }
    let conflict = create(body.clone()).await;
    assert_status(&conflict, StatusCode::CONFLICT);
    assert_eq!(conflict.body["code"], "duplicate_suspected");

    body["force_new"] = json!(true);
    body["image_ids"] = json!([image_id]);
    let mut listener = sqlx::postgres::PgListener::connect_with(world.pool())
        .await
        .unwrap();
    listener.listen("recognition_imports").await.unwrap();
    let inference_permit = world
        .state
        .inference_slots
        .clone()
        .acquire_owned()
        .await
        .unwrap();
    let created = tokio::time::timeout(std::time::Duration::from_secs(2), create(body.clone()))
        .await
        .expect("forced staged enrollment must return while inference is occupied");
    drop(inference_permit);
    assert_status(&created, StatusCode::CREATED);
    assert_eq!(created.body["id"], json!(product));
    assert_eq!(created.body["index_status"], "pending");
    assert_eq!(created.body["images"][0]["image_id"], json!(image_id));
    let message = tokio::time::timeout(std::time::Duration::from_secs(2), listener.recv())
        .await
        .unwrap()
        .unwrap();
    assert_eq!(message.payload(), import.to_string());
    let status = send(
        &app,
        "GET",
        &format!("{IMPORTS}/{import}"),
        Some(&world.lead),
        Value::Null,
    )
    .await;
    assert_eq!(status.body["state"], "queued");
    assert_eq!(status.body["product_id"], json!(product));
    assert_eq!(status.body["uploaded_frames"], 3);
    let legacy_jobs: i64 =
        sqlx::query_scalar("SELECT count(*) FROM index_jobs WHERE product_id = $1")
            .bind(product)
            .fetch_one(world.pool())
            .await
            .unwrap();
    assert_eq!(legacy_jobs, 0);
    assert_status(&create(body.clone()).await, StatusCode::OK);
    body["id"] = json!(Uuid::new_v4());
    assert_status(&create(body).await, StatusCode::CONFLICT);

    let second_import = Uuid::new_v4();
    assert_status(
        &send(
            &app,
            "POST",
            IMPORTS,
            Some(&world.lead),
            manifest(second_import, &bytes),
        )
        .await,
        StatusCode::CREATED,
    );
    for ordinal in 0..3 {
        let path = format!("{IMPORTS}/{second_import}/frames/{ordinal}");
        assert_eq!(
            put(&app, &world.lead, &path, bytes.clone()).await.0,
            StatusCode::OK
        );
    }
    let placeholder = |id| {
        json!({
            "id": id, "recognition_import_id": second_import, "price": 200, "force_new": true,
        })
    };
    let (first, second) = (Uuid::new_v4(), Uuid::new_v4());
    let (a, b) = tokio::join!(create(placeholder(first)), create(placeholder(second)));
    let (created, conflict) = if a.status == StatusCode::CREATED {
        (a, b)
    } else {
        (b, a)
    };
    assert_status(&created, StatusCode::CREATED);
    assert_status(&conflict, StatusCode::CONFLICT);
    assert_eq!(created.body["images"], json!([]));
    assert_eq!(created.body["index_status"], "pending");
    let created_count: i64 = sqlx::query_scalar("SELECT count(*) FROM products WHERE id = ANY($1)")
        .bind([first, second].as_slice())
        .fetch_one(world.pool())
        .await
        .unwrap();
    assert_eq!(created_count, 1);
}
