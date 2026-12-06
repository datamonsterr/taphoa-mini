//! Fit, calibrate and publish staged recognition imports.
use super::{
    gallery_cache::{self, CachedBundle, GalleryCache, dot},
    service::CROP_PADDING,
};
use crate::{
    AppState,
    catalog::index_jobs::{WorkerConfig, compute_prototype, persist_prototype, retry_delay},
    events::{self, Event},
    model_holder::ModelHolder,
    storage::ObjectStore,
    vector::embedding_column,
};
use anyhow::{Context, ensure};
use chrono::{DateTime, Utc};
use image::{GrayImage, ImageFormat, RgbImage, imageops::FilterType};
use pgvector::Vector;
use serde_json::json;
use sqlx::{
    PgConnection, PgPool, Postgres, Transaction,
    postgres::{PgListener, PgPoolOptions},
};
use std::{collections::HashSet, io::Cursor, sync::Arc, time::Duration};
use taphoa_recognition::{
    Embedder, crop, profile,
    wire::{FinetuneStoreRequest, FinetuneStoreResponse},
};
use tokio::{
    sync::{Semaphore, watch},
    task::JoinHandle,
    time::Instant,
};
use uuid::Uuid;

const DUPLICATE_COSINE: f32 = 0.95;
const MAX_ATTEMPTS: i32 = 5;
const TRAINING_CUTOUT_MAX_SIDE: u32 = 512;

#[derive(Debug, PartialEq, Eq)]
enum Kind {
    RealMedoid,
    Centroid,
    PartialMedoid,
    MarginPrototype,
}

impl Kind {
    fn as_str(&self) -> &'static str {
        match self {
            Self::RealMedoid => "real_medoid",
            Self::Centroid => "centroid",
            Self::PartialMedoid => "partial_medoid",
            Self::MarginPrototype => "margin_prototype",
        }
    }
}

struct Prototype {
    kind: Kind,
    source_group: i16,
    vector: Vec<f32>,
}

struct FrameViews {
    primary: Vec<f32>,
    partials: Vec<Vec<f32>>,
}

struct Fit {
    groups: usize,
    vectors: Vec<Prototype>,
}

impl Fit {
    fn centroid(&self) -> &[f32] {
        &self
            .vectors
            .iter()
            .find(|p| p.kind == Kind::Centroid)
            .expect("a fit has a centroid")
            .vector
    }
}

struct Calibration {
    accept_threshold: f32,
    suggest_only: bool,
    impostor_p95: Option<f32>,
    probe_count: usize,
    weakest_replay_margin: f32,
}

fn view_crops(image: &RgbImage, mask: &GrayImage, bbox: [f32; 4]) -> Vec<RgbImage> {
    let [x, y, w, h] = bbox;
    if w < 2.0 || h < 2.0 {
        return Vec::new();
    }
    let Some(primary) = crop::cutout(image, mask, bbox, CROP_PADDING)
        .filter(|view| view.width() >= 2 && view.height() >= 2)
    else {
        return Vec::new();
    };

    let mut views = vec![primary];
    // Hide opposite edges while preserving the middle of the packaging in both views.
    if w * 0.6 >= 2.0 {
        let primary_width = views[0].width();
        views.extend(
            [[x, y, w * 0.6, h], [x + w * 0.4, y, w * 0.6, h]]
                .into_iter()
                .filter_map(|partial| crop::cutout(image, mask, partial, 0.0))
                .filter(|view| view.width() >= 2 && view.height() >= 2)
                .filter(|view| view.width() < primary_width),
        );
    }
    views
}

fn encode_training_cutout(image: &RgbImage) -> image::ImageResult<Vec<u8>> {
    let resized;
    let image = if image.width().max(image.height()) > TRAINING_CUTOUT_MAX_SIDE {
        let (width, height) = crop::fit_dimensions(image, TRAINING_CUTOUT_MAX_SIDE);
        resized = image::imageops::resize(image, width, height, FilterType::Triangle);
        &resized
    } else {
        image
    };
    let mut png = Cursor::new(Vec::new());
    image.write_to(&mut png, ImageFormat::Png)?;
    Ok(png.into_inner())
}

fn normalize(vector: &mut [f32]) -> anyhow::Result<()> {
    let norm = vector
        .iter()
        .map(|&value| f64::from(value).powi(2))
        .sum::<f64>()
        .sqrt();
    ensure!(
        norm.is_finite() && norm > 0.0,
        "invalid recognition vector norm"
    );
    for value in vector {
        *value = (f64::from(*value) / norm) as f32;
    }
    Ok(())
}

/// Connected components under the near-duplicate relation, in capture order.
fn source_groups(frames: &[FrameViews]) -> Vec<Vec<usize>> {
    let mut labels = (0..frames.len()).collect::<Vec<_>>();
    for (i, frame) in frames.iter().enumerate() {
        for (j, other) in frames.iter().enumerate().skip(i + 1) {
            if dot(&frame.primary, &other.primary) >= DUPLICATE_COSINE {
                let low = labels[i].min(labels[j]);
                let high = labels[i].max(labels[j]);
                for label in &mut labels {
                    if *label == high {
                        *label = low;
                    }
                }
            }
        }
    }
    (0..frames.len())
        .filter_map(|group| {
            let members = labels
                .iter()
                .enumerate()
                .filter_map(|(i, &label)| (label == group).then_some(i))
                .collect::<Vec<_>>();
            (!members.is_empty()).then_some(members)
        })
        .collect()
}

fn select_prototypes(mut frames: Vec<FrameViews>) -> anyhow::Result<Fit> {
    ensure!(
        (1..=15).contains(&frames.len()),
        "invalid number of fitting frames"
    );
    let dim = frames[0].primary.len();
    for frame in &mut frames {
        for vector in std::iter::once(&mut frame.primary).chain(&mut frame.partials) {
            ensure!(
                vector.len() == dim,
                "inconsistent fitting vector dimensions"
            );
            normalize(vector)?;
        }
    }
    let groups = source_groups(&frames);
    let group_medoids = groups
        .iter()
        .map(|members| {
            let coverage = |i: usize| {
                members
                    .iter()
                    .map(|&j| dot(&frames[i].primary, &frames[j].primary))
                    .sum::<f32>()
            };
            members
                .iter()
                .copied()
                .max_by(|&i, &j| coverage(i).total_cmp(&coverage(j)).then_with(|| j.cmp(&i)))
                .expect("source groups are nonempty")
        })
        .collect::<Vec<_>>();

    // Compare every set of four medoids across at most fifteen groups.
    // Each group contributes one vote to coverage.
    let count = groups.len().min(4);
    let similarity: Vec<Vec<_>> = group_medoids
        .iter()
        .map(|&i| {
            group_medoids
                .iter()
                .map(|&j| dot(&frames[i].primary, &frames[j].primary))
                .collect()
        })
        .collect();
    let coverage = |mask: usize| {
        similarity
            .iter()
            .map(|scores| {
                scores
                    .iter()
                    .enumerate()
                    .filter(|(group, _)| mask & (1 << group) != 0)
                    .map(|(_, &score)| score)
                    .reduce(f32::max)
                    .expect("a coverage set has at least one medoid")
            })
            .sum::<f32>()
    };
    let best = (1usize..1 << groups.len())
        .filter(|mask| mask.count_ones() as usize == count)
        .max_by(|&left, &right| {
            coverage(left)
                .total_cmp(&coverage(right))
                .then_with(|| right.cmp(&left))
        })
        .expect("at least one coverage set");
    let mut vectors = Vec::with_capacity(count + 3);
    for (group, &i) in group_medoids.iter().enumerate() {
        if best & (1 << group) != 0 {
            vectors.push(Prototype {
                kind: Kind::RealMedoid,
                source_group: group as i16,
                vector: frames[i].primary.clone(),
            });
        }
    }

    let mut centroid = vec![0.0; dim];
    for members in &groups {
        for &i in members {
            for (total, value) in centroid.iter_mut().zip(&frames[i].primary) {
                *total += *value / members.len() as f32;
            }
        }
    }
    normalize(&mut centroid)?;
    vectors.push(Prototype {
        kind: Kind::Centroid,
        source_group: 0,
        vector: centroid,
    });

    // Use the partial views of each group's real medoid so repeated frames cannot
    // outvote another group. A second partial must represent a distinct view.
    let partial_groups = group_medoids
        .iter()
        .map(|&i| &frames[i].partials)
        .collect::<Vec<_>>();
    let partials = partial_groups
        .iter()
        .enumerate()
        .flat_map(|(group, views)| views.iter().map(move |view| (group, view)))
        .collect::<Vec<_>>();
    let mut selected: Vec<&[f32]> = Vec::new();
    for _ in 0..2 {
        let coverage = |view: &[f32]| {
            partial_groups
                .iter()
                .filter_map(|views| {
                    views
                        .iter()
                        .map(|other| {
                            selected
                                .iter()
                                .map(|v| dot(v, other))
                                .fold(dot(view, other), f32::max)
                        })
                        .reduce(f32::max)
                })
                .sum::<f32>()
        };
        let Some((group, view)) = partials
            .iter()
            .copied()
            .filter(|(_, view)| selected.iter().all(|v| dot(v, view) < DUPLICATE_COSINE))
            .max_by(|(_, a), (_, b)| coverage(a).total_cmp(&coverage(b)))
        else {
            break;
        };
        selected.push(view);
        vectors.push(Prototype {
            kind: Kind::PartialMedoid,
            source_group: group as i16,
            vector: view.clone(),
        });
    }
    Ok(Fit {
        groups: groups.len(),
        vectors,
    })
}

fn closest_probes<'a>(
    gallery: impl IntoIterator<Item = &'a CachedBundle>,
    centroid: &[f32],
    product_id: Uuid,
) -> Vec<(&'a CachedBundle, &'a [f32])> {
    let mut closest = gallery
        .into_iter()
        .filter(|sku| sku.product_id != product_id)
        .filter_map(|sku| Some((sku.score(centroid, false)?.similarity, sku)))
        .collect::<Vec<_>>();
    closest.sort_unstable_by(|(a, left), (b, right)| {
        b.total_cmp(a)
            .then_with(|| left.product_id.cmp(&right.product_id))
    });

    let mut selected = Vec::new();
    let mut distinct = HashSet::new();
    for (_, sku) in closest
        .into_iter()
        .filter(|(_, sku)| distinct.insert(sku.product_id))
        .take(5)
    {
        let mut probes: Vec<&[f32]> = Vec::new();
        for vector in sku
            .real_medoids
            .iter()
            .chain(&sku.centroid)
            .chain(&sku.margin_prototype)
        {
            if probes
                .iter()
                .any(|probe| dot(probe, vector) >= DUPLICATE_COSINE)
            {
                continue;
            }
            probes.push(vector);
            selected.push((sku, vector.as_slice()));
            if probes.len() == 4 {
                break;
            }
        }
    }
    selected
}

fn calibrate<'a>(
    fit: &Fit,
    gallery: impl IntoIterator<Item = &'a CachedBundle>,
    product_id: Uuid,
    global_threshold: f32,
) -> Calibration {
    let mut candidate = CachedBundle {
        product_id,
        bundle_id: 0,
        accept_threshold: global_threshold,
        suggest_only: false,
        real_medoids: Vec::new(),
        centroid: None,
        partial_medoids: Vec::new(),
        margin_prototype: None,
    };
    for prototype in &fit.vectors {
        match prototype.kind {
            Kind::RealMedoid => candidate.real_medoids.push(prototype.vector.clone()),
            Kind::Centroid => candidate.centroid = Some(prototype.vector.clone()),
            Kind::PartialMedoid => {}
            Kind::MarginPrototype => candidate.margin_prototype = Some(prototype.vector.clone()),
        }
    }
    let mut suggest_only = fit.groups < 2;
    let mut scores = Vec::new();
    let mut weakest_replay_margin = f32::INFINITY;
    for (sku, vector) in closest_probes(gallery, fit.centroid(), product_id) {
        let score = candidate
            .score(vector, false)
            .expect("a fit has real medoids")
            .similarity;
        let old_score = sku
            .score(vector, false)
            .expect("probe belongs to this SKU")
            .similarity;
        suggest_only |= score >= old_score;
        weakest_replay_margin = weakest_replay_margin.min(old_score - score);
        scores.push(score);
    }

    scores.sort_unstable_by(f32::total_cmp);
    let probe_count = scores.len();
    // Use the nearest rank to keep the estimate conservative on up to twenty probes.
    let impostor_p95 = (probe_count > 0).then(|| scores[(95 * probe_count).div_ceil(100) - 1]);
    let n = fit.groups as f32;
    let delta = impostor_p95.map_or(0.0, |h| {
        (n / (n + 20.0) * (h + 0.02 - global_threshold).max(0.0)).clamp(0.0, 0.03)
    });
    Calibration {
        accept_threshold: global_threshold + delta,
        suggest_only,
        impostor_p95,
        probe_count,
        weakest_replay_margin,
    }
}

async fn legacy_prototypes(
    conn: &mut PgConnection,
    store_id: Uuid,
    model_key: &str,
    target: Uuid,
    centroid: &[f32],
    gallery: &[CachedBundle],
) -> anyhow::Result<Vec<CachedBundle>> {
    let column = embedding_column(centroid.len())?;
    let staged: Vec<_> = gallery.iter().map(|sku| sku.product_id).collect();
    let sql = sqlx::AssertSqlSafe(format!(
        "SELECT p.id, proto.{column} FROM product_prototypes proto
         JOIN products p ON p.id=proto.product_id AND p.store_id=proto.store_id AND NOT p.archived
         WHERE proto.store_id=$1 AND proto.model=$2 AND p.id<>$3 AND p.id<>ALL($4)
           AND vector_norm(proto.{column}) > 0
         ORDER BY proto.{column} <=> $5::vector, p.id LIMIT 5"
    ));
    let rows: Vec<(Uuid, Vector)> = sqlx::query_as(sql)
        .bind(store_id)
        .bind(model_key)
        .bind(target)
        .bind(staged)
        .bind(Vector::from(centroid.to_vec()))
        .fetch_all(conn)
        .await?;
    rows.into_iter()
        .map(|(product_id, vector)| {
            let mut vector: Vec<f32> = vector.into();
            normalize(&mut vector)?;
            Ok(CachedBundle {
                product_id,
                bundle_id: 0,
                accept_threshold: 1.0,
                suggest_only: false,
                real_medoids: vec![vector],
                centroid: None,
                partial_medoids: Vec::new(),
                margin_prototype: None,
            })
        })
        .collect()
}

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
        ensure!(matches!(dim, 384 | 768), "invalid embedder dimension");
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

/// Delete every staged object and verify its absence before dropping its frame row.
pub async fn purge_import_media(
    pool: &PgPool,
    temp_storage: &dyn ObjectStore,
    store_id: Uuid,
    import_id: Uuid,
) -> anyhow::Result<()> {
    let mut tx = pool.begin().await?;
    let pending: Option<Uuid> = sqlx::query_scalar(
        "SELECT id FROM recognition_imports WHERE store_id=$1 AND id=$2
         AND media_purged_at IS NULL
         AND (state <> 'running' OR lease_until IS NULL OR lease_until <= clock_timestamp())
         FOR UPDATE",
    )
    .bind(store_id)
    .bind(import_id)
    .fetch_optional(&mut *tx)
    .await?;
    if pending.is_none() {
        tx.rollback().await?;
        return Ok(());
    }
    let keys: Vec<String> = sqlx::query_scalar(
        "SELECT object_key FROM recognition_import_frames WHERE store_id=$1 AND import_id=$2 ORDER BY ordinal",
    ).bind(store_id).bind(import_id).fetch_all(&mut *tx).await?;
    let mut failure = None;
    for key in keys {
        let deleted = temp_storage.delete(&key).await;
        let absent = temp_storage.exists(&key).await;
        let code = match (deleted, absent) {
            (Err(_), _) => "delete_failed",
            (Ok(()), Err(_)) => "verification_failed",
            (Ok(()), Ok(true)) => "object_still_exists",
            (Ok(()), Ok(false)) => continue,
        };
        failure.get_or_insert(code);
    }
    if let Some(code) = failure {
        sqlx::query(
            "UPDATE recognition_imports SET purge_attempts=purge_attempts+1,purge_error=$3,
                 updated_at=now() WHERE store_id=$1 AND id=$2",
        )
        .bind(store_id)
        .bind(import_id)
        .bind(code)
        .execute(&mut *tx)
        .await?;
        tx.commit().await?;
        anyhow::bail!("recognition media purge failed ({code})");
    }
    sqlx::query("DELETE FROM recognition_import_frames WHERE store_id=$1 AND import_id=$2")
        .bind(store_id)
        .bind(import_id)
        .execute(&mut *tx)
        .await?;
    sqlx::query(
        "UPDATE recognition_imports SET media_purged_at=now(),purge_error=NULL,updated_at=now()
         WHERE store_id=$1 AND id=$2",
    )
    .bind(store_id)
    .bind(import_id)
    .execute(&mut *tx)
    .await?;
    tx.commit().await?;
    Ok(())
}

pub async fn sweep_purges(
    pool: &PgPool,
    temp_storage: &dyn ObjectStore,
    now: DateTime<Utc>,
) -> anyhow::Result<()> {
    sqlx::query(
        "UPDATE recognition_imports SET state='expired',updated_at=now()
         WHERE state IN ('uploading','queued') AND expires_at <= $1",
    )
    .bind(now)
    .execute(pool)
    .await?;
    let pending: Vec<(Uuid, Uuid)> = sqlx::query_as(
        "SELECT store_id,id FROM recognition_imports WHERE media_purged_at IS NULL
         AND (state IN ('ready','failed','cancelled','expired') OR expires_at <= $1)
         AND (state <> 'running' OR lease_until IS NULL OR lease_until <= $1)
         ORDER BY expires_at,id",
    )
    .bind(now)
    .fetch_all(pool)
    .await?;
    let mut failure = None;
    for (store_id, import_id) in pending {
        if let Err(error) = purge_import_media(pool, temp_storage, store_id, import_id).await {
            failure.get_or_insert(error);
        }
    }
    failure.map_or(Ok(()), Err)
}

#[cfg(test)]
mod tests {
    use super::*;

    fn frame(primary: &[f32], partials: &[&[f32]]) -> FrameViews {
        FrameViews {
            primary: primary.to_vec(),
            partials: partials.iter().map(|vector| vector.to_vec()).collect(),
        }
    }

    fn close(actual: f32, expected: f32) {
        assert!((actual - expected).abs() < 1e-6, "{actual} != {expected}");
    }

    #[test]
    fn duplicate_frames_share_one_vote_and_prototypes_have_distinct_groups() {
        let a = frame(&[1.0, 0.0, 0.0], &[&[0.0, 0.0, 1.0], &[0.0, 0.0, 1.0]]);
        let mut frames = (0..5)
            .map(|_| frame(&a.primary, &[&a.partials[0], &a.partials[1]]))
            .collect::<Vec<_>>();
        frames.push(frame(&[0.0, 1.0, 0.0], &[&[0.0, 0.0, -1.0]]));
        let fit = select_prototypes(frames).unwrap();
        assert_eq!(fit.groups, 2);
        assert_eq!(fit.vectors.len(), 5);
        assert_eq!(fit.vectors[0].kind, Kind::RealMedoid);
        assert_eq!(fit.vectors[1].kind, Kind::RealMedoid);
        assert_ne!(fit.vectors[0].source_group, fit.vectors[1].source_group);
        let centroid = &fit.vectors[2];
        assert_eq!(centroid.kind, Kind::Centroid);
        close(centroid.vector[0], std::f32::consts::FRAC_1_SQRT_2);
        close(centroid.vector[1], std::f32::consts::FRAC_1_SQRT_2);
        close(centroid.vector[2], 0.0);
        assert!(
            fit.vectors[3..]
                .iter()
                .all(|p| p.kind == Kind::PartialMedoid)
        );
        assert_ne!(fit.vectors[3].vector, fit.vectors[4].vector);
        assert!(fit.vectors.iter().all(|p| p.source_group >= 0));
    }

    #[test]
    fn cosine_boundary_clusters_near_duplicates_and_caps_real_medoids() {
        let frames = vec![
            frame(&[1.0, 0.0], &[]),
            frame(&[0.9501, 0.31195], &[]),
            frame(&[0.9501, -0.31195], &[]),
        ];
        let fitting = select_prototypes(frames).unwrap();
        assert_eq!(fitting.groups, 1);
        assert_eq!(fitting.vectors.len(), 2);
        assert_eq!(fitting.vectors[0].kind, Kind::RealMedoid);
        assert_eq!(fitting.vectors[0].vector, [1.0, 0.0]);
        let separate = select_prototypes(vec![
            frame(&[1.0, 0.0], &[]),
            frame(&[0.9499, 0.31255], &[]),
        ])
        .unwrap();
        assert_eq!(separate.groups, 2);

        let frames = (0..15)
            .map(|i| {
                let mut vector = vec![0.0; 15];
                vector[i] = 1.0;
                let partial = vector.iter().map(|v| -v).collect::<Vec<_>>();
                frame(&vector, &[&partial])
            })
            .collect();
        let fit = select_prototypes(frames).unwrap();
        assert_eq!(fit.groups, 15);
        assert_eq!(fit.vectors.len(), 7);
        let kinds = fit.vectors.iter().map(|p| &p.kind).collect::<Vec<_>>();
        assert_eq!(kinds.iter().filter(|&&p| *p == Kind::RealMedoid).count(), 4);
        assert_eq!(kinds.iter().filter(|&&p| *p == Kind::Centroid).count(), 1);
        assert_eq!(
            kinds.iter().filter(|&&p| *p == Kind::PartialMedoid).count(),
            2
        );
    }

    #[test]
    fn crops_mask_all_views_and_skip_degenerate_boxes() {
        let photo = RgbImage::from_fn(100, 80, |x, y| image::Rgb([x as u8, y as u8, 0]));
        let mask = GrayImage::from_fn(100, 80, |x, y| {
            image::Luma([if (25..75).contains(&x) && (20..60).contains(&y) {
                255
            } else {
                0
            }])
        });
        let views = view_crops(&photo, &mask, [25.0, 20.0, 50.0, 40.0]);
        assert_eq!(views.len(), 3);
        assert_eq!(views[0].dimensions(), (58, 48));
        assert_eq!(*views[0].get_pixel(0, 0), crop::CUTOUT_BACKGROUND);
        assert_eq!(*views[0].get_pixel(4, 4), image::Rgb([25, 20, 0]));
        assert!(views[1..].iter().all(|v| v.width() < views[0].width()));
        assert_ne!(views[1].get_pixel(0, 0), views[2].get_pixel(0, 0));
        for bbox in [
            [0.0, 0.0, 0.0, 50.0],
            [0.0, 0.0, 1.0, 50.0],
            [f32::NAN, 0.0, 50.0, 50.0],
        ] {
            assert!(view_crops(&photo, &mask, bbox).is_empty());
        }
    }

    #[test]
    fn real_medoids_cover_isolated_groups_before_redundant_views() {
        let fit = select_prototypes(vec![
            frame(&[1.0, 0.0, 0.0, 0.0, 0.0], &[]),
            frame(&[0.94, 0.34117445, 0.0, 0.0, 0.0], &[]),
            frame(&[0.0, 0.0, 1.0, 0.0, 0.0], &[]),
            frame(&[0.0, 0.0, 0.0, 1.0, 0.0], &[]),
            frame(&[0.0, 0.0, 0.0, 0.0, 1.0], &[]),
        ])
        .unwrap();
        assert_eq!(fit.groups, 5);
        let kept = fit
            .vectors
            .iter()
            .filter(|p| p.kind == Kind::RealMedoid)
            .map(|p| p.source_group)
            .collect::<Vec<_>>();
        assert_eq!(kept, [0, 2, 3, 4]);
    }

    fn sku(id: u128, real: &[&[f32]], centroid: Option<&[f32]>) -> CachedBundle {
        CachedBundle {
            product_id: Uuid::from_u128(id),
            bundle_id: id as i64,
            accept_threshold: 0.8,
            suggest_only: false,
            real_medoids: real.iter().map(|v| v.to_vec()).collect(),
            centroid: centroid.map(<[f32]>::to_vec),
            partial_medoids: vec![],
            margin_prototype: None,
        }
    }

    #[test]
    fn calibration_uses_hard_negatives_and_exact_shrinkage_and_cap() {
        let fitted = select_prototypes(vec![
            frame(&[1.0, 0.0, 0.0], &[]),
            frame(&[0.0, 1.0, 0.0], &[]),
        ])
        .unwrap();
        let impostor = [1.0, 0.0, 0.0];
        let negatives = [sku(1, &[&impostor, &impostor], Some(&impostor))];
        let c = calibrate(&fitted, &negatives, Uuid::nil(), 0.80);
        assert_eq!(c.probe_count, 1);
        close(c.impostor_p95.unwrap(), 0.941_421_4);
        close(c.accept_threshold, 0.8146747);
        close(
            calibrate(&fitted, &negatives, Uuid::nil(), 0.50).accept_threshold,
            0.53,
        );
        close(
            calibrate(&fitted, &negatives, Uuid::nil(), 0.99).accept_threshold,
            0.99,
        );

        let probe = [0.35355338, 0.35355338, 0.8660254];
        let opposite = -std::f32::consts::FRAC_1_SQRT_2;
        let far = sku(11, &[&impostor], Some(&[opposite, opposite, 0.0]));
        let mut ranked = vec![far, sku(10, &[&impostor], Some(&impostor))];
        for id in 1..=5 {
            ranked.push(sku(id, &[&probe], Some(&probe)));
        }
        ranked.push(sku(1, &[&probe], Some(&probe)));
        let c = calibrate(&fitted, &ranked, Uuid::from_u128(10), 0.8);
        assert_eq!(c.probe_count, 5);
        close(c.impostor_p95.unwrap(), 0.3828427);
        close(c.accept_threshold, 0.8);
    }

    #[test]
    fn old_sku_replay_gates_ties_and_thin_support() {
        let x = [1.0, 0.0, 0.0];
        let y = [0.0, 1.0, 0.0];
        let z = [0.0, 0.0, 1.0];
        let well_supported = select_prototypes(vec![frame(&x, &[]), frame(&y, &[])]).unwrap();
        assert!(
            !calibrate(
                &well_supported,
                &[sku(1, &[&z], Some(&z))],
                Uuid::nil(),
                0.8
            )
            .suggest_only
        );
        let stolen = sku(1, &[&x], Some(&y));
        assert!(calibrate(&well_supported, &[stolen], Uuid::nil(), 0.8).suggest_only);
        let thin = select_prototypes(vec![frame(&x, &[]), frame(&x, &[])]).unwrap();
        assert!(calibrate(&thin, &[], Uuid::nil(), 0.8).suggest_only);

        let centroid = [
            std::f32::consts::FRAC_1_SQRT_2,
            std::f32::consts::FRAC_1_SQRT_2,
            0.0,
        ];
        let tied = sku(2, &[&x, &y], Some(&centroid));
        assert!(calibrate(&well_supported, &[tied], Uuid::nil(), 0.8).suggest_only);
    }

    #[test]
    fn calibration_caps_independent_probes_at_four() {
        let x = [1.0, 0.0, 0.0];
        let y = [0.0, 1.0, 0.0];
        let z = [0.0, 0.0, 1.0];
        let fitted = select_prototypes(vec![frame(&x, &[]), frame(&y, &[])]).unwrap();
        let old = sku(1, &[&z, &y, &x, &[-1.0, 0.0, 0.0]], Some(&[0.0, -1.0, 0.0]));
        assert_eq!(calibrate(&fitted, &[old], Uuid::nil(), 0.8).probe_count, 4);
    }
    #[test]
    fn impostor_percentile_uses_all_twenty_independent_probes() {
        let axis = |i: usize| {
            let mut vector = vec![0.0; 22];
            vector[i] = 1.0;
            vector
        };
        let fitted = select_prototypes(vec![frame(&axis(0), &[]), frame(&axis(1), &[])]).unwrap();
        let negatives = (0..5)
            .map(|i| {
                let probes = (i * 4 + 2..i * 4 + 6)
                    .map(|j| {
                        if j == 21 {
                            axis(0)
                        } else if j == 20 {
                            let mut probe = axis(1);
                            probe[1] = 0.9;
                            probe[20] = 0.4358899;
                            probe
                        } else {
                            axis(j)
                        }
                    })
                    .collect::<Vec<_>>();
                sku(
                    i as u128 + 1,
                    &probes.iter().map(Vec::as_slice).collect::<Vec<_>>(),
                    None,
                )
            })
            .collect::<Vec<_>>();
        let c = calibrate(&fitted, &negatives, Uuid::nil(), 0.8);
        assert_eq!(c.probe_count, 20);
        close(c.impostor_p95.unwrap(), 0.8472792);
    }
}
