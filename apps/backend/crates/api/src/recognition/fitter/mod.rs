//! Fit, calibrate and publish staged recognition imports.

mod calibration;
mod prototypes;
mod purge;

pub use purge::{purge_import_media, sweep_purges};

use self::calibration::legacy_prototypes;
use self::calibration::{calibrate, closest_probes};
use self::prototypes::{Fit, encode_training_cutout, normalize, select_prototypes, view_crops};
use self::prototypes::{FrameViews, Kind, Prototype};
use super::gallery_cache::{self, GalleryCache};
use crate::catalog::index_jobs::{WorkerConfig, compute_prototype, persist_prototype, retry_delay};
use crate::events::Event;
use crate::model_holder::ModelHolder;
use crate::storage::ObjectStore;
use crate::vector::embedding_column;
use crate::{AppState, events};
use anyhow::{Context, ensure};
use chrono::Utc;
use pgvector::Vector;
use serde_json::json;
use sqlx::postgres::{PgListener, PgPoolOptions};
use sqlx::{PgConnection, PgPool, Postgres, Transaction};
use std::sync::Arc;
use std::time::Duration;
use taphoa_recognition::wire::{FinetuneStoreRequest, FinetuneStoreResponse};
use taphoa_recognition::{Embedder, crop, profile};
use tokio::sync::{Semaphore, watch};
use tokio::task::JoinHandle;
use tokio::time::Instant;
use uuid::Uuid;

const MAX_ATTEMPTS: i32 = 5;

struct RemoteFit {
    epoch: Option<i64>,
    response: FinetuneStoreResponse,
}

#[derive(sqlx::FromRow)]
struct Claim {
    store_id: Uuid,
    id: Uuid,
    product_id: Option<Uuid>,
    frame_count: i16,
    lease_generation: i64,
    attempts: i32,
    published_model_key: Option<String>,
    published_epoch: Option<i64>,
}

pub struct Fitter {
    state: AppState,
    pool: PgPool,
    embedder: ModelHolder<dyn Embedder>,
    temp_storage: Arc<dyn ObjectStore>,
    inference_slots: Arc<Semaphore>,
    gallery_cache: Arc<GalleryCache>,
    global_threshold: f32,
    config: WorkerConfig,
}

impl Fitter {
    pub fn new(state: &AppState, config: WorkerConfig) -> Option<Self> {
        Some(Self {
            state: state.clone(),
            pool: state.postgres.clone()?,
            embedder: state.embedding_holder()?,
            temp_storage: state.temp_storage.clone()?,
            inference_slots: state.inference_slots.clone(),
            gallery_cache: state.gallery_cache.clone(),
            global_threshold: state.recognition.match_threshold,
            config,
        })
    }

    pub fn spawn(self, mut shutdown: watch::Receiver<bool>) -> JoinHandle<()> {
        tokio::spawn(async move {
            // LISTEN pins a connection for the worker's lifetime.
            let listen_pool = PgPoolOptions::new()
                .max_connections(1)
                .connect_lazy_with((*self.pool.connect_options()).clone());
            let mut listener = None;
            let mut next_sweep = Instant::now();
            while !*shutdown.borrow_and_update() && shutdown.has_changed().is_ok() {
                if listener.is_none() {
                    let connect = async {
                        let mut connected = PgListener::connect_with(&listen_pool).await?;
                        connected.listen("recognition_imports").await?;
                        Ok::<_, sqlx::Error>(connected)
                    };
                    match tokio::time::timeout(Duration::from_secs(1), connect).await {
                        Ok(Ok(connected)) => listener = Some(connected),
                        _ => tracing::warn!("recognition_imports LISTEN unavailable; polling"),
                    }
                }
                if Instant::now() >= next_sweep {
                    if let Err(error) =
                        sweep_purges(&self.pool, &*self.temp_storage, Utc::now()).await
                    {
                        crate::error::log_anyhow_error!(
                            warn,
                            &error,
                            "recognition purge sweep failed"
                        );
                    }
                    next_sweep = Instant::now() + self.config.poll_interval;
                }
                if *shutdown.borrow() {
                    break;
                }
                match self.process_next().await {
                    Ok(true) => continue,
                    Ok(false) => {}
                    Err(error) => {
                        crate::error::log_anyhow_error!(
                            warn,
                            &error,
                            "recognition fitter iteration failed"
                        );
                    }
                }
                tokio::select! {
                    () = tokio::time::sleep_until(next_sweep) => {}
                    _ = shutdown.changed() => {}
                    result = async {
                        match &mut listener {
                            Some(connected) => connected.recv().await,
                            None => std::future::pending().await,
                        }
                    } => {
                        if result.is_err() {
                            tracing::warn!("recognition_imports LISTEN disconnected; reconnecting");
                            listener = None;
                        }
                    }
                }
            }
        })
    }

    async fn claim(&self) -> anyhow::Result<Option<Claim>> {
        sqlx::query(
            "WITH stale AS (
                SELECT store_id, id FROM recognition_imports
                WHERE state='running' AND lease_until <= now() FOR UPDATE SKIP LOCKED
             )
             UPDATE recognition_imports i SET
                state=CASE WHEN published_model_key IS NOT NULL AND published_epoch IS NOT NULL
                           THEN 'published' ELSE 'queued' END,
                lease_until=NULL, run_after=now(), updated_at=now()
             FROM stale WHERE i.store_id=stale.store_id AND i.id=stale.id",
        )
        .execute(&self.pool)
        .await?;
        Ok(sqlx::query_as(
            "WITH due AS (
                SELECT store_id, id FROM recognition_imports
                WHERE run_after <= now()
                  AND (state='published' OR (state='queued' AND expires_at > now()))
                ORDER BY run_after, id LIMIT 1 FOR UPDATE SKIP LOCKED
             )
             UPDATE recognition_imports i SET state='running',
                 lease_generation=lease_generation+1, attempts=attempts+1,
                 lease_until=now()+make_interval(secs => $1), updated_at=now()
             FROM due WHERE i.store_id=due.store_id AND i.id=due.id
             RETURNING i.store_id,i.id,i.product_id,i.frame_count,i.lease_generation,i.attempts,
                       i.published_model_key,i.published_epoch",
        )
        .bind(self.config.stale_lease.as_secs_f64())
        .fetch_optional(&self.pool)
        .await?)
    }

    /// Recover stale leases and process at most one due import.
    pub async fn process_next(&self) -> anyhow::Result<bool> {
        let Some(claim) = self.claim().await? else {
            return Ok(false);
        };
        let (model_key, epoch) = if let (Some(model_key), Some(epoch)) =
            (&claim.published_model_key, claim.published_epoch)
        {
            (model_key.clone(), epoch)
        } else {
            match self.fit_and_publish(&claim).await {
                Ok(Some(publication)) => publication,
                Ok(None) => return Ok(true),
                Err(error) => {
                    crate::error::log_anyhow_error!(warn, &error, import_id=%claim.id, "recognition fitting failed");
                    if self
                        .schedule_retry(&claim, false, error.is::<profile::InsufficientViews>())
                        .await?
                    {
                        self.purge(&claim).await;
                    }
                    return Ok(true);
                }
            }
        };
        match self.verify_and_ready(&claim, &model_key, epoch).await {
            Ok(true) => self.purge(&claim).await,
            Ok(false) => {}
            Err(error) => {
                crate::error::log_anyhow_error!(warn, &error, import_id=%claim.id, "recognition pull or ready transaction failed");
                self.schedule_retry(&claim, true, false).await?;
            }
        }
        Ok(true)
    }

    async fn fit_and_publish(&self, claim: &Claim) -> anyhow::Result<Option<(String, i64)>> {
        if claim.product_id.is_none() {
            drop(self.begin_active_claim(claim).await?);
            return Ok(None);
        }
        ensure!(
            self.state.storage.is_some(),
            "catalog image storage is not configured"
        );
        let frames: Vec<(String, Vec<f32>)> = sqlx::query_as(
            "SELECT object_key,bbox FROM recognition_import_frames
             WHERE store_id=$1 AND import_id=$2 AND uploaded_at IS NOT NULL ORDER BY ordinal",
        )
        .bind(claim.store_id)
        .bind(claim.id)
        .fetch_all(&self.pool)
        .await?;
        ensure!(
            frames.len() == claim.frame_count as usize,
            "recognition import frames are missing"
        );

        let embedder = self.embedder.get().await?;
        let model_key = embedder.model().to_owned();
        let dim = embedder.dim();
        embedding_column(dim)?;
        let segmenter = self
            .state
            .model_point_segmenter()
            .await
            .map_err(|error| {
                anyhow::anyhow!("enrollment segmentation unavailable: {}", error.code)
            })?
            .context("enrollment segmentation is not configured")?;
        let mut candidates = Vec::with_capacity(frames.len());
        for (key, bbox) in frames {
            let bbox = <[f32; 4]>::try_from(bbox)
                .ok()
                .context("invalid import bbox")?;
            let bytes = self.temp_storage.get(&key).await?;
            let model = embedder.clone();
            let segmenter = segmenter.clone();
            let permit = self.inference_slots.clone().acquire_owned().await?;
            let view = tokio::task::spawn_blocking(move || -> anyhow::Result<_> {
                let _permit = permit;
                let Ok(image) = crop::decode_limited(&bytes) else {
                    return Ok(None);
                };
                let image = image.into_rgb8();
                let (width, height) = (image.width() as f32, image.height() as f32);
                let [x, y, w, h] = bbox;
                let bbox = [x * width, y * height, w * width, h * height];
                let Some(foreground) =
                    profile::segment_foreground(&*segmenter, &bytes, &image, bbox)?
                else {
                    return Ok(None);
                };
                let crops = view_crops(
                    &image,
                    &foreground.segment.mask,
                    foreground.segment.segment.bbox,
                );
                if crops.is_empty() {
                    return Ok(None);
                }
                let embeddings = model.embed_crops(&crops)?;
                ensure!(
                    embeddings.len() == crops.len(),
                    "missing import view embeddings"
                );
                ensure!(
                    embeddings.iter().all(|v| v.len() == dim),
                    "invalid import embedding dimensions"
                );
                let mut vectors = embeddings.into_iter();
                let mut primary = vectors.next().expect("one embedding per crop");
                normalize(&mut primary)?;
                Ok(Some((
                    FrameViews {
                        primary,
                        partials: vectors.collect(),
                    },
                    encode_training_cutout(&crops[0])?,
                    foreground.quality,
                )))
            })
            .await??;
            if let Some(view) = view {
                candidates.push(Some(view));
            }
        }
        let metrics: Vec<_> = candidates
            .iter()
            .flatten()
            .map(|(frame, _, quality)| profile::Candidate {
                embedding: &frame.primary,
                quality: *quality,
            })
            .collect();
        let selection = profile::select_distinct_angles(&metrics);
        tracing::debug!(?selection, "selected staged enrollment profile");
        let selection = selection.require_minimum()?;
        let mut views = Vec::with_capacity(selection.views.len());
        let mut samples = Vec::with_capacity(selection.views.len());
        for selected in selection.views {
            let (frame, cutout, _) = candidates[selected.index]
                .take()
                .expect("distinct source index");
            samples.push((cutout, frame.primary.clone()));
            views.push(frame);
        }
        let fit = select_prototypes(views)?;
        drop(embedder);

        let remote_fit = self.try_remote_fit(claim, &model_key, &fit, &samples).await;
        let epoch = self
            .publish(claim, &model_key, dim, fit, samples, remote_fit)
            .await?;
        Ok(epoch.map(|epoch| (model_key, epoch)))
    }

    async fn try_remote_fit(
        &self,
        claim: &Claim,
        model_key: &str,
        fit: &Fit,
        samples: &[(Vec<u8>, Vec<f32>)],
    ) -> Option<RemoteFit> {
        let remote = self.state.remote_models.as_ref()?;
        let product_id = claim.product_id?;
        let attempt = async {
            let gallery = self
                .gallery_cache
                .load_or_refresh(&self.pool, claim.store_id, model_key)
                .await?;
            let active = gallery.as_ref().map_or(&[][..], |g| g.bundles.as_slice());
            let mut conn = self.pool.acquire().await?;
            let legacy = legacy_prototypes(
                &mut conn,
                claim.store_id,
                model_key,
                product_id,
                fit.centroid(),
                active,
            )
            .await?;
            drop(conn);
            let negatives =
                closest_probes(active.iter().chain(&legacy), fit.centroid(), product_id)
                    .into_iter()
                    .map(|(_, probe)| probe.to_vec())
                    .collect();
            let response = remote
                .v2_finetune_store(&FinetuneStoreRequest {
                    model_key: model_key.to_owned(),
                    dim: fit.centroid().len(),
                    positives: samples.iter().map(|(_, vector)| vector.clone()).collect(),
                    negatives,
                    min_threshold: self.state.recognition.match_floor,
                })
                .await?;
            Ok::<_, anyhow::Error>(RemoteFit {
                epoch: gallery.as_ref().map(|g| g.epoch),
                response,
            })
        }
        .await;
        match attempt {
            Ok(fit) => Some(fit),
            Err(error) => {
                crate::error::log_anyhow_error!(warn, &error, import_id=%claim.id, "worker fine-tuning failed; using CPU fit");
                None
            }
        }
    }

    async fn publish(
        &self,
        claim: &Claim,
        model_key: &str,
        dim: usize,
        mut fit: Fit,
        samples: Vec<(Vec<u8>, Vec<f32>)>,
        remote_fit: Option<RemoteFit>,
    ) -> anyhow::Result<Option<i64>> {
        let Some(mut tx) = self.begin_active_claim(claim).await? else {
            return Ok(None);
        };
        let product_id = claim.product_id.context("active claim has no product")?;
        // Serialize store publication across model keys, including the first serving
        // model. Calibrate against the latest committed gallery under this lock.
        sqlx::query("SELECT id FROM stores WHERE id=$1 FOR NO KEY UPDATE")
            .bind(claim.store_id)
            .fetch_one(&mut *tx)
            .await?;
        let gallery =
            gallery_cache::load_current_gallery(&mut tx, claim.store_id, model_key).await?;
        ensure!(
            gallery.as_ref().is_none_or(|g| g.dim == 0 || g.dim == dim),
            "recognition fit dimension does not match active gallery"
        );
        let active = gallery.as_ref().map_or(&[][..], |g| g.bundles.as_slice());
        let legacy = legacy_prototypes(
            &mut tx,
            claim.store_id,
            model_key,
            product_id,
            fit.centroid(),
            active,
        )
        .await?;
        let remote = remote_fit.filter(|fit| fit.epoch == gallery.as_ref().map(|g| g.epoch));
        let (source, threshold) = match remote {
            Some(remote) => {
                fit.vectors.push(Prototype {
                    kind: Kind::MarginPrototype,
                    source_group: 0,
                    vector: remote.response.prototype,
                });
                let source = if remote.response.provider == "cuda" {
                    "worker_cuda"
                } else {
                    "worker_cpu"
                };
                (source, Some(remote.response.accept_threshold))
            }
            None => ("local_cpu", None),
        };
        let mut calibration = calibrate(
            &fit,
            active.iter().chain(&legacy),
            product_id,
            self.global_threshold,
        );
        if let Some(threshold) = threshold {
            calibration.suggest_only |=
                calibration.weakest_replay_margin < self.state.recognition.match_margin;
            let replay_floor = calibration.impostor_p95.map_or(0.0, |score| score + 0.02);
            calibration.accept_threshold = threshold
                .max(replay_floor)
                .clamp(self.state.recognition.match_floor, 1.0);
        }
        let recipe = json!({
            "version": 2,
            "fit_source": source,
            "positive_groups": fit.groups,
            "impostor_p95": calibration.impostor_p95,
            "negative_probes": calibration.probe_count,
        });
        let bundle_id: i64 = sqlx::query_scalar(
            "INSERT INTO recognition_sku_bundles
                 (store_id,product_id,model_key,source_import_id,fit_recipe,accept_threshold,suggest_only)
             VALUES ($1,$2,$3,$4,$5,$6,$7) RETURNING id",
        ).bind(claim.store_id).bind(product_id).bind(model_key).bind(claim.id)
            .bind(recipe).bind(calibration.accept_threshold).bind(calibration.suggest_only)
            .fetch_one(&mut *tx).await?;
        ensure!(fit.vectors.len() <= 8, "too many fitted prototype slots");
        for (ordinal, prototype) in fit.vectors.into_iter().enumerate() {
            ensure!(
                prototype.vector.len() == dim,
                "invalid fitted prototype dimension"
            );
            sqlx::query(
                "INSERT INTO recognition_sku_vectors (store_id,bundle_id,ordinal,kind,source_group,embedding)
                 VALUES ($1,$2,$3,$4,$5,$6)",
            ).bind(claim.store_id).bind(bundle_id).bind(ordinal as i16)
                .bind(prototype.kind.as_str()).bind(prototype.source_group)
                .bind(Vector::from(prototype.vector)).execute(&mut *tx).await?;
        }
        for (ordinal, (cutout, embedding)) in samples.into_iter().enumerate() {
            sqlx::query(
                "INSERT INTO recognition_import_samples (store_id,bundle_id,ordinal,cutout,embedding)
                 VALUES ($1,$2,$3,$4,$5)",
            )
            .bind(claim.store_id)
            .bind(bundle_id)
            .bind(ordinal as i16)
            .bind(cutout)
            .bind(Vector::from(embedding))
            .execute(&mut *tx)
            .await?;
        }
        let epoch: i64 = sqlx::query_scalar(
            "INSERT INTO recognition_store_state (store_id,model_key,epoch,is_serving)
             VALUES ($1,$2,1,NOT EXISTS (
                 SELECT 1 FROM recognition_store_state WHERE store_id=$1 AND is_serving
             ))
             ON CONFLICT (store_id,model_key) DO UPDATE
             SET epoch=recognition_store_state.epoch+1,
                 is_serving=recognition_store_state.is_serving OR EXCLUDED.is_serving,
                 updated_at=now()
             RETURNING epoch",
        )
        .bind(claim.store_id)
        .bind(model_key)
        .fetch_one(&mut *tx)
        .await?;
        sqlx::query(
            "INSERT INTO recognition_gallery_changes (store_id,model_key,epoch,product_id,bundle_id)
             VALUES ($1,$2,$3,$4,$5)",
        ).bind(claim.store_id).bind(model_key).bind(epoch).bind(product_id)
            .bind(bundle_id).execute(&mut *tx).await?;
        sqlx::query(
            "UPDATE recognition_imports SET state='published',published_model_key=$4,
                 published_epoch=$5,suggest_only=$6,error_code=NULL,updated_at=now()
             WHERE store_id=$1 AND id=$2 AND lease_generation=$3 AND state='running'",
        )
        .bind(claim.store_id)
        .bind(claim.id)
        .bind(claim.lease_generation)
        .bind(model_key)
        .bind(epoch)
        .bind(calibration.suggest_only)
        .execute(&mut *tx)
        .await?;
        tx.commit().await?;
        Ok(Some(epoch))
    }

    async fn verify_and_ready(
        &self,
        claim: &Claim,
        model_key: &str,
        epoch: i64,
    ) -> anyhow::Result<bool> {
        let gallery = self
            .gallery_cache
            .load_and_verify_epoch(&self.pool, claim.store_id, model_key, epoch)
            .await;
        let Some(mut tx) = self.begin_active_claim(claim).await? else {
            return Ok(false);
        };
        gallery?;
        let ready = sqlx::query(
            "UPDATE recognition_imports SET state='ready',lease_until=NULL,error_code=NULL,updated_at=now()
             WHERE store_id=$1 AND id=$2 AND lease_generation=$3
               AND state IN ('running','published') AND published_model_key=$4 AND published_epoch=$5
               AND product_id=$6",
        ).bind(claim.store_id).bind(claim.id).bind(claim.lease_generation).bind(model_key)
            .bind(epoch).bind(claim.product_id).execute(&mut *tx).await?.rows_affected();
        if ready == 0 {
            tx.rollback().await?;
            return Ok(false);
        }
        let count = self
            .persist_import_profile(&mut tx, claim, model_key)
            .await?;
        sqlx::query(
            "UPDATE products SET index_status='ready',updated_at=now() WHERE store_id=$1 AND id=$2",
        )
        .bind(claim.store_id)
        .bind(claim.product_id)
        .execute(&mut *tx)
        .await?;
        events::emit(
            &mut tx,
            Event {
                store_id: claim.store_id,
                actor: None,
                typ: "product.indexed",
                version: 1,
                data: json!({
                    "product_id": claim.product_id,
                    "index_status": "ready",
                    "reference_count": count,
                }),
                change: None,
            },
        )
        .await?;
        tx.commit().await?;
        Ok(true)
    }

    async fn persist_import_profile(
        &self,
        conn: &mut PgConnection,
        claim: &Claim,
        model_key: &str,
    ) -> anyhow::Result<i32> {
        let product_id = claim.product_id.context("active claim has no product")?;
        let samples: Vec<(i16, Vec<u8>, Vector)> = sqlx::query_as(
            "SELECT s.ordinal, s.cutout, s.embedding FROM recognition_import_samples s
             JOIN recognition_sku_bundles b ON b.store_id=s.store_id AND b.id=s.bundle_id
             WHERE b.store_id=$1 AND b.product_id=$2 AND b.model_key=$3 AND b.source_import_id=$4
             ORDER BY s.ordinal LIMIT $5",
        )
        .bind(claim.store_id)
        .bind(product_id)
        .bind(model_key)
        .bind(claim.id)
        .bind(profile::MAX_PROFILE_VIEWS as i64)
        .fetch_all(&mut *conn)
        .await?;
        let Some(prototype) =
            compute_prototype(samples.iter().map(|(_, _, embedding)| embedding.as_slice()))
        else {
            // An older import can be published without a retained sample set.
            return Ok(i32::from(claim.frame_count));
        };
        let reference_count = samples.len() as i32;
        let storage = self
            .state
            .storage
            .as_ref()
            .context("catalog image storage is not configured")?;
        let occupied: Vec<i16> =
            sqlx::query_scalar("SELECT position FROM product_images WHERE product_id=$1")
                .bind(product_id)
                .fetch_all(&mut *conn)
                .await?;
        // Preserve an explicitly supplied catalog cover. Only curated masked
        // cutouts are copied to durable storage; the staged originals are purged.
        let slots =
            (0..profile::MAX_PROFILE_VIEWS as i16).filter(|position| !occupied.contains(position));
        for ((ordinal, cutout, _), position) in samples.into_iter().zip(slots) {
            let key = format!(
                "enrollment-profiles/{}/{}/{ordinal}.png",
                claim.store_id, claim.id
            );
            let byte_size = cutout.len() as i64;
            storage.put(&key, "image/png", cutout).await?;
            let id: Uuid = sqlx::query_scalar(
                "INSERT INTO images (id,store_id,object_key,content_type,byte_size,purpose)
                 VALUES (gen_random_uuid(),$1,$2,'image/png',$3,'enrollment')
                 ON CONFLICT (object_key) DO UPDATE SET byte_size=EXCLUDED.byte_size RETURNING id",
            )
            .bind(claim.store_id)
            .bind(key)
            .bind(byte_size)
            .fetch_one(&mut *conn)
            .await?;
            sqlx::query(
                "INSERT INTO product_images (product_id,image_id,position) VALUES ($1,$2,$3)",
            )
            .bind(product_id)
            .bind(id)
            .bind(position)
            .execute(&mut *conn)
            .await?;
        }
        persist_prototype(
            conn,
            claim.store_id,
            product_id,
            model_key,
            &prototype,
            reference_count,
        )
        .await?;
        Ok(reference_count)
    }

    /// Return true when a permanently failed import needs a purge.
    async fn schedule_retry(
        &self,
        claim: &Claim,
        published: bool,
        permanent: bool,
    ) -> anyhow::Result<bool> {
        let delay = retry_delay(self.config.backoff_base, claim.attempts);
        if published || (!permanent && claim.attempts < MAX_ATTEMPTS) {
            sqlx::query(
                "UPDATE recognition_imports SET state=$4,error_code=$5,lease_until=NULL,
                     run_after=now()+make_interval(secs => $6),updated_at=now()
                 WHERE store_id=$1 AND id=$2 AND lease_generation=$3
                   AND state IN ('running','published')
                   AND (published_epoch IS NOT NULL) = $7",
            )
            .bind(claim.store_id)
            .bind(claim.id)
            .bind(claim.lease_generation)
            .bind(if published { "published" } else { "queued" })
            .bind(if published {
                "pull_verification_failed"
            } else {
                "fitting_failed"
            })
            .bind(delay.as_secs_f64())
            .bind(published)
            .execute(&self.pool)
            .await?;
            return Ok(false);
        }
        let Some(mut tx) = self.begin_active_claim(claim).await? else {
            return Ok(false);
        };
        let failed = sqlx::query(
            "UPDATE recognition_imports SET state='failed',error_code='fitting_failed',
                 lease_until=NULL,updated_at=now()
             WHERE store_id=$1 AND id=$2 AND lease_generation=$3
               AND state='running' AND published_epoch IS NULL",
        )
        .bind(claim.store_id)
        .bind(claim.id)
        .bind(claim.lease_generation)
        .execute(&mut *tx)
        .await?
        .rows_affected()
            == 1;
        if failed {
            sqlx::query("UPDATE products SET index_status='failed',updated_at=now() WHERE store_id=$1 AND id=$2")
                .bind(claim.store_id).bind(claim.product_id).execute(&mut *tx).await?;
            events::emit(&mut tx, Event {
                store_id: claim.store_id, actor: None, typ: "product.indexed", version: 1,
                data: json!({"product_id":claim.product_id,"index_status":"failed","reference_count":0}),
                change: None,
            }).await?;
        }
        tx.commit().await?;
        Ok(failed)
    }

    async fn begin_active_claim(
        &self,
        claim: &Claim,
    ) -> anyhow::Result<Option<Transaction<'static, Postgres>>> {
        let mut tx = self.pool.begin().await?;
        let Some(product_id) = claim_product(&mut tx, claim, false).await? else {
            tx.rollback().await?;
            return Ok(None);
        };
        // Product deletion clears the import's FK. Lock product then import,
        // and recheck ownership after either lock could have waited.
        let active = lock_active_product(&mut tx, claim.store_id, product_id).await?;
        let Some(locked_product_id) = claim_product(&mut tx, claim, true).await? else {
            tx.rollback().await?;
            return Ok(None);
        };
        if active && locked_product_id == product_id {
            return Ok(Some(tx));
        }
        sqlx::query(
            "UPDATE recognition_imports SET state='cancelled',lease_until=NULL,updated_at=now()
             WHERE store_id=$1 AND id=$2",
        )
        .bind(claim.store_id)
        .bind(claim.id)
        .execute(&mut *tx)
        .await?;
        tx.commit().await?;
        self.purge(claim).await;
        Ok(None)
    }

    async fn purge(&self, claim: &Claim) {
        if let Err(error) =
            purge_import_media(&self.pool, &*self.temp_storage, claim.store_id, claim.id).await
        {
            crate::error::log_anyhow_error!(warn, &error, import_id=%claim.id, "recognition import media purge failed");
        }
    }
}

async fn lock_active_product(
    conn: &mut PgConnection,
    store_id: Uuid,
    product_id: Option<Uuid>,
) -> Result<bool, sqlx::Error> {
    let Some(product_id) = product_id else {
        return Ok(false);
    };
    Ok(sqlx::query_scalar(
        "SELECT NOT archived FROM products WHERE store_id=$1 AND id=$2 FOR NO KEY UPDATE",
    )
    .bind(store_id)
    .bind(product_id)
    .fetch_optional(conn)
    .await?
    .unwrap_or(false))
}

async fn claim_product(
    conn: &mut PgConnection,
    claim: &Claim,
    lock: bool,
) -> Result<Option<Option<Uuid>>, sqlx::Error> {
    let query = if lock {
        "SELECT product_id FROM recognition_imports WHERE store_id=$1 AND id=$2 AND lease_generation=$3
         AND state IN ('running','published') AND (product_id=$4 OR product_id IS NULL) FOR UPDATE"
    } else {
        "SELECT product_id FROM recognition_imports WHERE store_id=$1 AND id=$2 AND lease_generation=$3
         AND state IN ('running','published') AND (product_id=$4 OR product_id IS NULL)"
    };
    sqlx::query_scalar(query)
        .bind(claim.store_id)
        .bind(claim.id)
        .bind(claim.lease_generation)
        .bind(claim.product_id)
        .fetch_optional(conn)
        .await
}

#[cfg(test)]
mod tests;
