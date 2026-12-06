//! Recognition fitting through the staged enrollment route against isolated Postgres databases.
mod common;

use axum::{
    Router,
    body::{Body, to_bytes},
    http::{Request, StatusCode},
};
use chrono::{DateTime, Utc};
use common::world::send;
use pgvector::Vector;
use serde_json::{Value, json};
use sha2::{Digest, Sha256};
use sqlx::PgPool;
use std::{
    io::Cursor,
    sync::{
        Arc,
        atomic::{AtomicI32, AtomicU8, Ordering::Relaxed},
    },
    time::Duration,
};
use taphoa_api::{
    AppState,
    catalog::index_jobs::WorkerConfig,
    images::PgImageRepository,
    recognition::{
        fitter::{Fitter, sweep_purges},
        pgvector::PgVectorIndex,
    },
    router,
    storage::{MemoryObjectStore, ObjectStore, SignedUrl},
};
use taphoa_recognition::{
    EmbedError, Embedder, ImageEncoding, PointPrompt, PointSegment, PointSegmenter, Segment,
    SegmentError, Segmenter,
};
use tokio::sync::{Notify, watch};
use tower::ServiceExt;
use uuid::Uuid;

const MODEL: &str = "fitter-test";
const IMPORTS: &str = "/v1/recognition/imports";
const FRAMES: usize = 3;

#[derive(Default)]
struct TempStorage {
    objects: MemoryObjectStore,
    fault: AtomicU8,
    block_get: AtomicI32,
    reading: Notify,
    resume: Notify,
}

#[async_trait::async_trait]
impl ObjectStore for TempStorage {
    async fn put(&self, key: &str, content_type: &str, bytes: Vec<u8>) -> anyhow::Result<()> {
        self.objects.put(key, content_type, bytes).await
    }

    async fn delete(&self, key: &str) -> anyhow::Result<()> {
        match self.fault.load(Relaxed) {
            1 => anyhow::bail!("delete failed"),
            3 => Ok(()),
            _ => self.objects.delete(key).await,
        }
    }

    async fn exists(&self, key: &str) -> anyhow::Result<bool> {
        anyhow::ensure!(self.fault.load(Relaxed) != 2, "exists failed");
        self.objects.exists(key).await
    }

    async fn get(&self, key: &str) -> anyhow::Result<Vec<u8>> {
        let bytes = self.objects.get(key).await?;
        if self.block_get.fetch_sub(1, Relaxed) == 1 {
            self.reading.notify_one();
            self.resume.notified().await;
        }
        Ok(bytes)
    }

    async fn head_bucket(&self) -> anyhow::Result<()> {
        self.objects.head_bucket().await
    }

    async fn presign_get(&self, key: &str, ttl: Duration) -> anyhow::Result<SignedUrl> {
        Ok(SignedUrl {
            url: format!("https://storage.test/{key}"),
            expires_at: Utc::now() + chrono::Duration::from_std(ttl)?,
        })
    }
}

struct ColorEmbedder(usize);

impl Embedder for ColorEmbedder {
    fn model(&self) -> &str {
        MODEL
    }
    fn dim(&self) -> usize {
        self.0
    }
    fn embed(&self, image: &[u8]) -> Result<Vec<f32>, EmbedError> {
        let rgb = taphoa_recognition::crop::decode_limited(image)
            .map_err(EmbedError::InvalidImage)?
            .into_rgb8();
        let color = usize::from(rgb.get_pixel(rgb.width() / 2, rgb.height() / 2)[0] / 20);
        let mut vector = vec![0.0; self.0];
        vector[color] = 1.0;
        Ok(vector)
    }
}

struct EnrollmentSegmenter;

impl PointSegmenter for EnrollmentSegmenter {
    fn encode(&self, image: &[u8]) -> Result<Arc<ImageEncoding>, SegmentError> {
        let rgb = taphoa_recognition::crop::decode_limited(image)
            .map_err(SegmentError::InvalidImage)?
            .into_rgb8();
        Ok(Arc::new(ImageEncoding::external(
            rgb.width(),
            rgb.height(),
            Arc::new(()),
        )))
    }

    fn decode_points(
        &self,
        encoding: &ImageEncoding,
        points: &[PointPrompt],
    ) -> Result<PointSegment, SegmentError> {
        assert_eq!(
            points,
            &[PointPrompt {
                x: 21.0,
                y: 20.0,
                label: 1
            }]
        );
        Ok(PointSegment {
            segment: Segment {
                bbox: [6.0, 10.0, 30.0, 20.0],
                score: 0.9,
                area: 600,
            },
            mask: image::GrayImage::from_fn(encoding.width, encoding.height, |x, y| {
                image::Luma([if (6..36).contains(&x) && (10..30).contains(&y) {
                    255
                } else {
                    0
                }])
            }),
        })
    }
}

impl Segmenter for EnrollmentSegmenter {
    fn segment(&self, image: &[u8]) -> Result<Vec<Segment>, SegmentError> {
        Ok(self
            .segment_with_masks(image, None)?
            .into_iter()
            .map(|(segment, _)| segment)
            .collect())
    }

    fn segment_with_masks(
        &self,
        image: &[u8],
        _: Option<&taphoa_recognition::work::WorkControl>,
    ) -> Result<Vec<taphoa_recognition::MaskedSegment>, SegmentError> {
        let encoding = self.encode(image)?;
        let foreground = self.decode_points(
            &encoding,
            &[PointPrompt {
                x: 21.0,
                y: 20.0,
                label: 1,
            }],
        )?;
        Ok(vec![(foreground.segment, Some(foreground.mask))])
    }
}

struct Fixture {
    pool: PgPool,
    app: Router,
    state: AppState,
    storage: Arc<TempStorage>,
    token: String,
    store: Uuid,
    import: Uuid,
    product: Uuid,
    bytes: Vec<Vec<u8>>,
    dim: usize,
}

impl Fixture {
    async fn staged(pool: PgPool, dim: usize) -> Self {
        Self::staged_frames(pool, dim, FRAMES).await
    }

    async fn staged_frames(pool: PgPool, dim: usize, frame_count: usize) -> Self {
        let storage = Arc::new(TempStorage::default());
        let mut state = AppState {
            postgres: Some(pool.clone()),
            embedder: Some(Arc::new(ColorEmbedder(dim))),
            segmenter: Some(Arc::new(EnrollmentSegmenter)),
            point_segmenter: Some(Arc::new(EnrollmentSegmenter)),
            storage: Some(Arc::new(TempStorage::default())),
            temp_storage: Some(storage.clone()),
            image_repository: Some(Arc::new(PgImageRepository(pool.clone()))),
            vector_index: Some(Arc::new(PgVectorIndex::new(pool.clone()))),
            ..AppState::default()
        };
        common::clerk::install(&mut state);
        let app = router(state.clone());
        let token = common::clerk::token();
        let store = send(
            &app,
            "POST",
            "/v1/stores",
            Some(&token),
            json!({"store_name":"Fitter","display_name":"Lead"}),
        )
        .await;
        assert_eq!(store.status, StatusCode::CREATED, "{}", store.body);
        let store = serde_json::from_value(store.body["store"]["id"].clone()).unwrap();
        let import = Uuid::new_v4();
        let bytes: Vec<_> = (0..frame_count)
            .map(|i| {
                let color = (i % 6 * 20) as u8;
                let image = image::RgbImage::from_fn(48, 40, |x, y| {
                    image::Rgb([color, ((x + y) % 2 * 200) as u8, 20])
                });
                let mut png = Cursor::new(Vec::new());
                image.write_to(&mut png, image::ImageFormat::Png).unwrap();
                png.into_inner()
            })
            .collect();
        let frames: Vec<_> = bytes
            .iter()
            .enumerate()
            .map(|(ordinal, bytes)| {
                json!({
                    "ordinal": ordinal, "timestamp_ms": ordinal * 500,
                    "bbox": [0.125, 0.25, 0.625, 0.5],
                    "bytes": bytes.len(), "sha256": hex::encode(Sha256::digest(bytes)),
                })
            })
            .collect();
        let created = send(
            &app,
            "POST",
            IMPORTS,
            Some(&token),
            json!({"id":import,"capture_ms":(frame_count - 1) * 500,"frames":frames}),
        )
        .await;
        assert_eq!(created.status, StatusCode::CREATED, "{}", created.body);
        for (ordinal, bytes) in bytes.iter().enumerate() {
            let response = app
                .clone()
                .oneshot(
                    Request::put(format!("{IMPORTS}/{import}/frames/{ordinal}"))
                        .header("authorization", format!("Bearer {token}"))
                        .header("content-type", "image/png")
                        .body(Body::from(bytes.clone()))
                        .unwrap(),
                )
                .await
                .unwrap();
            assert_eq!(response.status(), StatusCode::OK);
        }
        Self {
            pool,
            app,
            state,
            storage,
            token,
            store,
            import,
            product: Uuid::new_v4(),
            bytes,
            dim,
        }
    }

    async fn enqueue(&self) {
        let created = send(
            &self.app,
            "POST",
            "/v1/products",
            Some(&self.token),
            json!({
                "id":self.product,"recognition_import_id":self.import,"price":200,"force_new":true,
            }),
        )
        .await;
        assert_eq!(created.status, StatusCode::CREATED, "{}", created.body);
        assert_eq!(created.body["index_status"], "pending");
    }

    fn fitter(&self) -> Fitter {
        Fitter::new(
            &self.state,
            WorkerConfig {
                backoff_base: Duration::from_secs(10),
                ..WorkerConfig::default()
            },
        )
        .unwrap()
    }

    fn key(&self, ordinal: usize) -> String {
        format!("imports-temp/{}/{}/{ordinal}", self.store, self.import)
    }

    async fn status(&self) -> Value {
        let status = send(
            &self.app,
            "GET",
            &format!("{IMPORTS}/{}", self.import),
            Some(&self.token),
            Value::Null,
        )
        .await;
        assert_eq!(status.status, StatusCode::OK, "{}", status.body);
        status.body
    }

    async fn index_status(&self) -> String {
        sqlx::query_scalar("SELECT index_status FROM products WHERE id=$1 AND store_id=$2")
            .bind(self.product)
            .bind(self.store)
            .fetch_one(&self.pool)
            .await
            .unwrap()
    }

    async fn indexed_events(&self) -> Vec<Value> {
        sqlx::query_scalar(
            "SELECT payload->'data' FROM outbox_events WHERE store_id=$1 AND type='product.indexed'",
        ).bind(self.store).fetch_all(&self.pool).await.unwrap()
    }

    async fn bundle_count(&self) -> i64 {
        sqlx::query_scalar(
            "SELECT count(*) FROM recognition_sku_bundles WHERE store_id=$1 AND product_id=$2",
        )
        .bind(self.store)
        .bind(self.product)
        .fetch_one(&self.pool)
        .await
        .unwrap()
    }

    async fn epoch(&self) -> Option<i64> {
        sqlx::query_scalar(
            "SELECT epoch FROM recognition_store_state WHERE store_id=$1 AND model_key=$2",
        )
        .bind(self.store)
        .bind(MODEL)
        .fetch_optional(&self.pool)
        .await
        .unwrap()
    }

    async fn assert_purged(&self, state: &str) {
        let status = self.status().await;
        assert_eq!(status["state"], state);
        assert_eq!(status["purge_status"], "purged");
        assert!(status["media_purged_at"].is_string());
        let rows: i64 = sqlx::query_scalar(
            "SELECT count(*) FROM recognition_import_frames WHERE store_id=$1 AND import_id=$2",
        )
        .bind(self.store)
        .bind(self.import)
        .fetch_one(&self.pool)
        .await
        .unwrap();
        assert_eq!(rows, 0);
        for ordinal in 0..self.bytes.len() {
            assert!(!self.storage.exists(&self.key(ordinal)).await.unwrap());
        }
    }

    async fn assert_cancelled(&self) {
        let lease: Option<DateTime<Utc>> = sqlx::query_scalar(
            "SELECT lease_until FROM recognition_imports WHERE store_id=$1 AND id=$2",
        )
        .bind(self.store)
        .bind(self.import)
        .fetch_one(&self.pool)
        .await
        .unwrap();
        assert_eq!(lease, None);
        self.assert_purged("cancelled").await;
        assert!(self.indexed_events().await.is_empty());
    }

    async fn assert_ready(&self, expected_epoch: i64) {
        assert_eq!(self.index_status().await, "ready");
        assert_eq!(self.bundle_count().await, 1);
        assert_eq!(self.epoch().await, Some(expected_epoch));
        assert_eq!(
            self.indexed_events().await,
            vec![json!({
                "product_id":self.product, "index_status":"ready", "reference_count":self.bytes.len().min(6),
            })]
        );
        let gallery = self
            .state
            .gallery_cache
            .load_and_verify_epoch(&self.pool, self.store, MODEL, expected_epoch)
            .await
            .unwrap();
        assert_eq!(gallery.dim, self.dim);
        assert_eq!(gallery.epoch, expected_epoch);
        assert_eq!(gallery.bundles.len(), 1);
        assert_eq!(gallery.bundles[0].product_id, self.product);
    }

    async fn scan(&self) -> Value {
        let mut state = self.state.clone();
        state.gallery_cache = Arc::default();
        let mut body = b"--SCAN\r\ncontent-disposition: form-data; name=\"image\"; filename=\"photo.png\"\r\ncontent-type: image/png\r\n\r\n".to_vec();
        body.extend_from_slice(&self.bytes[0]);
        body.extend_from_slice(b"\r\n--SCAN--\r\n");
        let response = router(state)
            .oneshot(
                Request::post("/v1/recognition/scans")
                    .header("content-type", "multipart/form-data; boundary=SCAN")
                    .header("authorization", format!("Bearer {}", self.token))
                    .body(Body::from(body))
                    .unwrap(),
            )
            .await
            .unwrap();
        let status = response.status();
        let json: Value =
            serde_json::from_slice(&to_bytes(response.into_body(), 128 * 1024).await.unwrap())
                .unwrap();
        assert_eq!(status, StatusCode::CREATED, "{json}");
        json
    }
}

#[sqlx::test(migrator = "taphoa_api::MIGRATOR")]
#[ignore = "requires DATABASE_URL"]
async fn six_curated_views_and_prototype_survive_raw_media_purge(pool: PgPool) {
    let f = Fixture::staged_frames(pool, 384, 15).await;
    f.enqueue().await;
    assert!(f.fitter().process_next().await.unwrap());
    f.assert_ready(1).await;
    f.assert_purged("ready").await;
    let rows: Vec<(i16, Vec<u8>, Vector)> = sqlx::query_as(
        "SELECT ordinal, cutout, embedding FROM recognition_import_samples
         WHERE store_id=$1 ORDER BY ordinal",
    )
    .bind(f.store)
    .fetch_all(&f.pool)
    .await
    .unwrap();
    assert_eq!(rows.len(), 6);
    for i in 0..15 {
        assert!(!f.storage.exists(&f.key(i)).await.unwrap());
    }
    let mut angles = std::collections::HashSet::new();
    for (i, (ordinal, cutout, embedding)) in rows.into_iter().enumerate() {
        assert_eq!(usize::try_from(ordinal).unwrap(), i);
        let image = taphoa_recognition::crop::decode_limited(&cutout)
            .unwrap()
            .into_rgb8();
        assert_eq!(
            *image.get_pixel(0, 0),
            taphoa_recognition::crop::CUTOUT_BACKGROUND
        );
        let angle = usize::from(image.get_pixel(image.width() / 2, image.height() / 2)[0] / 20);
        assert!(angles.insert(angle));
        let embedding: Vec<f32> = embedding.into();
        assert_eq!(embedding.len(), 384);
        assert_eq!(embedding[angle], 1.0);
    }
    let photos: Vec<(i16, String)> = sqlx::query_as(
        "SELECT p.position, i.object_key FROM product_images p JOIN images i ON i.id=p.image_id
         WHERE p.product_id=$1 ORDER BY p.position",
    )
    .bind(f.product)
    .fetch_all(&f.pool)
    .await
    .unwrap();
    assert_eq!(photos.len(), 6);
    for (i, (position, key)) in photos.iter().enumerate() {
        assert_eq!(*position, i as i16);
        let bytes = f.state.storage.as_ref().unwrap().get(key).await.unwrap();
        let image = taphoa_recognition::crop::decode_limited(&bytes)
            .unwrap()
            .into_rgb8();
        assert_eq!(
            *image.get_pixel(0, 0),
            taphoa_recognition::crop::CUTOUT_BACKGROUND
        );
    }
    let (reference_count, prototype): (i32, Vector) = sqlx::query_as(
        "SELECT reference_count, embedding FROM product_prototypes WHERE product_id=$1 AND model=$2",
    ).bind(f.product).bind(MODEL).fetch_one(&f.pool).await.unwrap();
    assert_eq!(reference_count, 6);
    for angle in angles {
        assert!((prototype.as_slice()[angle] - 1.0 / 6.0_f32.sqrt()).abs() < 1e-6);
    }

    let scan = f.scan().await;
    let detection = &scan["detections"][0];
    assert_eq!(detection["match"], "matched", "{scan}");
    assert_eq!(
        detection["candidates"][0]["product_id"],
        f.product.to_string()
    );
    let expected = 0.8 + 0.2 / 6.0_f64.sqrt();
    assert!((detection["candidates"][0]["similarity"].as_f64().unwrap() - expected).abs() < 1e-6);
    sqlx::query(
        "UPDATE recognition_sku_bundles SET suggest_only=true WHERE store_id=$1 AND product_id=$2",
    )
    .bind(f.store)
    .bind(f.product)
    .execute(&f.pool)
    .await
    .unwrap();
    let scan = f.scan().await;
    assert_eq!(scan["detections"][0]["match"], "ambiguous", "{scan}");
}

#[sqlx::test(migrator = "taphoa_api::MIGRATOR")]
#[ignore = "requires DATABASE_URL"]
async fn unreachable_worker_publishes_cpu_fit(pool: PgPool) {
    let mut f = Fixture::staged(pool, 384).await;
    f.enqueue().await;
    let listener = tokio::net::TcpListener::bind("127.0.0.1:0").await.unwrap();
    let url = format!("http://{}", listener.local_addr().unwrap());
    drop(listener);
    f.state.remote_models = Some(Arc::new(
        taphoa_api::remote_models::RemoteModels::new(
            &url,
            "fitter-test-inference-token-0123456789",
            f.state.clone(),
        )
        .unwrap(),
    ));
    assert!(f.fitter().process_next().await.unwrap());
    f.assert_purged("ready").await;
    let source: String = sqlx::query_scalar(
        "SELECT fit_recipe->>'fit_source' FROM recognition_sku_bundles WHERE store_id=$1",
    )
    .bind(f.store)
    .fetch_one(&f.pool)
    .await
    .unwrap();
    assert_eq!(source, "local_cpu");
}

#[sqlx::test(migrator = "taphoa_api::MIGRATOR")]
#[ignore = "requires DATABASE_URL"]
async fn staged_enrollment_publishes_verifies_emits_and_purges(pool: PgPool) {
    let f = Fixture::staged(pool, 768).await;
    f.enqueue().await;
    for ordinal in 0..FRAMES {
        assert_eq!(
            f.storage.get(&f.key(ordinal)).await.unwrap(),
            f.bytes[ordinal]
        );
    }
    assert!(f.fitter().process_next().await.unwrap());
    f.assert_ready(1).await;
    f.assert_purged("ready").await;
    let (source, threshold, suggest_only, recipe): (Uuid, f32, bool, Value) = sqlx::query_as(
        "SELECT source_import_id, accept_threshold, suggest_only, fit_recipe
         FROM recognition_sku_bundles WHERE store_id=$1 AND product_id=$2",
    )
    .bind(f.store)
    .bind(f.product)
    .fetch_one(&f.pool)
    .await
    .unwrap();
    assert_eq!((source, threshold, suggest_only), (f.import, 0.8, false));
    assert_eq!(recipe["positive_groups"], 3);
    let rows: Vec<(i16, String, i16, i32)> = sqlx::query_as(
        "SELECT ordinal, kind, source_group, vector_dims(embedding)
         FROM recognition_sku_vectors WHERE store_id=$1 ORDER BY ordinal",
    )
    .bind(f.store)
    .fetch_all(&f.pool)
    .await
    .unwrap();
    assert_eq!(rows.len(), 6);
    for (i, (ordinal, kind, group, dim)) in rows.iter().enumerate() {
        assert_eq!(i16::try_from(i).unwrap(), *ordinal);
        assert!(matches!(
            kind.as_str(),
            "real_medoid" | "centroid" | "partial_medoid"
        ));
        assert!(*group >= 0);
        assert_eq!(*dim, 768);
    }
    let serving: bool = sqlx::query_scalar(
        "SELECT is_serving FROM recognition_store_state WHERE store_id=$1 AND model_key=$2",
    )
    .bind(f.store)
    .bind(MODEL)
    .fetch_one(&f.pool)
    .await
    .unwrap();
    assert!(serving);
    assert!(!f.fitter().process_next().await.unwrap());
}

#[sqlx::test(migrator = "taphoa_api::MIGRATOR")]
#[ignore = "requires DATABASE_URL"]
async fn stale_generation_cannot_publish_or_advance_epoch(pool: PgPool) {
    let f = Fixture::staged(pool, 384).await;
    f.enqueue().await;
    f.storage.block_get.store(3, Relaxed);
    let old = f.fitter();
    let processing = tokio::spawn(async move { old.process_next().await });
    tokio::time::timeout(Duration::from_secs(5), f.storage.reading.notified())
        .await
        .unwrap();
    let generation: i64 = sqlx::query_scalar(
        "UPDATE recognition_imports SET lease_generation=lease_generation+1,
         lease_until=now() + interval '1 minute' WHERE store_id=$1 AND id=$2
         AND state='running' AND lease_generation=1 RETURNING lease_generation",
    )
    .bind(f.store)
    .bind(f.import)
    .fetch_one(&f.pool)
    .await
    .unwrap();
    assert_eq!(generation, 2);
    f.storage.resume.notify_one();
    assert!(processing.await.unwrap().unwrap());
    assert_eq!(f.bundle_count().await, 0);
    assert_eq!(f.epoch().await, None);
    assert_eq!(f.status().await["state"], "running");
    assert!(f.indexed_events().await.is_empty());

    sqlx::query("UPDATE recognition_imports SET lease_until=now() WHERE store_id=$1 AND id=$2")
        .bind(f.store)
        .bind(f.import)
        .execute(&f.pool)
        .await
        .unwrap();
    assert!(f.fitter().process_next().await.unwrap());
    let (generation, attempts, lease): (i64, i32, Option<DateTime<Utc>>) = sqlx::query_as(
        "SELECT lease_generation, attempts, lease_until FROM recognition_imports
         WHERE store_id=$1 AND id=$2",
    )
    .bind(f.store)
    .bind(f.import)
    .fetch_one(&f.pool)
    .await
    .unwrap();
    assert_eq!((generation, attempts, lease), (3, 2, None));
    f.assert_ready(1).await;
    f.assert_purged("ready").await;
}

async fn seed_pending_publication(f: &Fixture) {
    let bundle: i64 = sqlx::query_scalar(
        "INSERT INTO recognition_sku_bundles
         (store_id, product_id, model_key, source_import_id, accept_threshold)
         VALUES ($1,$2,$3,$4,0.8) RETURNING id",
    )
    .bind(f.store)
    .bind(f.product)
    .bind(MODEL)
    .bind(f.import)
    .fetch_one(&f.pool)
    .await
    .unwrap();
    let mut vector = vec![0.0; f.dim];
    vector[0] = 1.0;
    sqlx::query(
        "INSERT INTO recognition_sku_vectors (store_id,bundle_id,ordinal,kind,source_group,embedding)
         VALUES ($1,$2,0,'real_medoid',0,$3)",
    ).bind(f.store).bind(bundle).bind(Vector::from(vector)).execute(&f.pool).await.unwrap();
    sqlx::query("INSERT INTO recognition_store_state (store_id,model_key,epoch,is_serving) VALUES ($1,$2,1,true)")
        .bind(f.store).bind(MODEL).execute(&f.pool).await.unwrap();
    sqlx::query("INSERT INTO recognition_gallery_changes (store_id,model_key,epoch,product_id,bundle_id) VALUES ($1,$2,2,$3,$4)")
        .bind(f.store).bind(MODEL).bind(f.product).bind(bundle).execute(&f.pool).await.unwrap();
    sqlx::query(
        "UPDATE recognition_imports SET state='published', lease_generation=1, attempts=1,
         lease_until=now() + interval '1 hour', published_model_key=$3, published_epoch=2
         WHERE store_id=$1 AND id=$2",
    )
    .bind(f.store)
    .bind(f.import)
    .bind(MODEL)
    .execute(&f.pool)
    .await
    .unwrap();
}

#[sqlx::test(migrator = "taphoa_api::MIGRATOR")]
#[ignore = "requires DATABASE_URL"]
async fn expired_published_claim_retries_pull_without_refitting_or_republishing(pool: PgPool) {
    let f = Fixture::staged(pool, 384).await;
    f.enqueue().await;
    seed_pending_publication(&f).await;
    sqlx::query(
        "UPDATE recognition_imports SET expires_at=now() - interval '1 second'
         WHERE store_id=$1 AND id=$2",
    )
    .bind(f.store)
    .bind(f.import)
    .execute(&f.pool)
    .await
    .unwrap();
    // Claiming this published import must never read the staged photos.
    f.storage.block_get.store(1, Relaxed);
    let fitter = f.fitter();
    assert!(
        tokio::time::timeout(Duration::from_secs(5), fitter.process_next())
            .await
            .unwrap()
            .unwrap()
    );
    assert_eq!(f.status().await["state"], "published");
    assert_eq!(f.index_status().await, "pending");
    assert!(f.indexed_events().await.is_empty());
    assert_eq!(f.bundle_count().await, 1);
    assert!(f.storage.exists(&f.key(0)).await.unwrap());
    assert!(!fitter.process_next().await.unwrap());
    sqlx::query("UPDATE recognition_store_state SET epoch=2 WHERE store_id=$1 AND model_key=$2")
        .bind(f.store)
        .bind(MODEL)
        .execute(&f.pool)
        .await
        .unwrap();
    sqlx::query("UPDATE recognition_imports SET run_after=now() WHERE store_id=$1 AND id=$2")
        .bind(f.store)
        .bind(f.import)
        .execute(&f.pool)
        .await
        .unwrap();
    assert!(fitter.process_next().await.unwrap());
    assert_eq!(f.storage.block_get.load(Relaxed), 1);
    f.assert_ready(2).await;
    f.assert_purged("ready").await;
}

#[sqlx::test(migrator = "taphoa_api::MIGRATOR")]
#[ignore = "requires DATABASE_URL"]
async fn expiry_sweep_preserves_media_for_a_running_active_lease(pool: PgPool) {
    let f = Fixture::staged(pool, 384).await;
    f.enqueue().await;
    f.storage.block_get.store(1, Relaxed);
    let fitter = f.fitter();
    let processing = tokio::spawn(async move { fitter.process_next().await });
    tokio::time::timeout(Duration::from_secs(5), f.storage.reading.notified())
        .await
        .unwrap();
    sqlx::query(
        "UPDATE recognition_imports SET expires_at=now() - interval '1 second'
         WHERE store_id=$1 AND id=$2",
    )
    .bind(f.store)
    .bind(f.import)
    .execute(&f.pool)
    .await
    .unwrap();
    sweep_purges(&f.pool, &*f.storage, Utc::now())
        .await
        .unwrap();
    assert_eq!(f.status().await["state"], "running");
    for ordinal in 0..FRAMES {
        assert!(f.storage.exists(&f.key(ordinal)).await.unwrap());
    }
    f.storage.resume.notify_one();
    assert!(processing.await.unwrap().unwrap());
    f.assert_ready(1).await;
    f.assert_purged("ready").await;
}

#[sqlx::test(migrator = "taphoa_api::MIGRATOR")]
#[ignore = "requires DATABASE_URL"]
async fn failed_delete_or_verification_keeps_ready_import_retryable(pool: PgPool) {
    for fault in [1, 2, 3] {
        let f = Fixture::staged(pool.clone(), 384).await;
        f.enqueue().await;
        f.storage.fault.store(fault, Relaxed);
        assert!(f.fitter().process_next().await.unwrap());
        f.assert_ready(1).await;
        let status = f.status().await;
        assert_eq!(status["state"], "ready");
        assert_eq!(status["purge_status"], "failed");
        assert_eq!(status["media_purged_at"], Value::Null);
        assert_eq!(status["purge_attempts"], 1);
        assert_eq!(status["uploaded_frames"], FRAMES);
        f.storage.fault.store(0, Relaxed);
        sweep_purges(&f.pool, &*f.storage, Utc::now())
            .await
            .unwrap();
        f.assert_purged("ready").await;
        assert_eq!(f.status().await["purge_attempts"], 1);
    }
}

#[sqlx::test(migrator = "taphoa_api::MIGRATOR")]
#[ignore = "requires DATABASE_URL"]
async fn expiry_sweep_marks_and_purges_abandoned_uploads(pool: PgPool) {
    let f = Fixture::staged(pool, 384).await;
    let expires_at: DateTime<Utc> = sqlx::query_scalar(
        "SELECT expires_at FROM recognition_imports WHERE store_id=$1 AND id=$2",
    )
    .bind(f.store)
    .bind(f.import)
    .fetch_one(&f.pool)
    .await
    .unwrap();
    sweep_purges(
        &f.pool,
        &*f.storage,
        expires_at - chrono::Duration::seconds(1),
    )
    .await
    .unwrap();
    assert_eq!(f.status().await["state"], "uploading");
    assert!(f.storage.exists(&f.key(0)).await.unwrap());

    sweep_purges(&f.pool, &*f.storage, expires_at)
        .await
        .unwrap();
    f.assert_purged("expired").await;
    sweep_purges(&f.pool, &*f.storage, expires_at)
        .await
        .unwrap();
    assert_eq!(f.status().await["purge_attempts"], 0);
}

#[sqlx::test(migrator = "taphoa_api::MIGRATOR")]
#[ignore = "requires DATABASE_URL"]
async fn fitting_errors_back_off_then_fail_and_purge(pool: PgPool) {
    let f = Fixture::staged(pool, 384).await;
    f.enqueue().await;
    f.storage.delete(&f.key(0)).await.unwrap();
    let fitter = f.fitter();
    for attempt in 1..=5 {
        assert!(fitter.process_next().await.unwrap());
        let (attempts, delay): (i32, f64) = sqlx::query_as(
            "SELECT attempts, EXTRACT(epoch FROM run_after - updated_at)::float8
             FROM recognition_imports WHERE store_id=$1 AND id=$2",
        )
        .bind(f.store)
        .bind(f.import)
        .fetch_one(&f.pool)
        .await
        .unwrap();
        assert_eq!(attempts, attempt);
        if attempt < 5 {
            assert_eq!(delay, [20.0, 40.0, 80.0, 160.0][attempt as usize - 1]);
            assert_eq!(f.status().await["state"], "queued");
            assert!(!fitter.process_next().await.unwrap());
            sqlx::query(
                "UPDATE recognition_imports SET run_after=now() WHERE store_id=$1 AND id=$2",
            )
            .bind(f.store)
            .bind(f.import)
            .execute(&f.pool)
            .await
            .unwrap();
        }
    }
    assert_eq!(f.index_status().await, "failed");
    assert_eq!(f.status().await["error_code"], "fitting_failed");
    f.assert_purged("failed").await;
    assert_eq!(
        f.indexed_events().await,
        vec![json!({
            "product_id": f.product, "index_status": "failed", "reference_count": 0
        })]
    );
    assert_eq!(f.bundle_count().await, 0);
    assert_eq!(f.epoch().await, None);
}

#[sqlx::test(migrator = "taphoa_api::MIGRATOR")]
#[ignore = "requires DATABASE_URL"]
async fn background_worker_polls_and_stops_on_shutdown(pool: PgPool) {
    let f = Fixture::staged(pool, 384).await;
    f.enqueue().await;
    sqlx::query(
        "UPDATE recognition_imports SET run_after=now() + interval '1 day'
         WHERE store_id=$1 AND id=$2",
    )
    .bind(f.store)
    .bind(f.import)
    .execute(&f.pool)
    .await
    .unwrap();
    let (shutdown, rx) = watch::channel(false);
    let worker = Fitter::new(
        &f.state,
        WorkerConfig {
            poll_interval: Duration::from_millis(25),
            ..WorkerConfig::default()
        },
    )
    .unwrap()
    .spawn(rx);
    // Changing the due time sends no notification. The interval must find the import.
    sqlx::query("UPDATE recognition_imports SET run_after=now() WHERE store_id=$1 AND id=$2")
        .bind(f.store)
        .bind(f.import)
        .execute(&f.pool)
        .await
        .unwrap();
    tokio::time::timeout(Duration::from_secs(10), async {
        while f.status().await["purge_status"] != "purged" {
            tokio::time::sleep(Duration::from_millis(25)).await;
        }
    })
    .await
    .unwrap();
    shutdown.send(true).unwrap();
    tokio::time::timeout(Duration::from_secs(2), worker)
        .await
        .unwrap()
        .unwrap();
    f.assert_ready(1).await;
}

#[sqlx::test(migrator = "taphoa_api::MIGRATOR")]
#[ignore = "requires DATABASE_URL"]
async fn archived_product_cannot_publish(pool: PgPool) {
    let f = Fixture::staged(pool, 384).await;
    f.enqueue().await;
    sqlx::query("UPDATE products SET archived=true WHERE store_id=$1 AND id=$2")
        .bind(f.store)
        .bind(f.product)
        .execute(&f.pool)
        .await
        .unwrap();
    assert!(f.fitter().process_next().await.unwrap());
    assert_eq!(f.bundle_count().await, 0);
    assert_eq!(f.epoch().await, None);
    assert_eq!(f.index_status().await, "pending");
    f.assert_cancelled().await;
}

#[sqlx::test(migrator = "taphoa_api::MIGRATOR")]
#[ignore = "requires DATABASE_URL"]
async fn product_deleted_during_fit_cannot_publish(pool: PgPool) {
    let f = Fixture::staged(pool, 384).await;
    f.enqueue().await;
    f.storage.block_get.store(1, Relaxed);
    let fitter = f.fitter();
    let processing = tokio::spawn(async move { fitter.process_next().await });
    tokio::time::timeout(Duration::from_secs(5), f.storage.reading.notified())
        .await
        .unwrap();
    sqlx::query("DELETE FROM products WHERE store_id=$1 AND id=$2")
        .bind(f.store)
        .bind(f.product)
        .execute(&f.pool)
        .await
        .unwrap();
    f.storage.resume.notify_one();
    assert!(processing.await.unwrap().unwrap());
    assert_eq!(f.status().await["product_id"], Value::Null);
    assert_eq!(f.bundle_count().await, 0);
    assert_eq!(f.epoch().await, None);
    f.assert_cancelled().await;
}

#[sqlx::test(migrator = "taphoa_api::MIGRATOR")]
#[ignore = "requires DATABASE_URL"]
async fn archived_or_deleted_product_cannot_verify_publication(pool: PgPool) {
    for action in [
        "UPDATE products SET archived=true WHERE store_id=$1 AND id=$2",
        "DELETE FROM products WHERE store_id=$1 AND id=$2",
    ] {
        let f = Fixture::staged(pool.clone(), 384).await;
        f.enqueue().await;
        seed_pending_publication(&f).await;
        sqlx::query(action)
            .bind(f.store)
            .bind(f.product)
            .execute(&f.pool)
            .await
            .unwrap();
        // The committed gallery is still behind the requested epoch.
        assert!(f.fitter().process_next().await.unwrap());
        assert_eq!(f.epoch().await, Some(1));
        f.assert_cancelled().await;
    }
}

#[sqlx::test(migrator = "taphoa_api::MIGRATOR")]
#[ignore = "requires DATABASE_URL"]
async fn calibration_and_replay_use_active_gallery_and_keep_its_serving_model(pool: PgPool) {
    let f = Fixture::staged(pool, 384).await;
    f.enqueue().await;
    let old = Uuid::new_v4();
    sqlx::query(
        "INSERT INTO products (id, store_id, price, request_hash, created_by)
         SELECT $1, store_id, price, request_hash, created_by FROM products
         WHERE store_id=$2 AND id=$3",
    )
    .bind(old)
    .bind(f.store)
    .bind(f.product)
    .execute(&f.pool)
    .await
    .unwrap();
    let bundle: i64 = sqlx::query_scalar(
        "INSERT INTO recognition_sku_bundles (store_id, product_id, model_key, accept_threshold)
         VALUES ($1,$2,$3,0.8) RETURNING id",
    )
    .bind(f.store)
    .bind(old)
    .bind(MODEL)
    .fetch_one(&f.pool)
    .await
    .unwrap();
    for (i, kind) in [(0i16, "real_medoid"), (1, "centroid")] {
        let mut vector = vec![0.0; f.dim];
        vector[i as usize] = 1.0;
        sqlx::query(
            "INSERT INTO recognition_sku_vectors (store_id,bundle_id,ordinal,kind,source_group,embedding)
             VALUES ($1,$2,$3,$4,0,$5)",
        )
        .bind(f.store)
        .bind(bundle)
        .bind(i)
        .bind(kind)
        .bind(Vector::from(vector))
        .execute(&f.pool)
        .await
        .unwrap();
    }
    sqlx::query(
        "INSERT INTO recognition_store_state (store_id,model_key,epoch,is_serving)
         VALUES ($1,$2,1,false), ($1,'another-model',3,true)",
    )
    .bind(f.store)
    .bind(MODEL)
    .execute(&f.pool)
    .await
    .unwrap();
    sqlx::query(
        "INSERT INTO recognition_gallery_changes (store_id,model_key,epoch,product_id,bundle_id)
         VALUES ($1,$2,1,$3,$4)",
    )
    .bind(f.store)
    .bind(MODEL)
    .bind(old)
    .bind(bundle)
    .execute(&f.pool)
    .await
    .unwrap();

    assert!(f.fitter().process_next().await.unwrap());
    assert_eq!(f.epoch().await, Some(2));
    assert_eq!(f.status().await["suggest_only"], true);
    let gallery = f
        .state
        .gallery_cache
        .load_and_verify_epoch(&f.pool, f.store, MODEL, 2)
        .await
        .unwrap();
    assert_eq!(gallery.bundles.len(), 2);
    let new = gallery
        .bundles
        .iter()
        .find(|bundle| bundle.product_id == f.product)
        .unwrap();
    assert!(new.suggest_only);
    let calibrated_threshold = 0.8 + 3.0 / 23.0 * (0.2 / 3.0_f32.sqrt() + 0.02);
    assert!((new.accept_threshold - calibrated_threshold).abs() < 1e-6);
    let serving: String = sqlx::query_scalar(
        "SELECT model_key FROM recognition_store_state WHERE store_id=$1 AND is_serving",
    )
    .bind(f.store)
    .fetch_one(&f.pool)
    .await
    .unwrap();
    assert_eq!(serving, "another-model");
    f.assert_purged("ready").await;
}
