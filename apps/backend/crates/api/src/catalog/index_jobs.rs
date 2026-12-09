//! Durable reference embedding jobs, with LISTEN wakeups and polling recovery.
use super::enroll::vector_text;
use crate::model_holder::{ModelHolder, ModelLease};
use crate::{
    AppState,
    events::{self, Event},
    recognition::service::CROP_PADDING,
    storage::{ObjectNotFound, ObjectStore},
};
use anyhow::{Context, ensure};
use serde_json::json;
use sqlx::{PgConnection, PgPool, postgres::PgListener};
use std::{sync::Arc, time::Duration};
use taphoa_recognition::{EmbedError, Embedder, crop, profile};
use tokio::{sync::watch, task::JoinHandle};
use uuid::Uuid;

const MAX_ATTEMPTS: i32 = 5;
const BACKOFF_CAP: Duration = Duration::from_secs(300);

/// Enqueue within the caller's transaction. Notifications become visible on commit.
/// Concurrent callers serialize on the product row and reuse an existing queued job.
pub async fn enqueue(
    conn: &mut PgConnection,
    store_id: Uuid,
    product_id: Uuid,
) -> Result<Uuid, sqlx::Error> {
    sqlx::query_scalar::<_, Uuid>(
        "UPDATE products SET index_status='pending' WHERE id=$1 AND store_id=$2 RETURNING id",
    )
    .bind(product_id)
    .bind(store_id)
    .fetch_one(&mut *conn)
    .await?;
    let existing = sqlx::query_scalar(
        "SELECT id FROM index_jobs WHERE store_id=$1 AND product_id=$2
           AND target_model IS NULL
           AND (status='queued' OR (status='running' AND cardinality(profile_image_ids)>0))
         ORDER BY created_at, id LIMIT 1",
    )
    .bind(store_id)
    .bind(product_id)
    .fetch_optional(&mut *conn)
    .await?;
    let id = match existing {
        Some(id) => id,
        None => {
            sqlx::query_scalar(
                "INSERT INTO index_jobs (store_id, product_id) VALUES ($1,$2) RETURNING id",
            )
            .bind(store_id)
            .bind(product_id)
            .fetch_one(&mut *conn)
            .await?
        }
    };
    sqlx::query("SELECT pg_notify('index_jobs', $1)")
        .bind(format!("{id}"))
        .execute(&mut *conn)
        .await?;
    Ok(id)
}

/// Queue products whose prototype is missing or stale in the active model. The
/// partial unique index lets multiple instances perform the same startup sweep.
/// A product whose latest same-model job failed is skipped until an image newer
/// than that failure exists, so unfixable products are not retried every deploy.
pub async fn enqueue_model_backfill(
    pool: &PgPool,
    model: &str,
    store_filter: Option<Uuid>,
) -> Result<u64, sqlx::Error> {
    let result = sqlx::query(
        "INSERT INTO index_jobs (store_id, product_id, target_model)
         SELECT p.store_id, p.id, $1 FROM products p
         WHERE NOT p.archived AND ($2::uuid IS NULL OR p.store_id=$2)
           AND EXISTS (SELECT 1 FROM product_images pi WHERE pi.product_id=p.id)
           AND NOT EXISTS (
                SELECT 1 FROM (
                    SELECT status, updated_at FROM index_jobs
                    WHERE product_id=p.id AND target_model=$1
                    ORDER BY created_at DESC, id DESC LIMIT 1
                ) last
                WHERE last.status='failed' AND NOT EXISTS (
                    SELECT 1 FROM product_images pi
                    WHERE pi.product_id=p.id AND pi.created_at>last.updated_at
                )
           )
           AND NOT EXISTS (
                SELECT 1 FROM product_prototypes pp
                WHERE pp.product_id=p.id AND pp.model=$1
                  AND COALESCE(pp.reference_image_ids, ARRAY(
                      SELECT pi.image_id FROM product_images pi WHERE pi.product_id=p.id
                        AND pi.created_at<=pp.updated_at ORDER BY pi.image_id
                  )) = ARRAY(
                      SELECT pi.image_id FROM product_images pi WHERE pi.product_id=p.id
                      ORDER BY pi.image_id
                  )
           )
         ON CONFLICT (product_id, target_model)
         WHERE target_model IS NOT NULL AND status IN ('queued', 'running')
         DO NOTHING",
    )
    .bind(model)
    .bind(store_filter)
    .execute(pool)
    .await?;
    Ok(result.rows_affected())
}

pub(super) async fn enqueue_profile(
    conn: &mut PgConnection,
    store_id: Uuid,
    product_id: Uuid,
    image_ids: &[Uuid],
) -> Result<Uuid, sqlx::Error> {
    let id = enqueue(conn, store_id, product_id).await?;
    sqlx::query("UPDATE index_jobs SET profile_image_ids=$2 WHERE id=$1")
        .bind(id)
        .bind(image_ids)
        .execute(conn)
        .await?;
    Ok(id)
}

#[derive(Debug, Clone)]
pub struct WorkerConfig {
    pub poll_interval: Duration,
    /// Retry delay is `min(backoff_base * 2^attempts, 5 minutes)`.
    pub backoff_base: Duration,
    pub stale_lease: Duration,
}

impl Default for WorkerConfig {
    fn default() -> Self {
        Self {
            poll_interval: Duration::from_secs(5),
            backoff_base: Duration::from_secs(1),
            stale_lease: Duration::from_secs(600),
        }
    }
}

/// Start only when Postgres, object storage and an embedder are configured.
pub fn spawn(
    pool: PgPool,
    embedder: impl Into<ModelHolder<dyn Embedder>>,
    storage: Arc<dyn ObjectStore>,
    inference_slots: Arc<tokio::sync::Semaphore>,
    mut shutdown: watch::Receiver<bool>,
    config: WorkerConfig,
    state: AppState,
) -> JoinHandle<()> {
    let embedder = embedder.into();
    tokio::spawn(async move {
        tokio::select! {
            biased;
            () = async {
                loop {
                    if *shutdown.borrow_and_update() || shutdown.changed().await.is_err() {
                        break;
                    }
                }
            } => {},
            () = worker_loop(pool, embedder, storage, inference_slots, config, state) => {},
        }
        // A cancelled claim remains running and is recovered after its lease expires.
        // Blocking inference retains its permit until it actually finishes.
        tracing::info!("index job worker stopped");
    })
}

async fn worker_loop(
    pool: PgPool,
    embedder: ModelHolder<dyn Embedder>,
    storage: Arc<dyn ObjectStore>,
    slots: Arc<tokio::sync::Semaphore>,
    config: WorkerConfig,
    state: AppState,
) {
    let mut backfill = state.embedding_model_id();
    let mut listener = None;
    loop {
        let poll_at = tokio::time::Instant::now() + config.poll_interval;
        // Subscribe before draining so commits between the drain and wait are buffered.
        if listener.is_none() {
            let connect = async {
                let mut listener = PgListener::connect_with(&pool).await?;
                listener.listen("index_jobs").await?;
                Ok::<_, sqlx::Error>(listener)
            };
            match tokio::time::timeout(Duration::from_secs(1), connect).await {
                Ok(Ok(connected)) => listener = Some(connected),
                _ => tracing::warn!("index_jobs LISTEN unavailable; polling until reconnect"),
            }
        }
        if let Some(model) = backfill {
            match enqueue_model_backfill(&pool, model, None).await {
                Ok(queued) => {
                    tracing::info!(
                        model,
                        queued,
                        "checked reference embeddings for active model"
                    );
                    backfill = None;
                }
                Err(error) => tracing::warn!(%error, model, "failed to enqueue model backfill"),
            }
        }
        loop {
            match process_next(
                &pool,
                embedder.clone(),
                storage.clone(),
                slots.clone(),
                &config,
                &state,
            )
            .await
            {
                Ok(true) => continue,
                Ok(false) => break,
                Err(error) => {
                    crate::error::log_anyhow_error!(warn, &error, "index job iteration failed");
                    // Do not spin on database errors even with a busy notification stream.
                    tokio::time::sleep(Duration::from_millis(200)).await;
                    break;
                }
            }
        }
        if let Some(connected) = listener.as_mut() {
            if matches!(
                tokio::time::timeout_at(poll_at, connected.recv()).await,
                Ok(Err(_))
            ) {
                tracing::warn!("index_jobs LISTEN failed; reconnecting");
                listener = None;
            }
        } else {
            tokio::time::sleep_until(poll_at).await;
        }
    }
}

#[derive(sqlx::FromRow)]
struct ClaimedJob {
    id: Uuid,
    store_id: Uuid,
    product_id: Uuid,
    attempts: i32,
    failure_attempts: i32,
    profile_image_ids: Vec<Uuid>,
    target_model: Option<String>,
}

/// Recover expired leases and process at most one due job. `false` means no work.
/// Processing errors are persisted as retries; database errors propagate to the caller.
pub async fn process_next(
    pool: &PgPool,
    embedder: impl Into<ModelHolder<dyn Embedder>>,
    storage: Arc<dyn ObjectStore>,
    inference_slots: Arc<tokio::sync::Semaphore>,
    config: &WorkerConfig,
    state: &AppState,
) -> anyhow::Result<bool> {
    process_next_inner(
        pool,
        embedder,
        storage,
        inference_slots,
        config,
        state,
        None,
    )
    .await
}

/// Process one due job for a store, isolating integration tests from queued jobs
/// created by other suites that share the test database.
pub async fn process_next_for_store(
    pool: &PgPool,
    embedder: impl Into<ModelHolder<dyn Embedder>>,
    storage: Arc<dyn ObjectStore>,
    inference_slots: Arc<tokio::sync::Semaphore>,
    config: &WorkerConfig,
    state: &AppState,
    store_id: Uuid,
) -> anyhow::Result<bool> {
    process_next_inner(
        pool,
        embedder,
        storage,
        inference_slots,
        config,
        state,
        Some(store_id),
    )
    .await
}

async fn process_next_inner(
    pool: &PgPool,
    embedder: impl Into<ModelHolder<dyn Embedder>>,
    storage: Arc<dyn ObjectStore>,
    inference_slots: Arc<tokio::sync::Semaphore>,
    config: &WorkerConfig,
    state: &AppState,
    store_filter: Option<Uuid>,
) -> anyhow::Result<bool> {
    let embedder = embedder.into();
    sqlx::query(
        "UPDATE index_jobs SET status='queued', run_after=now(), updated_at=now()
         WHERE id IN (SELECT id FROM index_jobs WHERE status='running'
             AND updated_at < now() - make_interval(secs => $1)
             AND ($2::uuid IS NULL OR store_id=$2) FOR UPDATE SKIP LOCKED)",
    )
    .bind(config.stale_lease.as_secs_f64())
    .bind(store_filter)
    .execute(pool)
    .await?;
    let job: Option<ClaimedJob> = sqlx::query_as(
        "UPDATE index_jobs SET status='running', attempts=attempts+1, updated_at=now()
         WHERE id=(SELECT j.id FROM index_jobs j WHERE j.status='queued' AND j.run_after<=now()
             AND ($1::uuid IS NULL OR j.store_id=$1)
             AND (j.target_model IS NULL OR j.target_model=$2)
             AND NOT EXISTS (SELECT 1 FROM recognition_imports i
                 WHERE i.store_id=j.store_id AND i.product_id=j.product_id
                   AND (i.state IN ('queued','running')
                     OR (i.state='published' AND j.target_model IS NULL)))
             ORDER BY j.run_after, j.created_at, j.id FOR UPDATE SKIP LOCKED LIMIT 1)
         RETURNING id, store_id, product_id, attempts, failure_attempts, profile_image_ids, target_model",
    )
    .bind(store_filter)
    .bind(state.embedding_model_id())
    .fetch_optional(pool)
    .await?;
    let Some(job) = job else { return Ok(false) };
    use tracing::Instrument;
    let span = crate::telemetry::job_span("index_job", i64::from(job.attempts));
    let mut outcome = crate::telemetry::Outcome::new(&span, "taphoa.job.outcome");
    async {
        let result = run_job(pool, embedder, storage, inference_slots, &job, state).await;
        outcome.finish(result.is_ok());
        if let Err(error) = result {
            crate::error::log_anyhow_error!(
                warn,
                &error,
                job_id = %job.id,
                attempts = job.attempts,
                "index job failed"
            );
            let unavailable = model_unavailable(&error);
            schedule_retry(
                pool,
                &job,
                format!("{error:#}"),
                unavailable,
                error.is::<profile::InsufficientViews>() || error.is::<ObjectNotFound>(),
                config,
            )
            .await?;
        }
        Ok::<_, anyhow::Error>(())
    }
    .instrument(span)
    .await?;

    Ok(true)
}

#[derive(Debug, PartialEq, sqlx::FromRow)]
struct ProductImage {
    image_id: Uuid,
    object_key: String,
    cutout_object_key: Option<String>,
    cutout_image_id: Option<Uuid>,
    bbox: Option<Vec<f32>>,
}

async fn references(
    conn: &mut PgConnection,
    job: &ClaimedJob,
) -> Result<Vec<ProductImage>, sqlx::Error> {
    sqlx::query_as(
        "SELECT pi.image_id, i.object_key, ci.object_key AS cutout_object_key, pi.cutout_image_id, pi.bbox
         FROM product_images pi JOIN images i ON i.id=pi.image_id AND i.store_id=$2
         LEFT JOIN images ci ON ci.id=pi.cutout_image_id AND ci.store_id=$2
         WHERE pi.product_id=$1 ORDER BY pi.position, pi.image_id",
    )
    .bind(job.product_id)
    .bind(job.store_id)
    .fetch_all(conn)
    .await
}

#[derive(Clone)]
struct Embedding {
    image_id: Uuid,
    kind: &'static str,
    vector: Vec<f32>,
}

async fn curate_profile(
    images: &[ProductImage],
    cohort: &[Uuid],
    embedder: &ModelLease<dyn Embedder>,
    storage: &Arc<dyn ObjectStore>,
    slots: &Arc<tokio::sync::Semaphore>,
    state: &AppState,
) -> anyhow::Result<Vec<Embedding>> {
    let segmenter = state
        .model_point_segmenter()
        .await
        .map_err(|error| crate::model_holder::ModelUnavailable(error.code.to_string()))?
        .context("enrollment segmentation is not configured")?;
    let mut candidates = Vec::new();
    for image in images
        .iter()
        .filter(|image| cohort.contains(&image.image_id))
    {
        let (Some(bbox), Some(cutout_key)) = (&image.bbox, &image.cutout_object_key) else {
            continue;
        };
        let bbox = <[f32; 4]>::try_from(bbox.as_slice()).context("invalid reference bbox")?;
        let bytes = storage.get(&image.object_key).await?;
        let segmenter = segmenter.clone();
        let permit = slots.clone().acquire_owned().await?;
        let quality = tokio::task::spawn_blocking(move || {
            let _permit = permit;
            let Ok(image) = crop::decode_limited(&bytes) else {
                return Ok(None);
            };
            profile::segment_foreground(&*segmenter, &bytes, &image.into_rgb8(), bbox)
                .map(|foreground| foreground.map(|f| f.quality))
        })
        .await??;
        let Some(quality) = quality else {
            continue;
        };
        // Use the uploaded segmentation cutout, which is also the duplicate-check input.
        let vector = match embed_image(
            embedder.clone(),
            slots.clone(),
            storage.get(cutout_key).await?,
            None,
        )
        .await
        {
            Ok(vector) => vector,
            Err(error)
                if matches!(
                    error.downcast_ref::<EmbedError>(),
                    Some(EmbedError::InvalidImage(_))
                ) =>
            {
                continue;
            }
            Err(error) => return Err(error),
        };
        let embedding = Embedding {
            image_id: image.image_id,
            kind: "cutout",
            vector,
        };
        candidates.push((embedding, quality));
    }
    let metrics: Vec<_> = candidates
        .iter()
        .map(|(embedding, quality)| profile::Candidate {
            embedding: &embedding.vector,
            quality: *quality,
        })
        .collect();
    let selection = profile::select_distinct_angles(&metrics);
    tracing::debug!(?selection, "selected enrollment profile");
    Ok(selection
        .require_minimum()?
        .views
        .iter()
        .map(|view| candidates[view.index].0.clone())
        .collect())
}

async fn persist_curated_images(
    conn: &mut PgConnection,
    job: &ClaimedJob,
    images: &[ProductImage],
    curated: &[Embedding],
) -> anyhow::Result<()> {
    // The product lock keeps image edits out until publication. Reinsert the original
    // cohort in quality order while preserving slots belonging to later manual edits.
    sqlx::query("DELETE FROM product_images WHERE product_id=$1 AND image_id=ANY($2)")
        .bind(job.product_id)
        .bind(&job.profile_image_ids)
        .execute(&mut *conn)
        .await?;
    let taken: Vec<i16> =
        sqlx::query_scalar("SELECT position FROM product_images WHERE product_id=$1")
            .bind(job.product_id)
            .fetch_all(&mut *conn)
            .await?;
    let slots = (0..super::model::MAX_IMAGES as i16).filter(|position| !taken.contains(position));
    for (kept, position) in curated.iter().zip(slots) {
        let image = images
            .iter()
            .find(|image| image.image_id == kept.image_id)
            .context("selected image missing from reference snapshot")?;
        sqlx::query(
            "INSERT INTO product_images (product_id,image_id,position,cutout_image_id,bbox)
             VALUES ($1,$2,$3,$4,$5)",
        )
        .bind(job.product_id)
        .bind(image.image_id)
        .bind(position)
        .bind(image.cutout_image_id)
        .bind(&image.bbox)
        .execute(&mut *conn)
        .await?;
    }
    Ok(())
}

/// Serialize with enqueue, then fence workers whose lease was reclaimed.
/// The event helper takes the store lock after product writes, as catalog handlers do.
async fn lock_claim(conn: &mut PgConnection, job: &ClaimedJob) -> Result<bool, sqlx::Error> {
    sqlx::query("SELECT id FROM products WHERE id=$1 AND store_id=$2 FOR NO KEY UPDATE")
        .bind(job.product_id)
        .bind(job.store_id)
        .fetch_optional(&mut *conn)
        .await?;
    Ok(sqlx::query_scalar::<_, Uuid>(
        "SELECT id FROM index_jobs WHERE id=$1 AND status='running' AND attempts=$2 FOR UPDATE",
    )
    .bind(job.id)
    .bind(job.attempts)
    .fetch_optional(conn)
    .await?
    .is_some())
}

async fn run_job(
    pool: &PgPool,
    embedder: ModelHolder<dyn Embedder>,
    storage: Arc<dyn ObjectStore>,
    slots: Arc<tokio::sync::Semaphore>,
    job: &ClaimedJob,
    state: &AppState,
) -> anyhow::Result<()> {
    let images = references(&mut *pool.acquire().await?, job).await?;
    let embedder = embedder.get().await?;
    let model = embedder.model().to_owned();
    ensure!(
        job.target_model
            .as_ref()
            .is_none_or(|target| *target == model),
        "index job requested a different embedder"
    );

    let curated = if job.profile_image_ids.is_empty() {
        Vec::new()
    } else {
        match curate_profile(
            &images,
            &job.profile_image_ids,
            &embedder,
            &storage,
            &slots,
            state,
        )
        .await
        {
            Ok(curated) => curated,
            Err(error) if error.is::<profile::InsufficientViews>() => {
                tracing::warn!(
                    job_id = %job.id,
                    product_id = %job.product_id,
                    %error,
                    "profile curation found insufficient distinct views; falling back to submitted references"
                );
                Vec::new()
            }
            Err(error) => return Err(error),
        }
    };
    let mut embeddings = Vec::with_capacity(images.len() * 2);
    for image in images.iter().filter(|image| {
        curated.is_empty()
            || !job.profile_image_ids.contains(&image.image_id)
            || curated.iter().any(|kept| kept.image_id == image.image_id)
    }) {
        let bbox = image
            .bbox
            .as_deref()
            .map(<[f32; 4]>::try_from)
            .transpose()
            .context("invalid reference bbox")?;
        let bytes = storage.get(&image.object_key).await?;
        embeddings.push(Embedding {
            image_id: image.image_id,
            kind: "crop",
            vector: embed_image(embedder.clone(), slots.clone(), bytes, bbox).await?,
        });
        if let Some(kept) = curated.iter().find(|kept| kept.image_id == image.image_id) {
            embeddings.push(Embedding {
                image_id: kept.image_id,
                kind: kept.kind,
                vector: kept.vector.clone(),
            });
        } else if let Some(key) = &image.cutout_object_key {
            embeddings.push(Embedding {
                // Both views belong to the reference, distinguished by kind.
                image_id: image.image_id,
                kind: "cutout",
                vector: embed_image(
                    embedder.clone(),
                    slots.clone(),
                    storage.get(key).await?,
                    None,
                )
                .await?,
            });
        }
    }
    let prototype_views = if curated.is_empty() {
        &embeddings
    } else {
        &curated
    };
    let prototype = compute_prototype(
        prototype_views
            .iter()
            .map(|embedding| embedding.vector.as_slice()),
    );
    let reference_count = if curated.is_empty() {
        embeddings
            .iter()
            .filter(|embedding| embedding.kind == "crop")
            .count() as i32
    } else {
        curated.len() as i32
    };
    let mut tx = pool.begin().await?;
    if !lock_claim(&mut tx, job).await? {
        return Ok(());
    }
    // Enqueue uses the same product lock. If references changed during inference,
    // retry from a fresh snapshot instead of publishing stale embeddings as ready.
    ensure!(
        references(&mut tx, job).await? == images,
        "references changed during indexing"
    );
    if job.target_model.is_some() {
        // A profile job may have published after the startup sweep queued this backfill.
        let is_current: bool = sqlx::query_scalar(
            "SELECT EXISTS (SELECT 1 FROM product_prototypes pp
             WHERE pp.product_id=$1 AND pp.model=$2
               AND pp.reference_image_ids = ARRAY(
                   SELECT pi.image_id FROM product_images pi WHERE pi.product_id=$1 ORDER BY pi.image_id
               ))",
        )
        .bind(job.product_id)
        .bind(&model)
        .fetch_one(&mut *tx)
        .await?;
        if is_current {
            finish_job(&mut tx, job.id).await?;
            tx.commit().await?;
            return Ok(());
        }
    }
    if !curated.is_empty() {
        persist_curated_images(&mut tx, job, &images, &curated).await?;
    }
    let column = crate::vector::embedding_column(embedder.dim())?;
    let insert_embedding_sql = format!(
        "INSERT INTO product_embeddings (store_id, product_id, image_id, model, kind, {column})
         VALUES ($1,$2,$3,$4,$5,$6::vector)
         ON CONFLICT (store_id, product_id, image_id, model, kind)
         DO UPDATE SET {column}=EXCLUDED.{column}"
    );
    for embedding in &embeddings {
        sqlx::query(sqlx::AssertSqlSafe(insert_embedding_sql.as_str()))
            .bind(job.store_id)
            .bind(job.product_id)
            .bind(embedding.image_id)
            .bind(&model)
            .bind(embedding.kind)
            .bind(vector_text(&embedding.vector))
            .execute(&mut *tx)
            .await?;
    }
    sqlx::query(
        "DELETE FROM product_embeddings e WHERE e.product_id=$1 AND e.store_id=$2
         AND NOT EXISTS (SELECT 1 FROM product_images pi WHERE pi.product_id=e.product_id
             AND pi.image_id=e.image_id AND (e.kind='crop' OR pi.cutout_image_id IS NOT NULL))",
    )
    .bind(job.product_id)
    .bind(job.store_id)
    .execute(&mut *tx)
    .await?;
    if let Some(prototype) = prototype {
        persist_prototype(
            &mut tx,
            job.store_id,
            job.product_id,
            &model,
            &prototype,
            reference_count,
        )
        .await?;
    } else {
        sqlx::query(
            "DELETE FROM product_prototypes WHERE store_id=$1 AND product_id=$2 AND model=$3",
        )
        .bind(job.store_id)
        .bind(job.product_id)
        .bind(&model)
        .execute(&mut *tx)
        .await?;
    }
    sqlx::query(
        "UPDATE products SET index_status='ready', updated_at=now() WHERE id=$1 AND store_id=$2",
    )
    .bind(job.product_id)
    .bind(job.store_id)
    .execute(&mut *tx)
    .await?;
    finish_job(&mut tx, job.id).await?;
    emit_indexed(&mut tx, job, "ready", reference_count).await?;
    tx.commit().await?;
    Ok(())
}

async fn finish_job(conn: &mut PgConnection, job_id: Uuid) -> Result<(), sqlx::Error> {
    sqlx::query(
        "UPDATE index_jobs SET status='done', last_error=NULL, updated_at=now() WHERE id=$1",
    )
    .bind(job_id)
    .execute(conn)
    .await?;
    Ok(())
}

async fn schedule_retry(
    pool: &PgPool,
    job: &ClaimedJob,
    error: String,
    unavailable: bool,
    permanent: bool,
    config: &WorkerConfig,
) -> anyhow::Result<()> {
    let mut tx = pool.begin().await?;
    if !lock_claim(&mut tx, job).await? {
        return Ok(());
    }
    let failures = job.failure_attempts + i32::from(!unavailable);
    sqlx::query("UPDATE index_jobs SET failure_attempts=$2 WHERE id=$1")
        .bind(job.id)
        .bind(failures)
        .execute(&mut *tx)
        .await?;
    if permanent || failures >= MAX_ATTEMPTS {
        sqlx::query(
            "UPDATE index_jobs SET status='failed', last_error=$2, updated_at=now() WHERE id=$1",
        )
        .bind(job.id)
        .bind(&error)
        .execute(&mut *tx)
        .await?;
        sqlx::query("UPDATE products SET index_status='failed', updated_at=now() WHERE id=$1 AND store_id=$2 AND ($3::text IS NULL OR index_status<>'ready')")
            .bind(job.product_id).bind(job.store_id).bind(&job.target_model).execute(&mut *tx).await?;
        let count: i64 = if job.profile_image_ids.is_empty() {
            sqlx::query_scalar("SELECT count(*) FROM product_images WHERE product_id=$1")
                .bind(job.product_id)
                .fetch_one(&mut *tx)
                .await?
        } else {
            0
        };
        emit_indexed(&mut tx, job, "failed", count as i32).await?;
    } else {
        let delay = retry_delay(config.backoff_base, job.attempts);
        sqlx::query(
            "UPDATE index_jobs SET status='queued', last_error=$2,
             run_after=now()+make_interval(secs => $3), updated_at=now() WHERE id=$1",
        )
        .bind(job.id)
        .bind(&error)
        .bind(delay.as_secs_f64())
        .execute(&mut *tx)
        .await?;
    }
    tx.commit().await?;
    Ok(())
}

async fn emit_indexed(
    conn: &mut PgConnection,
    job: &ClaimedJob,
    status: &str,
    count: i32,
) -> Result<(), sqlx::Error> {
    events::emit(conn, Event {
        store_id: job.store_id, actor: None, typ: "product.indexed", version: 1,
        data: json!({"product_id":job.product_id,"index_status":status,"reference_count":count}),
        change: None,
    }).await?;
    Ok(())
}

async fn embed_image(
    embedder: ModelLease<dyn Embedder>,
    slots: Arc<tokio::sync::Semaphore>,
    bytes: Vec<u8>,
    bbox: Option<[f32; 4]>,
) -> anyhow::Result<Vec<f32>> {
    let permit = slots.acquire_owned().await?;
    tokio::task::spawn_blocking(move || {
        let _permit = permit;
        let decoded = crop::decode_limited(&bytes).map_err(EmbedError::InvalidImage)?;
        let cropped;
        let input = if let Some(bbox) = bbox {
            let image = crop::crop_with_padding(&decoded.into_rgb8(), bbox, CROP_PADDING)
                .context("empty bbox crop")?;
            let mut png = std::io::Cursor::new(Vec::new());
            image.write_to(&mut png, image::ImageFormat::Png)?;
            cropped = png.into_inner();
            &cropped
        } else {
            // Preserve whole-image legacy enrollment and stored cutout bytes.
            &bytes
        };
        let vector = embedder.embed(input)?;
        ensure!(
            crate::vector::embedding_column(vector.len()).is_ok() && vector.len() == embedder.dim(),
            "invalid embedding dimension"
        );
        ensure!(vector.iter().all(|v| v.is_finite()), "non-finite embedding");
        Ok(vector)
    })
    .await?
}

pub(crate) fn compute_prototype<'a>(
    vectors: impl IntoIterator<Item = &'a [f32]>,
) -> Option<Vec<f32>> {
    let mut vectors = vectors.into_iter();
    let first = vectors.next()?;
    let mut mean: Vec<f64> = first.iter().map(|&value| f64::from(value)).collect();
    let mut count = 1;
    for vector in vectors {
        if vector.len() != mean.len() {
            return None;
        }
        for (sum, value) in mean.iter_mut().zip(vector) {
            *sum += f64::from(*value);
        }
        count += 1;
    }
    let mut mean: Vec<f32> = mean
        .iter()
        .map(|sum| (sum / f64::from(count)) as f32)
        .collect();
    crop::l2_normalize(&mut mean);
    Some(mean)
}

pub(crate) async fn persist_prototype(
    conn: &mut PgConnection,
    store_id: Uuid,
    product_id: Uuid,
    model: &str,
    prototype: &[f32],
    reference_count: i32,
) -> anyhow::Result<()> {
    let column = crate::vector::embedding_column(prototype.len())?;
    sqlx::query(sqlx::AssertSqlSafe(format!(
        "INSERT INTO product_prototypes (store_id,product_id,model,{column},reference_count,reference_image_ids)
         VALUES ($1,$2,$3,$4::vector,$5,ARRAY(
             SELECT image_id FROM product_images WHERE product_id=$2 ORDER BY image_id
         )) ON CONFLICT (product_id,model)
         DO UPDATE SET {column}=EXCLUDED.{column}, reference_count=EXCLUDED.reference_count,
                       reference_image_ids=EXCLUDED.reference_image_ids, updated_at=now()"
    )))
    .bind(store_id)
    .bind(product_id)
    .bind(model)
    .bind(vector_text(prototype))
    .bind(reference_count)
    .execute(conn)
    .await?;
    Ok(())
}

/// The claim count remains monotonic for stale-worker fencing and backoff;
/// only real failures consume failure_attempts.
fn model_unavailable(error: &anyhow::Error) -> bool {
    error.chain().any(|cause| {
        cause.is::<crate::model_holder::ModelUnavailable>()
                || matches!(cause.downcast_ref::<taphoa_recognition::EmbedError>(), Some(taphoa_recognition::EmbedError::Remote(e)) if e.status == 503)
            || cause
                .downcast_ref::<taphoa_recognition::wire::RemoteError>()
                .is_some_and(|e| e.status == 503)
    })
}
pub(crate) fn retry_delay(base: Duration, attempts: i32) -> Duration {
    base.saturating_mul(1u32 << attempts.clamp(0, 31))
        .min(BACKOFF_CAP)
}
#[cfg(test)]
mod retry_tests {
    use super::*;
    #[test]
    fn availability_errors_are_distinct_from_permanent_job_failures() {
        let load = anyhow::Error::new(crate::model_holder::ModelUnavailable(
            "cold load failed or timed out".into(),
        ))
        .context("indexing");
        assert!(model_unavailable(&load));
        let remote =
            taphoa_recognition::EmbedError::Remote(taphoa_recognition::wire::RemoteError {
                status: 503,
                message: "no fallback".into(),
            });
        assert!(model_unavailable(&remote.into()));
        for error in [
            anyhow::anyhow!("storage failed"),
            taphoa_recognition::EmbedError::InvalidImage("bad PNG".into()).into(),
            taphoa_recognition::EmbedError::Inference("bad output".into()).into(),
        ] {
            assert!(!model_unavailable(&error));
        }
    }
    #[test]
    fn availability_backoff_never_spins_or_overflows() {
        assert_eq!(
            retry_delay(Duration::from_secs(1), 1),
            Duration::from_secs(2)
        );
        for attempts in [9, 32, i32::MAX] {
            assert_eq!(retry_delay(Duration::from_secs(1), attempts), BACKOFF_CAP);
        }
    }
}
