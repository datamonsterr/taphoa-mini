//! Manifest registration, temporary frame uploads, and staged enrollment status.
use crate::{
    ApiError, ApiResult, AppState,
    auth::{Action, Actor},
    catalog::{model::path_id, products::pool},
    error::ValidJson,
    idempotency::{self, Idempotent},
};
use axum::{
    Json, Router,
    body::Bytes,
    extract::{DefaultBodyLimit, Path, State},
    http::{HeaderMap, StatusCode, header},
    response::{IntoResponse, Response},
    routing::{get, post, put},
};
use chrono::{DateTime, Duration, Utc};
use serde::{Deserialize, Serialize};
use serde_json::Value;
use sha2::{Digest, Sha256};
use sqlx::PgConnection;
use tower_http::limit::RequestBodyLimitLayer;
use uuid::Uuid;

const IMPORTS: &str = "/v1/recognition/imports";
const MAX_FRAME_BYTES: i32 = 1_048_576;
const MAX_IMPORT_BYTES: i32 = 16_777_216;
const MAX_UPLOAD_BODY_BYTES: usize = MAX_FRAME_BYTES as usize + 1024;

pub(crate) fn router() -> Router<AppState> {
    Router::new()
        .route(IMPORTS, post(create))
        .route("/v1/recognition/imports/{id}", get(get_status))
        .route(
            "/v1/recognition/imports/{id}/frames/{ordinal}",
            put(upload)
                .layer::<_, std::convert::Infallible>(DefaultBodyLimit::max(MAX_UPLOAD_BODY_BYTES))
                .layer(RequestBodyLimitLayer::new(MAX_UPLOAD_BODY_BYTES)),
        )
}

#[derive(Deserialize)]
struct Manifest {
    id: Uuid,
    capture_ms: i32,
    frames: Vec<ManifestFrame>,
}

#[derive(Deserialize)]
struct ManifestFrame {
    ordinal: i16,
    timestamp_ms: i32,
    bbox: [f32; 4],
    bytes: i32,
    sha256: String,
}

impl Manifest {
    fn validate(&mut self) -> ApiResult<()> {
        if !(1..=20_000).contains(&self.capture_ms) || !(3..=15).contains(&self.frames.len()) {
            return Err(ApiError::validation_failed(
                "expected capture_ms within 1 to 20000 and 3 to 15 frames",
            ));
        }
        for (index, frame) in self.frames.iter_mut().enumerate() {
            if frame.ordinal != index as i16 {
                return Err(ApiError::validation_failed(
                    "expected contiguous frame ordinals",
                ));
            }
            if !(1..=MAX_FRAME_BYTES).contains(&frame.bytes) {
                return Err(ApiError::validation_failed("invalid frame byte count"));
            }
            if !(0..=self.capture_ms).contains(&frame.timestamp_ms) {
                return Err(ApiError::validation_failed("invalid frame timestamp"));
            }
            if frame.sha256.len() != 64 || !frame.sha256.bytes().all(|b| b.is_ascii_hexdigit()) {
                return Err(ApiError::validation_failed("invalid frame sha256"));
            }
            let [x, y, w, h] = frame.bbox;
            if !frame.bbox.iter().all(|value| value.is_finite())
                || x < 0.0
                || y < 0.0
                || w <= 0.0
                || h <= 0.0
                || x + w > 1.001
                || y + h > 1.001
            {
                return Err(ApiError::validation_failed("invalid frame bbox"));
            }
            frame.sha256.make_ascii_lowercase();
        }
        if self.frames.iter().map(|frame| frame.bytes).sum::<i32>() > MAX_IMPORT_BYTES {
            return Err(ApiError::validation_failed("import exceeds 16 MiB"));
        }
        Ok(())
    }
}

#[derive(Serialize, sqlx::FromRow)]
struct ImportStatus {
    id: Uuid,
    state: String,
    product_id: Option<Uuid>,
    frame_count: i16,
    uploaded_frames: i64,
    published_model_key: Option<String>,
    published_epoch: Option<i64>,
    suggest_only: bool,
    error_code: Option<String>,
    expires_at: DateTime<Utc>,
    created_at: DateTime<Utc>,
    updated_at: DateTime<Utc>,
    purge_status: String,
    media_purged_at: Option<DateTime<Utc>>,
    purge_attempts: i32,
    purge_error: Option<String>,
}

#[derive(Serialize, sqlx::FromRow)]
struct FrameStatus {
    ordinal: i16,
    bytes: i32,
    sha256: String,
    uploaded_at: Option<DateTime<Utc>>,
}

#[derive(Serialize)]
struct UploadSlot {
    #[serde(flatten)]
    frame: FrameStatus,
    upload_path: String,
}

#[derive(Serialize)]
struct CreatedImport {
    #[serde(flatten)]
    status: ImportStatus,
    upload_slots: Vec<UploadSlot>,
}

async fn load_status(conn: &mut PgConnection, store_id: Uuid, id: Uuid) -> ApiResult<ImportStatus> {
    sqlx::query_as(
        "SELECT i.id, i.state, i.product_id, i.frame_count, i.published_model_key, i.published_epoch,
                i.suggest_only, i.error_code, i.expires_at, i.created_at, i.updated_at,
                i.media_purged_at, i.purge_attempts, i.purge_error,
                (SELECT count(*) FROM recognition_import_frames f
                 WHERE f.store_id = i.store_id AND f.import_id = i.id AND f.uploaded_at IS NOT NULL)
                 AS uploaded_frames,
                CASE WHEN i.media_purged_at IS NOT NULL THEN 'purged'
                     WHEN i.purge_error IS NOT NULL THEN 'failed' ELSE 'pending' END AS purge_status
         FROM recognition_imports i WHERE i.store_id = $1 AND i.id = $2",
    )
    .bind(store_id)
    .bind(id)
    .fetch_optional(conn)
    .await?
    .ok_or_else(ApiError::not_found)
}

async fn create(
    State(state): State<AppState>,
    actor: Actor,
    ValidJson(value): ValidJson<Value>,
) -> ApiResult<Response> {
    actor.require(Action::EnrollProduct)?;
    let hash = idempotency::request_hash(&value);
    let mut manifest: Manifest = serde_json::from_value(value)
        .map_err(|_| ApiError::validation_failed("invalid manifest"))?;
    manifest.validate()?;
    let id = manifest.id;
    let store_id = actor.store_id;
    let mut tx = pool(&state)?.begin().await?;
    let created = sqlx::query(
        "INSERT INTO recognition_imports
         (store_id, id, actor_id, request_hash, capture_ms, frame_count, state, expires_at)
         VALUES ($1, $2, $3, $4, $5, $6, 'uploading', $7)
         ON CONFLICT (store_id, id) DO NOTHING",
    )
    .bind(store_id)
    .bind(id)
    .bind(actor.member_id)
    .bind(&hash[..])
    .bind(manifest.capture_ms)
    .bind(manifest.frames.len() as i16)
    .bind(state.clock.now() + Duration::hours(24))
    .execute(&mut *tx)
    .await?
    .rows_affected()
        == 1;

    if created {
        for frame in manifest.frames {
            let key = format!("imports-temp/{store_id}/{id}/{}", frame.ordinal);
            sqlx::query(
                "INSERT INTO recognition_import_frames
                 (store_id, import_id, ordinal, object_key, sha256, bytes, capture_offset_ms, bbox)
                 VALUES ($1, $2, $3, $4, $5, $6, $7, $8)",
            )
            .bind(store_id)
            .bind(id)
            .bind(frame.ordinal)
            .bind(key)
            .bind(frame.sha256)
            .bind(frame.bytes)
            .bind(frame.timestamp_ms)
            .bind(&frame.bbox[..])
            .execute(&mut *tx)
            .await?;
        }
    } else {
        let stored: Vec<u8> = sqlx::query_scalar(
            "SELECT request_hash FROM recognition_imports WHERE store_id = $1 AND id = $2 FOR UPDATE",
        )
        .bind(store_id)
        .bind(id)
        .fetch_optional(&mut *tx)
        .await?
        .ok_or_else(ApiError::not_found)?;
        idempotency::check(&stored, &hash)?;
    }

    let status = load_status(&mut tx, store_id, id).await?;
    let frames: Vec<FrameStatus> = sqlx::query_as(
        "SELECT ordinal, bytes, sha256, uploaded_at FROM recognition_import_frames
         WHERE store_id = $1 AND import_id = $2 ORDER BY ordinal",
    )
    .bind(store_id)
    .bind(id)
    .fetch_all(&mut *tx)
    .await?;
    tx.commit().await?;
    let upload_slots = frames
        .into_iter()
        .map(|frame| UploadSlot {
            upload_path: format!("{IMPORTS}/{id}/frames/{}", frame.ordinal),
            frame,
        })
        .collect();
    let body = CreatedImport {
        status,
        upload_slots,
    };
    Ok(if created {
        Idempotent::Created(body)
    } else {
        Idempotent::Replay(body)
    }
    .into_response())
}

async fn get_status(
    State(state): State<AppState>,
    actor: Actor,
    Path(id): Path<String>,
) -> ApiResult<Json<ImportStatus>> {
    let id = path_id(&id)?;
    let mut conn = pool(&state)?.acquire().await?;
    Ok(Json(load_status(&mut conn, actor.store_id, id).await?))
}

#[derive(sqlx::FromRow)]
struct UploadFrame {
    state: String,
    expires_at: DateTime<Utc>,
    bytes: i32,
    sha256: String,
    object_key: String,
}

#[derive(Serialize)]
struct UploadedFrame {
    import_id: Uuid,
    ordinal: i16,
    bytes: i32,
    sha256: String,
    uploaded_at: DateTime<Utc>,
}

async fn upload(
    State(state): State<AppState>,
    actor: Actor,
    Path((id, ordinal)): Path<(String, String)>,
    headers: HeaderMap,
    bytes: Bytes,
) -> ApiResult<Json<UploadedFrame>> {
    actor.require(Action::EnrollProduct)?;
    if bytes.len() > MAX_FRAME_BYTES as usize {
        return Err(ApiError::payload_too_large());
    }
    let id = path_id(&id)?;
    let ordinal: i16 = ordinal.parse().map_err(|_| ApiError::not_found())?;
    let mut tx = pool(&state)?.begin().await?;
    // Parallel frame uploads can share this lock. Queueing or expiring the import waits
    // until the object write and its upload marker both finish.
    let frame: UploadFrame = sqlx::query_as(
        "SELECT i.state, i.expires_at, f.bytes, f.sha256, f.object_key
         FROM recognition_imports i JOIN recognition_import_frames f
         ON f.store_id = i.store_id AND f.import_id = i.id
         WHERE i.store_id = $1 AND i.id = $2 AND f.ordinal = $3 FOR SHARE OF i",
    )
    .bind(actor.store_id)
    .bind(id)
    .bind(ordinal)
    .fetch_optional(&mut *tx)
    .await?
    .ok_or_else(ApiError::not_found)?;
    if frame.expires_at <= state.clock.now() {
        return Err(ApiError::gone());
    }
    if frame.state != "uploading" {
        return Err(import_conflict());
    }
    if bytes.len() != frame.bytes as usize {
        return Err(ApiError::validation_failed(
            "frame size does not match manifest",
        ));
    }
    if hex::encode(Sha256::digest(&bytes)) != frame.sha256 {
        return Err(ApiError::new(
            StatusCode::UNPROCESSABLE_ENTITY,
            "checksum_mismatch",
            "frame sha256 does not match manifest",
        ));
    }
    let storage = state
        .temp_storage
        .as_ref()
        .ok_or_else(ApiError::unavailable)?;
    let content_type = headers
        .get(header::CONTENT_TYPE)
        .and_then(|value| value.to_str().ok())
        .unwrap_or("application/octet-stream");
    storage
        .put(&frame.object_key, content_type, bytes.to_vec())
        .await
        .map_err(|_| ApiError::unavailable())?;
    let uploaded_at = sqlx::query_scalar(
        "UPDATE recognition_import_frames SET uploaded_at = COALESCE(uploaded_at, now())
         WHERE store_id = $1 AND import_id = $2 AND ordinal = $3 RETURNING uploaded_at",
    )
    .bind(actor.store_id)
    .bind(id)
    .bind(ordinal)
    .fetch_one(&mut *tx)
    .await?;
    tx.commit().await?;
    Ok(Json(UploadedFrame {
        import_id: id,
        ordinal,
        bytes: frame.bytes,
        sha256: frame.sha256,
        uploaded_at,
    }))
}

fn import_conflict() -> ApiError {
    ApiError::conflict(
        "recognition_import_conflict",
        "recognition import is not available for this operation",
    )
}

pub(crate) async fn load_for_enrollment(
    state: &AppState,
    store_id: Uuid,
    id: Uuid,
) -> ApiResult<i16> {
    let mut conn = pool(state)?.acquire().await?;
    let status = load_status(&mut conn, store_id, id).await?;
    if status.state != "uploading"
        || status.product_id.is_some()
        || status.expires_at <= state.clock.now()
        || status.uploaded_frames != i64::from(status.frame_count)
    {
        return Err(import_conflict());
    }
    Ok(status.frame_count)
}

pub(crate) async fn first_frame(
    state: &AppState,
    store_id: Uuid,
    id: Uuid,
) -> ApiResult<(Vec<u8>, [f32; 4])> {
    let (object_key, bbox): (String, Vec<f32>) = sqlx::query_as(
        "SELECT object_key, bbox FROM recognition_import_frames
         WHERE store_id = $1 AND import_id = $2 AND ordinal = 0 AND uploaded_at IS NOT NULL",
    )
    .bind(store_id)
    .bind(id)
    .fetch_optional(pool(state)?)
    .await?
    .ok_or_else(import_conflict)?;
    let bbox = bbox.try_into().map_err(|_| ApiError::internal())?;
    let storage = state
        .temp_storage
        .as_ref()
        .ok_or_else(ApiError::unavailable)?;
    let bytes = storage
        .get(&object_key)
        .await
        .map_err(|_| ApiError::unavailable())?;
    Ok((bytes, bbox))
}

pub(crate) async fn queue(
    conn: &mut PgConnection,
    store_id: Uuid,
    id: Uuid,
    product_id: Uuid,
    now: DateTime<Utc>,
) -> ApiResult<()> {
    let updated = sqlx::query(
        "UPDATE recognition_imports SET product_id = $1, state = 'queued',
                run_after = now(), updated_at = now()
         WHERE store_id = $2 AND id = $3 AND state = 'uploading' AND product_id IS NULL
           AND expires_at > $4",
    )
    .bind(product_id)
    .bind(store_id)
    .bind(id)
    .bind(now)
    .execute(&mut *conn)
    .await?
    .rows_affected();
    if updated != 1 {
        return Err(import_conflict());
    }
    sqlx::query("SELECT pg_notify('recognition_imports', $1)")
        .bind(id.to_string())
        .execute(conn)
        .await?;
    Ok(())
}
