use super::super::gallery_cache::{CachedBundle, dot};
use super::prototypes::{DUPLICATE_COSINE, Fit};
use super::prototypes::{Kind, normalize};
use crate::vector::embedding_column;
use pgvector::Vector;
use sqlx::PgConnection;
use std::collections::HashSet;
use uuid::Uuid;

pub(super) struct Calibration {
    pub(super) accept_threshold: f32,
    pub(super) suggest_only: bool,
    pub(super) impostor_p95: Option<f32>,
    pub(super) probe_count: usize,
    pub(super) weakest_replay_margin: f32,
}

pub(super) fn closest_probes<'a>(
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

pub(super) fn calibrate<'a>(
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

pub(super) async fn legacy_prototypes(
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
