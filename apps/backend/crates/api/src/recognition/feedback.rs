//! Canonical recognition edits and transactional checkout feedback.
use crate::{ApiError, ApiResult};
use chrono::{DateTime, Utc};
use serde::{Deserialize, Serialize};
use sqlx::{PgConnection, PgPool, Postgres, Transaction};
use std::collections::{HashMap, HashSet};
use uuid::Uuid;

#[derive(Debug, Clone, Copy, Default, PartialEq, Eq, Deserialize, Serialize, sqlx::Type)]
#[serde(rename_all = "snake_case")]
#[sqlx(type_name = "text", rename_all = "snake_case")]
pub enum FeedbackSource {
    #[default]
    UiEdit,
    VoiceGlm,
    Checkout,
    System,
}

#[derive(Debug, Clone, Copy, PartialEq, Eq, Deserialize, Serialize, sqlx::Type)]
#[serde(rename_all = "snake_case")]
#[sqlx(type_name = "text", rename_all = "snake_case")]
pub enum FeedbackOp {
    SwapSku,
    RemoveFp,
    AddMissed,
    Undo,
    CheckoutConfirm,
    CheckoutVoid,
}

impl FeedbackOp {
    pub const fn weight(self) -> f32 {
        match self {
            Self::SwapSku | Self::RemoveFp | Self::AddMissed => 1.0,
            Self::Undo | Self::CheckoutVoid => 0.0,
            Self::CheckoutConfirm => 0.1,
        }
    }
}

#[derive(Debug, Deserialize)]
pub struct FeedbackInput {
    #[serde(skip)]
    pub scan_id: Uuid,
    pub event_id: Uuid,
    pub cart_id: Option<Uuid>,
    pub cart_revision: i32,
    pub op: FeedbackOp,
    #[serde(skip)]
    pub source: FeedbackSource,
    pub proposal_id: Option<Uuid>,
    pub from_product_id: Option<Uuid>,
    pub to_product_id: Option<Uuid>,
    pub bbox: Option<[f32; 4]>,
    pub reason: Option<String>,
    pub target_event_id: Option<Uuid>,
}

#[derive(Debug, Clone, Serialize, sqlx::FromRow)]
pub struct FeedbackEvent {
    pub store_id: Uuid,
    pub event_id: Uuid,
    pub scan_id: Uuid,
    pub proposal_id: Option<Uuid>,
    pub cart_id: Option<Uuid>,
    pub cart_revision: i32,
    pub sale_id: Option<Uuid>,
    pub actor_id: Uuid,
    pub source: FeedbackSource,
    pub op: FeedbackOp,
    pub reason: Option<String>,
    pub from_product_id: Option<Uuid>,
    pub to_product_id: Option<Uuid>,
    pub bbox: Option<Vec<f32>>,
    pub weight: f32,
    pub target_event_id: Option<Uuid>,
    pub created_at: DateTime<Utc>,
    pub expires_at: DateTime<Utc>,
}

impl FeedbackEvent {
    fn order(&self) -> (i32, DateTime<Utc>, Uuid) {
        (self.cart_revision, self.created_at, self.event_id)
    }
}

#[derive(Debug, Serialize)]
pub struct RecordedFeedback {
    #[serde(flatten)]
    pub event: FeedbackEvent,
    pub replayed: bool,
}

/// Shared write path for direct edits and confirmed voice edits. Checkouts are written
/// by the sales transaction, which owns the sale identity.
pub async fn record_feedback_event(
    conn: &mut PgConnection,
    store_id: Uuid,
    actor_id: Uuid,
    input: FeedbackInput,
) -> ApiResult<RecordedFeedback> {
    let find = || {
        sqlx::query_as(
            "SELECT * FROM recognition_feedback_events WHERE store_id = $1 AND event_id = $2",
        )
        .bind(store_id)
        .bind(input.event_id)
    };
    let replay = |event: FeedbackEvent| {
        if (event.scan_id, event.actor_id, event.op) != (input.scan_id, actor_id, input.op) {
            return Err(ApiError::conflict(
                "feedback_event_conflict",
                "event_id is already used for another scan, actor, or operation",
            ));
        }
        Ok(RecordedFeedback {
            event,
            replayed: true,
        })
    };
    let existing = find()
        .fetch_optional(&mut *conn)
        .await?
        .map(replay)
        .transpose()?;
    if input.source == FeedbackSource::Checkout
        || matches!(
            input.op,
            FeedbackOp::CheckoutConfirm | FeedbackOp::CheckoutVoid
        )
    {
        return Err(ApiError::validation_failed(
            "checkout feedback requires a sale",
        ));
    }
    // Retries still succeed after the catalog or observation has been purged.
    if let Some(existing) = existing {
        return Ok(existing);
    }
    if input.target_event_id.is_some() && input.op != FeedbackOp::Undo {
        return Err(ApiError::validation_failed("target_event_id requires undo"));
    }
    if input.cart_revision < 0
        || input
            .bbox
            .is_some_and(|bbox| bbox.iter().any(|v| !v.is_finite()))
    {
        return Err(ApiError::validation_failed("invalid cart_revision or bbox"));
    }

    let valid: bool = sqlx::query_scalar(
        "SELECT EXISTS (SELECT 1 FROM scans WHERE store_id = $1 AND id = $2)
           AND ($3::uuid IS NULL OR EXISTS (SELECT 1 FROM products WHERE store_id = $1 AND id = $3))
           AND ($4::uuid IS NULL OR EXISTS (SELECT 1 FROM products WHERE store_id = $1 AND id = $4))
           AND ($5::uuid IS NULL OR EXISTS (
               SELECT 1 FROM recognition_observations
               WHERE store_id = $1 AND scan_id = $2 AND proposal_id = $5 AND expires_at > now()))",
    )
    .bind(store_id)
    .bind(input.scan_id)
    .bind(input.from_product_id)
    .bind(input.to_product_id)
    .bind(input.proposal_id)
    .fetch_one(&mut *conn)
    .await?;
    if !valid {
        return Err(ApiError::not_found());
    }
    if let Some(target) = input.target_event_id {
        let same_cart: bool = sqlx::query_scalar(
            "SELECT EXISTS (SELECT 1 FROM recognition_feedback_events
             WHERE store_id = $1 AND event_id = $2 AND scan_id = $3
               AND cart_id IS NOT DISTINCT FROM $4 AND expires_at > now())",
        )
        .bind(store_id)
        .bind(target)
        .bind(input.scan_id)
        .bind(input.cart_id)
        .fetch_one(&mut *conn)
        .await?;
        if !same_cart {
            return Err(ApiError::validation_failed(
                "undo target must belong to the scan and cart",
            ));
        }
    }

    let event = sqlx::query_as(
        "INSERT INTO recognition_feedback_events
            (store_id, event_id, scan_id, proposal_id, cart_id, cart_revision, actor_id, source,
             op, reason, from_product_id, to_product_id, bbox, weight, target_event_id)
         VALUES ($1, $2, $3, $4, $5, $6, $7, $8, $9, $10, $11, $12, $13, $14, $15)
         ON CONFLICT (store_id, event_id) DO NOTHING RETURNING *",
    )
    .bind(store_id)
    .bind(input.event_id)
    .bind(input.scan_id)
    .bind(input.proposal_id)
    .bind(input.cart_id)
    .bind(input.cart_revision)
    .bind(actor_id)
    .bind(input.source)
    .bind(input.op)
    .bind(input.reason)
    .bind(input.from_product_id)
    .bind(input.to_product_id)
    .bind(input.bbox.as_ref().map(<[f32; 4]>::as_slice))
    .bind(input.op.weight())
    .bind(input.target_event_id)
    .fetch_optional(&mut *conn)
    .await?;

    match event {
        Some(event) => Ok(RecordedFeedback {
            event,
            replayed: false,
        }),
        None => {
            // The conflicting insert is visible to this statement after it commits.
            replay(find().fetch_one(conn).await?)
        }
    }
}

#[derive(Debug, Clone)]
pub struct EffectiveLabel {
    pub event: FeedbackEvent,
}

#[derive(Clone, Copy, PartialEq, Eq, Hash)]
enum Target {
    Proposal(Uuid),
    Bbox([u32; 4]),
    Unlocalized(Uuid),
}

fn target(event: &FeedbackEvent) -> Option<Target> {
    if let Some(proposal) = event.proposal_id {
        return Some(Target::Proposal(proposal));
    }
    if let Some(bbox) = event.bbox.as_deref() {
        let coordinates = <[f32; 4]>::try_from(bbox).ok()?;
        return Some(Target::Bbox(
            coordinates.map(|v| if v == 0.0 { 0 } else { v.to_bits() }),
        ));
    }
    (event.op == FeedbackOp::AddMissed).then_some(Target::Unlocalized(event.event_id))
}

/// Resolve explicit edit history first, with the latest surviving weak confirmation
/// as a fallback. An unlocalized miss keeps its own basket-level label.
pub fn resolve_effective_feedback(events: &[FeedbackEvent]) -> Vec<EffectiveLabel> {
    use FeedbackOp::*;

    #[derive(Default)]
    struct History<'a> {
        edits: Vec<&'a FeedbackEvent>,
        confirmations: Vec<&'a FeedbackEvent>,
    }

    let voided: HashSet<_> = events
        .iter()
        .filter(|event| event.op == CheckoutVoid)
        .filter_map(|event| Some((event.store_id, event.sale_id?)))
        .collect();
    let mut ordered: Vec<_> = events.iter().collect();
    ordered.sort_unstable_by_key(|event| event.order());

    let mut histories = HashMap::<_, History<'_>>::new();
    let mut labels_by_id = HashMap::new();
    for event in ordered {
        let scope = (event.store_id, event.scan_id, event.cart_id);
        let key = target(event).map(|target| (scope, target));
        match event.op {
            Undo => {
                if let Some(id) = event.target_event_id {
                    if let Some(prior_key) = labels_by_id.get(&(scope, id))
                        && key.is_none_or(|key| key == *prior_key)
                        && let Some(history) = histories.get_mut(prior_key)
                    {
                        history.edits.retain(|edit| edit.event_id != id);
                        history
                            .confirmations
                            .retain(|confirmation| confirmation.event_id != id);
                    }
                } else if let Some(history) = key.and_then(|key| histories.get_mut(&key)) {
                    history.edits.pop();
                }
            }
            CheckoutConfirm
                if event
                    .sale_id
                    .is_none_or(|sale| voided.contains(&(event.store_id, sale))) => {}
            SwapSku | RemoveFp | AddMissed | CheckoutConfirm => {
                if let Some(key) = key {
                    let history = histories.entry(key).or_default();
                    if event.op == CheckoutConfirm {
                        history.confirmations.push(event);
                    } else {
                        history.edits.push(event);
                    }
                    labels_by_id.insert((scope, event.event_id), key);
                }
            }
            CheckoutVoid => {}
        }
    }

    let mut labels: Vec<_> = histories
        .into_values()
        .filter_map(|mut history| history.edits.pop().or_else(|| history.confirmations.pop()))
        .collect();
    labels.sort_unstable_by_key(|event| (event.order(), event.store_id));
    labels
        .into_iter()
        .map(|event| EffectiveLabel {
            event: event.clone(),
        })
        .collect()
}

pub async fn purge_expired_feedback_and_observations(pool: &PgPool) -> Result<(), sqlx::Error> {
    sqlx::query(
        "WITH expired_feedback AS (DELETE FROM recognition_feedback_events WHERE expires_at <= now())
         DELETE FROM recognition_observations WHERE expires_at <= now()",
    )
    .execute(pool)
    .await?;
    Ok(())
}

/// Attribute linked sale lines that kept the top product in the persisted presentation.
pub(crate) async fn record_checkout_confirmations(
    tx: &mut Transaction<'_, Postgres>,
    store_id: Uuid,
    actor_id: Uuid,
    sale_id: Uuid,
    scan_ids: &[Uuid],
    lines: &[(Uuid, Uuid)],
) -> Result<(), sqlx::Error> {
    if lines.is_empty() {
        return Ok(());
    }
    let (detections, products): (Vec<_>, Vec<_>) = lines.iter().copied().unzip();
    sqlx::query(
        "INSERT INTO recognition_feedback_events
            (store_id, event_id, scan_id, proposal_id, sale_id, actor_id, source, op, to_product_id, weight)
         SELECT o.store_id, gen_random_uuid(), o.scan_id, o.proposal_id, $3, $2, 'checkout', 'checkout_confirm',
                line.product_id, $7
         FROM unnest($5::uuid[], $6::uuid[]) WITH ORDINALITY AS line(detection_id, product_id, position)
         JOIN recognition_observations o ON o.store_id = $1 AND o.detection_id = line.detection_id
         WHERE (cardinality($4::uuid[]) = 0 OR o.scan_id = ANY($4))
           AND o.expires_at > now() AND o.presentation IN ('accept', 'ask')
           AND line.product_id::text = o.candidate_features->0->>'product_id'
         ORDER BY line.position
         ON CONFLICT DO NOTHING",
    )
    .bind(store_id)
    .bind(actor_id)
    .bind(sale_id)
    .bind(scan_ids)
    .bind(detections)
    .bind(products)
    .bind(FeedbackOp::CheckoutConfirm.weight())
    .execute(&mut **tx)
    .await?;
    Ok(())
}

pub(crate) async fn record_checkout_void(
    tx: &mut Transaction<'_, Postgres>,
    store_id: Uuid,
    actor_id: Uuid,
    sale_id: Uuid,
) -> Result<(), sqlx::Error> {
    sqlx::query(
        "INSERT INTO recognition_feedback_events
            (store_id, event_id, scan_id, proposal_id, sale_id, actor_id, source, op, to_product_id, weight)
         SELECT store_id, gen_random_uuid(), scan_id, proposal_id, sale_id, $2, 'checkout', 'checkout_void',
                to_product_id, $4
         FROM recognition_feedback_events
         WHERE store_id = $1 AND sale_id = $3 AND op = 'checkout_confirm'
         ON CONFLICT DO NOTHING",
    )
    .bind(store_id)
    .bind(actor_id)
    .bind(sale_id)
    .bind(FeedbackOp::CheckoutVoid.weight())
    .execute(&mut **tx)
    .await?;
    Ok(())
}

#[cfg(test)]
mod tests;
