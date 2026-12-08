use super::*;
use crate::{
    AppState,
    receipts::mapping::CANDIDATE_PREFILTER_SQL,
    recognition::{
        classify::{GalleryAcceptance, MatchClass},
        service::{self, BlockedDetection, CandidateDisplay, RatedDetection},
    },
    vector::{ScanSearch, VectorHit, VectorIndex},
};
use sqlx::PgPool;
use std::{collections::HashMap, time::Instant};
use taphoa_recognition::{crop::crop_with_padding, ocr::ReceiptOptions, work::WorkControl};

const TOP_K: usize = 8;
const VISUAL_K: usize = 5;
const ENRICHMENT_BUDGET: Duration = Duration::from_millis(200);
const PERSIST_RESERVE: Duration = Duration::from_millis(500);

impl System1 {
    pub(in crate::recognition) fn basket_gate(
        &self,
        model: &str,
        detections: &[BlockedDetection],
        search: &ScanSearch,
    ) -> bool {
        let pairs = || {
            search
                .hits
                .iter()
                .map(|hits| [hits.first(), hits.get(1)].map(|hit| hit.map(|hit| hit.similarity)))
        };
        // Use relaxed proposals when the segmenter supplies them. Compare to the
        // normal detector/background cutoffs from the dual-head evaluation.
        let mismatch = detections.iter().zip(pairs()).any(|(detection, [top, _])| {
            let sim = top.unwrap_or_default();
            detection.score >= 0.25 && sim >= 0.35 && (detection.score < 0.50 || sim < 0.48)
        });
        should_escalate(pairs(), self.high_for(model), mismatch)
    }

    pub(in crate::recognition) async fn rerank_scan(
        &self,
        inputs: ScanInputs<'_>,
        detections: &mut Vec<RatedDetection>,
    ) -> (ScanEscalation, Vec<RatedDetection>) {
        let mut report = ScanEscalation {
            api_provider: self.provider.kind(),
            ..ScanEscalation::default()
        };
        let mut rejected = Vec::new();
        let now = Instant::now();
        let deadline = crate::inference::current_deadline()
            .and_then(|deadline| deadline.checked_sub(PERSIST_RESERVE))
            .map_or(now + self.timeout, |request| {
                request.min(now + self.timeout)
            });
        if now >= deadline {
            report.fallback_reason = Some(Failure::RequestDeadline);
            return (report, rejected);
        }

        let rerank = async {
            let (basket, shortlist) = prepare(&inputs, detections, deadline).await?;
            if Instant::now() >= deadline {
                return Err(Failure::Timeout);
            }
            let reserved = tokio::time::timeout_at(
                deadline.into(),
                reserve_budget(
                    inputs.pool,
                    chrono::Utc::now().date_naive(),
                    self.daily_calls,
                ),
            )
            .await
            .map_err(|_| Failure::Timeout)?
            .map_err(|error| {
                tracing::warn!(%error, "System-1 daily budget unavailable");
                Failure::BudgetUnavailable
            })?;
            if !reserved {
                return Err(Failure::BudgetExhausted);
            }
            if Instant::now() >= deadline {
                return Err(Failure::Timeout);
            }
            report.escalated = true;
            report.estimated_cost_usd = self.estimated_cost_usd;
            let started = Instant::now();
            let answers = tokio::time::timeout_at(deadline.into(), self.provider.rerank(&basket))
                .await
                .unwrap_or(Err(Failure::Timeout));
            report.api_latency_ms = Some(started.elapsed().as_millis() as u64);
            let answers = answers?;
            if answers.len() != basket.items.len() {
                return Err(Failure::InvalidResponse);
            }
            Ok((basket.items, shortlist, answers))
        };

        // Local OCR and catalog lookup share the same deadline
        // as HTTP. The inner timeout records HTTP latency even on failure.
        match rerank.await {
            Ok((items, shortlist, answers)) => {
                let mut foreground = vec![true; detections.len()];
                for ((item, candidates), answer) in items.into_iter().zip(shortlist).zip(answers) {
                    let detection = &mut detections[item.position];
                    foreground[item.position] =
                        apply_answer(detection, candidates, answer, inputs.gallery);
                }
                *detections = std::mem::take(detections)
                    .into_iter()
                    .zip(foreground)
                    .filter_map(|(detection, keep)| {
                        if keep {
                            Some(detection)
                        } else {
                            rejected.push(detection);
                            None
                        }
                    })
                    .collect();
            }
            Err(reason) => report.fallback_reason = Some(reason),
        }
        (report, rejected)
    }

    pub(in crate::recognition) fn skipped(&self) -> ScanEscalation {
        ScanEscalation {
            api_provider: self.provider.kind(),
            ..ScanEscalation::default()
        }
    }
}

pub(in crate::recognition) fn apply_answer(
    detection: &mut RatedDetection,
    candidates: Vec<CandidateDisplay>,
    answer: Answer,
    gallery: &HashMap<Uuid, GalleryAcceptance>,
) -> bool {
    if answer.foreground < 0.50 {
        let strong_local = detection.class == MatchClass::Matched
            || (detection.score >= 0.50 && detection.system1_top_sim >= 0.48);
        if strong_local {
            detection.ask_system1_confirmation();
        }
        return strong_local;
    }
    if let Some(chosen) = answer.choice
        && let Some(candidate) = candidates
            .into_iter()
            .find(|candidate| candidate.snapshot.product_id == chosen)
    {
        let class = if candidate.snapshot.similarity <= 0.0
            || gallery.get(&chosen).is_some_and(|sku| sku.suggest_only)
        {
            MatchClass::Ambiguous
        } else {
            MatchClass::Matched
        };
        detection.apply_system1_choice(candidate, class);
    }
    true
}

pub(in crate::recognition) struct ScanInputs<'a> {
    pub state: &'a AppState,
    pub pool: &'a PgPool,
    pub store: Uuid,
    pub model: &'a str,
    pub index: &'a dyn VectorIndex,
    pub image: Arc<RgbImage>,
    pub gallery: &'a HashMap<Uuid, GalleryAcceptance>,
}

async fn prepare(
    inputs: &ScanInputs<'_>,
    detections: &[RatedDetection],
    deadline: Instant,
) -> Result<(Basket, Vec<Vec<CandidateDisplay>>), Failure> {
    let image = inputs.image.clone();
    let boxes: Vec<_> = detections.iter().map(|detection| detection.bbox).collect();
    let embed: Vec<_> = detections
        .iter()
        .map(|detection| detection.embedding.as_slice())
        .collect();
    let images = crate::inference::spawn_blocking(move || {
        let scene = square_jpeg(&image, 512).ok()?;
        let (width, height) = (image.width() as f32, image.height() as f32);
        let mut items = Vec::new();
        for (position, [x, y, w, h]) in boxes.into_iter().enumerate() {
            if Instant::now() >= deadline {
                return None;
            }
            if let Some(crop) = crop_with_padding(&image, [x, y, w, h], 0.) {
                items.push(BasketItem {
                    position,
                    jpeg: square_jpeg(&crop, 384).ok()?,
                    bbox: [x / width, y / height, (x + w) / width, (y + h) / height]
                        .map(|part| part.clamp(0., 1.)),
                    ocr_hint: String::new(),
                    candidates: Vec::new(),
                });
            }
        }
        (!items.is_empty()).then_some(Basket { scene, items })
    });

    let work = async {
        let boxes = detections.iter().map(|detection| detection.bbox).collect();
        let enrichment = deadline.min(Instant::now() + ENRICHMENT_BUDGET);
        let (basket, hits, text) = tokio::join!(
            images,
            tokio::time::timeout_at(
                enrichment.into(),
                inputs
                    .index
                    .search_batch(inputs.store, inputs.model, &embed, TOP_K),
            ),
            ocr_shortlist(inputs, boxes, enrichment),
        );
        let mut basket = basket.ok().flatten().ok_or(Failure::PreparationFailed)?;
        let hits = hits.ok().and_then(Result::ok).unwrap_or_default();
        let ids = hits
            .iter()
            .flatten()
            .chain(text.hits.values().flatten())
            .map(|hit| hit.product_id)
            .collect();
        let lookup_deadline = deadline.min(Instant::now() + ENRICHMENT_BUDGET);
        let meta = tokio::time::timeout_at(
            lookup_deadline.into(),
            service::product_metadata(inputs.pool, inputs.store, ids),
        )
        .await
        .ok()
        .and_then(Result::ok)
        .unwrap_or_default();
        let shortlist = basket
            .items
            .iter_mut()
            .map(|item| {
                let position = item.position;
                let original = &detections[position].candidates;
                let visual = service::candidate_displays(
                    hits.get(position).map_or(&[], Vec::as_slice),
                    &meta,
                );
                let ocr = service::candidate_displays(
                    text.hits.get(&position).map_or(&[], Vec::as_slice),
                    &meta,
                );
                let mut augmented = Vec::<CandidateDisplay>::new();
                let mut add = |source: &[CandidateDisplay], count| {
                    let mut added = 0;
                    for candidate in source {
                        if augmented.len() == TOP_K || added == count {
                            break;
                        }
                        if !augmented.iter().any(|existing| {
                            existing.snapshot.product_id == candidate.snapshot.product_id
                        }) {
                            augmented.push(candidate.clone());
                            added += 1;
                        }
                    }
                };
                add(original, VISUAL_K);
                add(&visual, VISUAL_K.saturating_sub(original.len()));
                add(&ocr, TOP_K - VISUAL_K);
                add(original, TOP_K);
                add(&visual, TOP_K);
                item.ocr_hint = text.hint(position).to_owned();
                item.candidates = augmented
                    .iter()
                    .map(|candidate| Choice {
                        id: candidate.snapshot.product_id,
                        name: candidate
                            .snapshot
                            .name
                            .as_deref()
                            .unwrap_or("Unnamed product")
                            .chars()
                            .take(160)
                            .collect(),
                    })
                    .collect();
                augmented
            })
            .collect();
        Ok((basket, shortlist))
    };
    tokio::time::timeout_at(deadline.into(), work)
        .await
        .unwrap_or(Err(Failure::Timeout))
}

#[derive(Default)]
struct TextEvidence {
    hints: Vec<String>,
    hits: HashMap<usize, Vec<VectorHit>>,
}

impl TextEvidence {
    fn hint(&self, position: usize) -> &str {
        self.hints.get(position).map_or("", String::as_str)
    }
}

async fn ocr_shortlist(
    inputs: &ScanInputs<'_>,
    boxes: Vec<[f32; 4]>,
    deadline: Instant,
) -> TextEvidence {
    let work = async {
        let ocr = inputs.state.model_receipt_ocr().await.ok()??;
        let permit = inputs
            .state
            .inference_slots
            .clone()
            .try_acquire_owned()
            .ok()?;
        let permit = crate::inference::admit(permit);
        let image = inputs.image.clone();
        let hints: Vec<String> = crate::inference::spawn_blocking(move || {
            let _permit = permit;
            let control = WorkControl::new(deadline);
            let mut options = ReceiptOptions::bounded();
            options.control = Some(&control);
            boxes
                .into_iter()
                .take_while(|_| control.check().is_ok())
                .map(|bbox| {
                    crop_with_padding(&image, bbox, 0.)
                        .and_then(|crop| square_jpeg(&crop, 640).ok())
                        .and_then(|jpeg| ocr.read_lines_with_options(&jpeg, Some(&options)).ok())
                        .map(|lines| {
                            lines
                                .into_iter()
                                .map(|line| line.text)
                                .collect::<Vec<_>>()
                                .join(" ")
                        })
                        .unwrap_or_default()
                        .chars()
                        .take(256)
                        .collect()
                })
                .collect()
        })
        .await
        .ok()?;
        let mut evidence = TextEvidence {
            hints,
            ..TextEvidence::default()
        };
        if evidence.hints.iter().any(|hint| !hint.trim().is_empty()) {
            let hits: Vec<(i64, Uuid, f32)> = sqlx::query_as(sqlx::AssertSqlSafe(format!(
                "SELECT line_index, product_id, similarity FROM ({CANDIDATE_PREFILTER_SQL}) AS hits WHERE similarity > 0.25"
            )))
            .bind(inputs.store)
            .bind(&evidence.hints)
            .fetch_all(inputs.pool)
            .await.ok()?;
            for (position, product_id, _) in hits {
                // Text score is not a visual similarity.
                evidence
                    .hits
                    .entry(position as usize)
                    .or_default()
                    .push(VectorHit {
                        product_id,
                        similarity: 0.0,
                    });
            }
        }
        Some(evidence)
    };
    tokio::time::timeout_at(deadline.into(), work)
        .await
        .ok()
        .flatten()
        .unwrap_or_default()
}
