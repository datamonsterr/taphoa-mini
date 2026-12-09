use super::super::reranker;
use super::CandidateSnapshot;
use super::ScanMode;
use super::ScanPurpose;
use super::{ProposalObservation, RatedDetection};
use crate::ApiError;
use crate::auth::Actor;
use crate::recognition::classify::MatchClass;
use chrono::{DateTime, Utc};
use serde_json::json;
use sqlx::PgPool;
use uuid::Uuid;

/// A stored candidate snapshot that no longer deserializes (not a sqlx error).
fn stored_snapshot_failure(error: serde_json::Error) -> ApiError {
    tracing::error!(%error, "recognition database operation failed");
    ApiError::internal()
}

pub(crate) fn database_failure(error: sqlx::Error) -> ApiError {
    crate::error::log_sqlx_error!(error, &error, "recognition database operation failed");
    ApiError::internal()
}

/// Detection rows persisted with the scan.
/// Crop bytes were already written to the bucket; keys come prepared.
pub(crate) struct PersistDetection {
    pub id: Uuid,
    pub proposal_id: Uuid,
    pub bbox: [f32; 4],
    pub score: f32,
    pub area: u32,
    pub crop_key: String,
    pub thumbnail_bytes: usize,
    pub embedding: Vec<f32>,
    pub class: MatchClass,
    pub candidates: Vec<CandidateSnapshot>,
    pub observation: ProposalObservation,
}

/// Scan insert payload (identity fields and scan timing snapshot).
pub(crate) struct ScanDraft {
    pub image_id: Uuid,
    pub mode: ScanMode,
    pub purpose: ScanPurpose,
    pub embedder_model: String,
    pub segmenter_model: String,
    pub wall_time_ms: u64,
    pub timings_ms: serde_json::Value,
    pub gallery_epoch: i64,
    pub policy_id: Option<i64>,
    pub system1: crate::recognition::system1::ScanEscalation,
}

#[derive(sqlx::FromRow)]
pub(crate) struct PersistedScan {
    pub id: Uuid,
    pub created_at: DateTime<Utc>,
    pub catalog_version: i64,
    pub gallery_epoch: i64,
    pub policy_id: Option<i64>,
}

/// One statement and therefore one network exchange, whatever the detection count: crop
/// `images`, scan, detections, observations and the `scan.completed` outbox event commit
/// atomically (a single statement is its own transaction; foreign keys are checked when
/// it ends). The store row lock comes first and the outbox id is allocated after it, which
/// is the ordering rule of `events::emit`; the envelope is the shared `events::envelope`
/// with only the identity-column id filled in by the database.
pub(crate) async fn persist_scan(
    pool: &PgPool,
    actor: &Actor,
    draft: ScanDraft,
    detections: &[PersistDetection],
    suppressed: &[RatedDetection],
) -> Result<PersistedScan, sqlx::Error> {
    let ScanDraft {
        image_id,
        mode,
        purpose,
        embedder_model,
        segmenter_model,
        wall_time_ms,
        timings_ms,
        gallery_epoch,
        policy_id,
        system1,
    } = draft;
    let scan_id = Uuid::new_v4();
    let match_class = detections.first().map_or(MatchClass::Unknown, |d| d.class);
    let latency_ms = timings_ms["total"].as_u64().unwrap_or(wall_time_ms);
    let event = crate::events::Event {
        store_id: actor.store_id,
        actor: Some(actor.event_actor()),
        typ: "scan.completed",
        version: 1,
        data: json!({
            "scan_id": scan_id, "mode": mode.as_str(), "detections": detections.len(),
            "timings": timings_ms, "model": embedder_model, "purpose": purpose.as_str(),
            "match_class": match_class, "latency_ms": latency_ms,
            "escalated": system1.escalated, "api_provider": system1.api_provider,
            "api_latency_ms": system1.api_latency_ms, "estimated_cost_usd": system1.estimated_cost_usd,
            "fallback_reason": system1.fallback_reason,
        }),
        change: None,
    };
    let payload = crate::events::envelope(&event, String::new(), DateTime::<Utc>::UNIX_EPOCH);
    // Detached thumbnail rows: bucket objects were written before this statement and are
    // cleaned up by the handler when it fails.
    let n = detections.len();
    let crop_ids: Vec<Uuid> = detections.iter().map(|_| Uuid::new_v4()).collect();
    let crop_keys: Vec<&str> = detections.iter().map(|d| d.crop_key.as_str()).collect();
    let byte_sizes: Vec<i64> = detections
        .iter()
        .map(|d| d.thumbnail_bytes as i64)
        .collect();
    let ids: Vec<Uuid> = detections.iter().map(|d| d.id).collect();
    let proposal_ids: Vec<Uuid> = detections.iter().map(|d| d.proposal_id).collect();
    let positions: Vec<i16> = (0..n).map(|position| position as i16).collect();
    // SQLx 0.9 supports one-dimensional arrays, not Vec<Vec<f32>>. Bind bbox coordinates
    // separately and reconstruct each real[4] in the SELECT.
    let coordinate =
        |index: usize| -> Vec<f32> { detections.iter().map(|d| d.bbox[index]).collect() };
    let scores: Vec<f32> = detections.iter().map(|d| d.score).collect();
    let areas: Vec<i32> = detections
        .iter()
        .map(|d| d.area.min(i32::MAX as u32) as i32)
        .collect();
    // pgvector 0.4.2 implements PgHasArrayType for Vector; SQLx 0.9 also supports
    // Option<T> array elements preserve NULL for each detection's unused vector column.
    let embeddings = |dim| -> Vec<Option<pgvector::Vector>> {
        detections
            .iter()
            .map(|d| {
                (d.embedding.len() == dim).then(|| pgvector::Vector::from(d.embedding.clone()))
            })
            .collect()
    };
    let classes: Vec<String> = detections.iter().map(|d| d.class.to_string()).collect();
    let candidates: Vec<serde_json::Value> = detections
        .iter()
        .map(|d| serde_json::to_value(&d.candidates).unwrap_or_else(|_| json!([])))
        .collect();
    let feature_snapshots: Vec<_> = detections
        .iter()
        .map(|d| json!(d.observation.candidates))
        .collect();
    let presentation_metadata: Vec<_> = detections
        .iter()
        .map(|d| json!(d.observation.presentation))
        .collect();
    let presentations: Vec<_> = detections
        .iter()
        .map(|d| d.observation.presentation.decision.executed_action.as_str())
        .collect();
    let propensities: Vec<_> = detections
        .iter()
        .map(|d| d.observation.presentation.decision.propensity)
        .collect();
    let suppressed: Vec<_> = suppressed
        .iter()
        .map(|d| {
            json!({
                "proposal_id": Uuid::new_v4(),
                "bbox": d.bbox,
                "features": d.observation.candidates,
                "metadata": { "context": d.observation.presentation.context },
                "embedding": crate::vector::embedding_column(d.embedding.len()).is_ok().then_some(&d.embedding),
            })
        })
        .collect();
    // `$10` is the envelope; `id` and `occurred_at` are filled in by the database.
    // Leave rendered_at unset until the client acknowledges rendering.
    let sql = format!(
        "WITH {}, \
         crops AS ( \
             INSERT INTO images (id, store_id, object_key, content_type, byte_size, purpose, uploaded_by) \
             SELECT id, $1, object_key, 'image/jpeg', byte_size, 'crop', $3 \
             FROM UNNEST($11::uuid[], $12::text[], $13::bigint[]) AS crops(id, object_key, byte_size)), \
         scan AS ( \
             INSERT INTO scans (id, store_id, image_id, member_id, mode, purpose, segmenter, embedder, catalog_version, timings, gallery_epoch, policy_id) \
             VALUES ($2, $1, $4, $3, $5, $6, $7, $8, \
                 (SELECT COALESCE(max(seq), 0) FROM change_log WHERE store_id = $1), $9, \
                 $27, $28) \
             RETURNING id, created_at, catalog_version, gallery_epoch, policy_id), \
         detected AS ( \
             INSERT INTO detections (id, store_id, scan_id, position, bbox, score, area, crop_image_id, embedding, embedding_768, match, candidates, proposal_id, embedding_other) \
             SELECT id, $1, $2, position, ARRAY[x, y, width, height], score, area, crop_id, embedding, embedding_768, match, candidates, proposal_id, embedding_other \
             FROM UNNEST($14::uuid[], $15::smallint[], $16::real[], $17::real[], $18::real[], $19::real[], \
                         $20::real[], $21::integer[], $11::uuid[], $22::vector[], $23::vector[], $24::text[], $25::jsonb[], $26::uuid[], $35::vector[]) \
             AS batch(id, position, x, y, width, height, score, area, crop_id, embedding, embedding_768, match, candidates, proposal_id, embedding_other) \
             RETURNING id, position, proposal_id, bbox, COALESCE(embedding, embedding_768, embedding_other) AS embedding), \
         observed AS ( \
             INSERT INTO recognition_observations \
                 (store_id, proposal_id, scan_id, detection_id, bbox, model_key, gallery_epoch, policy_id, feature_version, candidate_features, presentation_metadata, presentation, propensity, embedding) \
             SELECT $1, detected.proposal_id, scan.id, detected.id, detected.bbox, $8, scan.gallery_epoch, scan.policy_id, \
                    $33::integer, audit.features, audit.metadata, audit.presentation, audit.propensity, detected.embedding \
             FROM detected CROSS JOIN scan \
             JOIN UNNEST($15::smallint[], $29::jsonb[], $30::jsonb[], $31::text[], $32::real[]) \
               AS audit(position, features, metadata, presentation, propensity) USING (position) \
             UNION ALL \
             SELECT $1, suppressed.proposal_id, scan.id, NULL, suppressed.bbox, $8, scan.gallery_epoch, scan.policy_id, \
                    $33, suppressed.features, suppressed.metadata, 'suppressed', NULL, suppressed.embedding::vector \
             FROM scan CROSS JOIN jsonb_to_recordset($34::jsonb) \
               AS suppressed(proposal_id uuid, bbox real[], features jsonb, metadata jsonb, embedding real[])) \
         SELECT scan.* \
         FROM scan, (SELECT count(pg_notify('outbox', event.id::text)) FROM event) AS notified",
        crate::events::outbox_ctes("$1", "'scan.completed'", "$10")
    );
    sqlx::query_as(sqlx::AssertSqlSafe(sql))
        .bind(actor.store_id)
        .bind(scan_id)
        .bind(actor.member_id)
        .bind(image_id)
        .bind(mode.as_str())
        .bind(purpose.as_str())
        .bind(&segmenter_model)
        .bind(&embedder_model)
        .bind(&timings_ms)
        .bind(&payload)
        .bind(&crop_ids)
        .bind(&crop_keys)
        .bind(&byte_sizes)
        .bind(&ids)
        .bind(&positions)
        .bind(coordinate(0))
        .bind(coordinate(1))
        .bind(coordinate(2))
        .bind(coordinate(3))
        .bind(&scores)
        .bind(&areas)
        .bind(embeddings(384))
        .bind(embeddings(768))
        .bind(&classes)
        .bind(&candidates)
        .bind(&proposal_ids)
        .bind(gallery_epoch)
        .bind(policy_id)
        .bind(feature_snapshots)
        .bind(presentation_metadata)
        .bind(presentations)
        .bind(propensities)
        .bind(reranker::FEATURE_SCHEMA_VERSION)
        .bind(json!(suppressed))
        .bind(
            detections
                .iter()
                .map(|d| {
                    (!matches!(d.embedding.len(), 384 | 768)
                        && crate::vector::embedding_column(d.embedding.len()).is_ok())
                    .then(|| pgvector::Vector::from(d.embedding.clone()))
                })
                .collect::<Vec<_>>(),
        )
        .fetch_one(pool)
        .await
}

/// One scan row of the actor's store, or `None` to keep ownership invisible.
pub(crate) struct ScanRow {
    pub image_id: Uuid,
    pub mode: ScanMode,
    pub purpose: ScanPurpose,
    pub segmenter: String,
    pub embedder: String,
    pub catalog_version: i64,
    pub gallery_epoch: i64,
    pub policy_id: Option<i64>,
    pub timings_ms: serde_json::Value,
    pub created_at: DateTime<Utc>,
}

pub(crate) async fn load_scan(
    pool: &PgPool,
    scan_id: Uuid,
    store_id: Uuid,
) -> Result<Option<ScanRow>, ApiError> {
    type ScanRowTuple = (
        Uuid,
        String,
        String,
        String,
        String,
        i64,
        i64,
        Option<i64>,
        serde_json::Value,
        DateTime<Utc>,
    );
    let row: Option<ScanRowTuple> = sqlx::query_as(
        "SELECT image_id, mode, purpose, segmenter, embedder, catalog_version, gallery_epoch, policy_id, timings, created_at \
             FROM scans WHERE id = $1 AND store_id = $2",
    )
    .bind(scan_id)
    .bind(store_id)
    .fetch_optional(pool)
    .await
    .map_err(database_failure)?;
    let Some((
        image_id,
        mode,
        purpose,
        segmenter,
        embedder,
        catalog_version,
        gallery_epoch,
        policy_id,
        timings_ms,
        created_at,
    )) = row
    else {
        return Ok(None);
    };
    let mode = ScanMode::parse(&mode).ok_or_else(ApiError::internal)?;
    let purpose = ScanPurpose::parse(&purpose).ok_or_else(ApiError::internal)?;
    Ok(Some(ScanRow {
        image_id,
        mode,
        purpose,
        segmenter,
        embedder,
        catalog_version,
        gallery_epoch,
        policy_id,
        timings_ms,
        created_at,
    }))
}

/// A persisted detection row joined with the crop object key.
pub(crate) struct StoredDetection {
    pub id: Uuid,
    pub proposal_id: Option<Uuid>,
    pub bbox: Vec<f32>,
    pub score: f32,
    pub crop_key: Option<String>,
    pub class: MatchClass,
    pub candidates: Vec<CandidateSnapshot>,
}

pub(crate) async fn load_detections(
    pool: &PgPool,
    scan_id: Uuid,
) -> Result<Vec<StoredDetection>, ApiError> {
    type DetectionRow = (
        Uuid,
        Option<Uuid>,
        Vec<f32>,
        f32,
        Option<String>,
        String,
        serde_json::Value,
    );
    let rows: Vec<DetectionRow> = sqlx::query_as(
        "SELECT d.id, d.proposal_id, d.bbox, d.score, i.object_key, d.match, d.candidates \
         FROM detections d LEFT JOIN images i ON i.id = d.crop_image_id \
         WHERE d.scan_id = $1 ORDER BY d.position",
    )
    .bind(scan_id)
    .fetch_all(pool)
    .await
    .map_err(database_failure)?;
    rows.into_iter()
        .map(
            |(id, proposal_id, bbox, score, crop_key, class, candidates)| {
                let class = to_class(&class)?;
                let mut snapshots = Vec::new();
                for candidate in candidates.as_array().map(Vec::as_slice).unwrap_or(&[]) {
                    snapshots.push(
                        serde_json::from_value::<CandidateSnapshot>(candidate.clone())
                            .map_err(stored_snapshot_failure)?,
                    );
                }
                Ok(StoredDetection {
                    id,
                    proposal_id,
                    bbox,
                    score,
                    crop_key,
                    class,
                    candidates: snapshots,
                })
            },
        )
        .collect()
}

pub(crate) fn to_class(value: &str) -> Result<MatchClass, ApiError> {
    match value {
        "matched" => Ok(MatchClass::Matched),
        "ambiguous" => Ok(MatchClass::Ambiguous),
        "unknown" => Ok(MatchClass::Unknown),
        _ => Err(ApiError::internal()),
    }
}
