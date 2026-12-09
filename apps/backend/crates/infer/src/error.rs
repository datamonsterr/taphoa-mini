use axum::http::{StatusCode, header};
use axum::response::{IntoResponse, Response};
use taphoa_recognition::ocr::OcrError;
use taphoa_recognition::wire::*;
use taphoa_recognition::{SegmentError, wire};

#[derive(Debug)]
pub(super) struct Failure(
    pub(super) StatusCode,
    pub(super) &'static str,
    pub(super) String,
);
impl Failure {
    pub(super) fn bad(message: impl ToString) -> Self {
        Self(
            StatusCode::BAD_REQUEST,
            "invalid_input",
            message.to_string(),
        )
    }
    pub(super) fn unsupported(family: &str) -> Self {
        Self(
            StatusCode::NOT_IMPLEMENTED,
            "unsupported",
            format!("{family} is unavailable on this worker"),
        )
    }

    pub(super) fn busy() -> Self {
        Self(
            StatusCode::SERVICE_UNAVAILABLE,
            "busy",
            "inference queue full".into(),
        )
    }
    pub(super) fn timeout() -> Self {
        Self(
            StatusCode::GATEWAY_TIMEOUT,
            "deadline",
            "inference deadline exceeded".into(),
        )
    }
}
impl From<SegmentError> for Failure {
    fn from(e: SegmentError) -> Self {
        match e {
            SegmentError::Cancelled(_) => Self::timeout(),
            SegmentError::InvalidImage(s) => Self::bad(s),
            SegmentError::InvalidPrompt(s) => {
                Self(StatusCode::UNPROCESSABLE_ENTITY, "invalid_prompt", s)
            }
            e => Self(
                StatusCode::INTERNAL_SERVER_ERROR,
                "inference_failed",
                e.to_string(),
            ),
        }
    }
}
impl From<OcrError> for Failure {
    fn from(e: OcrError) -> Self {
        match e {
            OcrError::Cancelled(_) => Self::timeout(),
            OcrError::LimitExceeded(message) => Self(
                StatusCode::UNPROCESSABLE_ENTITY,
                "ocr_work_limit",
                message.into(),
            ),
            OcrError::InvalidImage(s) => Self::bad(s),
            e => Self(
                StatusCode::INTERNAL_SERVER_ERROR,
                "inference_failed",
                e.to_string(),
            ),
        }
    }
}
impl IntoResponse for Failure {
    fn into_response(self) -> Response {
        let mut response = (
            self.0,
            [(header::CONTENT_TYPE, CONTENT_TYPE)],
            wire::encode(&ErrorResponse {
                code: self.1.into(),
                message: self.2,
            })
            .unwrap_or_default(),
        )
            .into_response();
        if self.0 == StatusCode::SERVICE_UNAVAILABLE {
            response
                .headers_mut()
                .insert(header::RETRY_AFTER, "1".parse().unwrap());
        }
        response
    }
}
