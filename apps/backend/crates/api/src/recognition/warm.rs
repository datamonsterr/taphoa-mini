use crate::{
    ApiResult, AppState,
    auth::{Action, Actor},
    model_holder::LoadTiming,
};
use axum::{Json, extract::State};
use serde::Serialize;
use std::time::Duration;

#[derive(Serialize)]
pub struct WarmResponse {
    sam: FamilyTiming,
    dinov2: FamilyTiming,
    ocr: FamilyTiming,
}

#[derive(Serialize)]
struct FamilyTiming {
    #[serde(flatten)]
    timing: LoadTiming,
    backend: &'static str,
}

pub async fn warm(State(state): State<AppState>, actor: Actor) -> ApiResult<Json<WarmResponse>> {
    actor.require(Action::Sell)?;
    crate::ratelimit::enforce(
        &state,
        &format!("recognition_warm:{}:{}", actor.store_id, actor.member_id),
        6,
        Duration::from_secs(60),
        "model warm requests",
    )
    .await?;
    warm_models(&state).await.map(Json)
}

pub(crate) async fn warm_models(state: &AppState) -> ApiResult<WarmResponse> {
    if let Some(remote) = &state.remote_models
        && remote.healthy()
    {
        // Contact the worker so a sleeping container wakes and loads its models now,
        // not on the first scan. Failure is left to the health monitor and breaker.
        let started = std::time::Instant::now();
        if let Err(error) = remote.wake().await {
            tracing::warn!(status = error.status, "remote worker warm request failed");
        }
        let load_ms = started.elapsed().as_millis() as u64;
        let family = || FamilyTiming {
            timing: LoadTiming {
                load_ms,
                already_loaded: true,
            },
            backend: "remote",
        };
        // The edge worker serves neither OCR nor the document signal; those fall back to
        // the local OCR family, which loads lazily. Load it now, not on the first receipt.
        let local_ocr = if remote.ocr_falls_back_locally() {
            warm_ocr(remote.local_state())
                .await
                .map(|(_lease, timing)| timing)
                .inspect_err(|error| {
                    tracing::warn!(status = %error.status, "local OCR warm failed");
                })
                .ok()
        } else {
            None
        };
        let ocr = local_ocr.map_or_else(family, |timing| FamilyTiming {
            timing,
            backend: "local",
        });
        return Ok(WarmResponse {
            sam: family(),
            dinov2: family(),
            ocr,
        });
    }
    let state = state
        .remote_models
        .as_ref()
        .map_or(state, |r| r.local_state());
    let sam = async {
        match &state.models.sam {
            Some(holder) => holder
                .get_with_timing()
                .await
                .map(|(lease, timing)| {
                    (
                        lease.map(|model| {
                            model.clone() as std::sync::Arc<dyn taphoa_recognition::Segmenter>
                        }),
                        timing,
                    )
                })
                .map_err(|_| crate::busy()),
            None => Ok((
                state.model_segmenter().await?.ok_or_else(crate::no_model)?,
                fixed_timing(),
            )),
        }
    };
    let dino = async {
        state
            .embedding_holder()
            .ok_or_else(crate::no_model)?
            .get_with_timing()
            .await
            .map_err(|_| crate::busy())
    };
    let ocr = warm_ocr(state);
    // Keep all leases until every family is ready, including with a very short idle timeout.
    let ((_, sam), (_, dinov2), (_, ocr)) = tokio::try_join!(sam, dino, ocr)?;
    let family = |timing| FamilyTiming {
        timing,
        backend: "local",
    };
    Ok(WarmResponse {
        sam: family(sam),
        dinov2: family(dinov2),
        ocr: family(ocr),
    })
}
async fn warm_ocr(
    state: &AppState,
) -> ApiResult<(
    crate::model_holder::ModelLease<dyn taphoa_recognition::ocr::ReceiptOcr>,
    LoadTiming,
)> {
    match &state.models.ocr {
        Some(holder) => holder
            .get_with_timing()
            .await
            .map(|(lease, timing)| {
                (
                    lease.map(|model| {
                        model.clone() as std::sync::Arc<dyn taphoa_recognition::ocr::ReceiptOcr>
                    }),
                    timing,
                )
            })
            .map_err(|_| crate::busy()),
        None => Ok((
            state
                .model_receipt_ocr()
                .await?
                .ok_or_else(crate::no_model)?,
            fixed_timing(),
        )),
    }
}
fn fixed_timing() -> LoadTiming {
    LoadTiming {
        load_ms: 0,
        already_loaded: true,
    }
}
