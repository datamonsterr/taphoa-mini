use crate::auth::Actor;
use crate::images::{ImageRow, MAX_IMAGE_REQUEST_BYTES};
use crate::recognition::service as pipeline;
use crate::storage::ObjectStore;
use crate::{ApiError, ApiResult, bad_request, multipart_error};
use axum::extract::Multipart;
use axum::extract::multipart::{Field, MultipartRejection};
use axum::http::StatusCode;
use chrono::Utc;
use uuid::Uuid;

pub(super) struct ScanRequest {
    pub(super) image: Option<Vec<u8>>,
    pub(super) image_id: Option<Uuid>,
    pub(super) mode: pipeline::ScanMode,
    pub(super) purpose: pipeline::ScanPurpose,
    pub(super) top_k: u8,
}

/// Field order rules: the inference slot is taken by the caller before the
/// body here is read; exactly one of `image` or `image_id` is required.
pub(super) async fn parse_request(
    multipart: Result<Multipart, MultipartRejection>,
) -> ApiResult<ScanRequest> {
    let mut multipart = multipart.map_err(|_| bad_request())?;
    let mut image: Option<Vec<u8>> = None;
    let mut image_id: Option<Uuid> = None;
    let mut mode = None;
    let mut purpose = None;
    let mut top_k = None;
    while let Some(mut field) = multipart.next_field().await.map_err(multipart_error)? {
        match field.name() {
            Some("image") if image.is_none() && image_id.is_none() => {
                let declared = field.content_type().map(str::to_owned);
                if let Some(value) = &declared
                    && !matches!(
                        declared_mime(value).as_deref(),
                        Some("image/jpeg" | "image/png")
                    )
                {
                    return Err(unsupported_media_type());
                }
                let mut bytes = Vec::new();
                while let Some(chunk) = field.chunk().await.map_err(multipart_error)? {
                    if bytes.len().saturating_add(chunk.len()) > MAX_IMAGE_REQUEST_BYTES {
                        return Err(ApiError::new(
                            StatusCode::PAYLOAD_TOO_LARGE,
                            "payload_too_large",
                            "image upload too large",
                        ));
                    }
                    bytes.extend_from_slice(&chunk);
                }
                if bytes.is_empty() {
                    return Err(bad_request());
                }
                image = Some(bytes);
            }
            Some("image_id") if image_id.is_none() && image.is_none() => {
                image_id = Some(
                    read_text(&mut field, 64)
                        .await?
                        .parse()
                        .map_err(|_| ApiError::validation_failed("image_id must be a UUID"))?,
                );
            }
            Some("mode") if mode.is_none() => {
                mode = Some(
                    pipeline::ScanMode::parse(&read_text(&mut field, 16).await?)
                        .ok_or_else(bad_request)?,
                );
            }
            Some("purpose") if purpose.is_none() => {
                purpose = Some(
                    pipeline::ScanPurpose::parse(&read_text(&mut field, 16).await?)
                        .ok_or_else(bad_request)?,
                );
            }
            Some("top_k") if top_k.is_none() => {
                let parsed: u8 = match read_text(&mut field, 4).await?.parse() {
                    Ok(value) if (1..=5).contains(&value) => value,
                    _ => return Err(top_k_error()),
                };
                top_k = Some(parsed);
            }
            _ => return Err(bad_request()),
        }
    }
    if image.is_none() && image_id.is_none() {
        return Err(bad_request());
    }
    Ok(ScanRequest {
        image,
        image_id,
        mode: mode.unwrap_or(pipeline::ScanMode::Multi),
        purpose: purpose.unwrap_or(pipeline::ScanPurpose::Checkout),
        top_k: top_k.unwrap_or(4),
    })
}

pub(super) fn unsupported_media_type() -> ApiError {
    ApiError::new(
        StatusCode::UNSUPPORTED_MEDIA_TYPE,
        "unsupported_media_type",
        "expected a JPEG or PNG image",
    )
}

fn top_k_error() -> ApiError {
    ApiError::validation_failed("top_k must be between 1 and 5")
}

/// MIME type without parameters, lowercased.
pub(super) fn declared_mime(value: &str) -> Option<String> {
    value
        .split(';')
        .next()
        .map(|part| part.trim().to_ascii_lowercase())
}

pub(super) async fn read_text(field: &mut Field<'_>, limit: usize) -> ApiResult<String> {
    let mut bytes = Vec::new();
    while let Some(chunk) = field.chunk().await.map_err(multipart_error)? {
        if bytes.len().saturating_add(chunk.len()) > limit {
            return Err(bad_request());
        }
        bytes.extend_from_slice(&chunk);
    }
    std::str::from_utf8(&bytes)
        .map(str::to_owned)
        .map_err(|_| bad_request())
}

/// JPEG/PNG magic bytes; other formats belong to `POST /v1/images`.
pub(super) fn sniff_image(bytes: &[u8]) -> Option<(&'static str, &'static str)> {
    match taphoa_recognition::crop::sniff_format(bytes)? {
        image::ImageFormat::Jpeg => Some(("image/jpeg", "jpg")),
        image::ImageFormat::Png => Some(("image/png", "png")),
        _ => None,
    }
}

pub(super) fn unavailable(message: &'static str) -> ApiError {
    ApiError::new(StatusCode::SERVICE_UNAVAILABLE, "unavailable", message)
}

pub(super) fn object_key(extension: &str) -> String {
    format!(
        "images/{}/{}.{}",
        Utc::now().format("%Y/%m"),
        Uuid::new_v4(),
        extension
    )
}

pub(super) async fn record_original(
    storage: &dyn ObjectStore,
    repository: &dyn crate::images::ImageRepository,
    actor: &Actor,
    purpose: pipeline::ScanPurpose,
    bytes: &[u8],
) -> ApiResult<ImageRow> {
    let Some((content_type, extension)) = sniff_image(bytes) else {
        return Err(unsupported_media_type());
    };
    let row = ImageRow {
        id: Uuid::new_v4(),
        object_key: object_key(extension),
        content_type: content_type.into(),
        byte_size: bytes.len() as i64,
        purpose: purpose.as_str().into(),
    };
    storage
        .put(&row.object_key, content_type, bytes.to_vec())
        .await
        .map_err(pipeline::storage_failure)?;
    if let Err(error) = repository.insert(&row, actor).await {
        if let Err(cleanup) = storage.delete(&row.object_key).await {
            tracing::error!(%cleanup, "failed to delete object after image insert failure");
        }
        return Err(pipeline::database_failure(error));
    }
    Ok(row)
}

pub(super) async fn delete_quietly(
    storage: &dyn ObjectStore,
    keys: &[String],
    reason: &'static str,
) {
    for key in keys {
        if let Err(error) = storage.delete(key).await {
            tracing::error!(%error, reason);
        }
    }
}
