use super::super::bandit::{BanditContext, BanditDecision, BanditPolicy, PresentationAction};
use super::partial_views::partial_view_deadline;
use super::scoring::PresentationMetadata;
use crate::AppState;
use crate::auth::Actor;
use crate::model_holder::ModelLease;
use crate::recognition::classify::MatchClass;
use crate::vector::VectorHit;
use image::{GrayImage, RgbImage};
use serde_json::json;
use sqlx::PgPool;
use std::collections::HashMap;
use std::time::{Duration, Instant};
use taphoa_recognition::{Embedder, Segmenter};
use uuid::Uuid;

use super::*;
use crate::vector::InMemoryVectorIndex;
use std::sync::{Arc, Mutex};

#[test]
fn scan_embeddings_are_invariant_to_pixels_outside_the_proposal() {
    use taphoa_recognition::{MockEmbedder, MockSegmenter, Segment};
    let segmenter = MockSegmenter {
        segments: vec![Segment {
            bbox: [6.0, 6.0, 12.0, 12.0],
            score: 0.9,
            area: 144,
        }],
    };
    let photo = |background| {
        let image = RgbImage::from_fn(24, 24, |x, y| {
            if (6..18).contains(&x) && (6..18).contains(&y) {
                image::Rgb([210, 25, 10])
            } else {
                image::Rgb(background)
            }
        });
        let mut png = std::io::Cursor::new(Vec::new());
        image.write_to(&mut png, image::ImageFormat::Png).unwrap();
        png.into_inner()
    };
    for mode in [ScanMode::Multi, ScanMode::Single] {
        let first = block_pipeline(&segmenter, &MockEmbedder, &photo([0, 0, 0]), mode, 4).unwrap();
        let second =
            block_pipeline(&segmenter, &MockEmbedder, &photo([255, 255, 255]), mode, 4).unwrap();
        assert_eq!(first.detections.len(), 1);
        assert_eq!(second.detections.len(), 1);
        assert_eq!(
            first.detections[0].embedding,
            second.detections[0].embedding
        );
        assert_eq!(
            first.detections[0].thumbnail,
            second.detections[0].thumbnail
        );
    }
}

struct TightCropEmbedder {
    batches: Mutex<Vec<Vec<(u32, u32)>>>,
    delay: Duration,
}

impl Embedder for TightCropEmbedder {
    fn model(&self) -> &str {
        "tight-crop-test"
    }

    fn dim(&self) -> usize {
        2
    }

    fn embed(&self, _: &[u8]) -> Result<Vec<f32>, taphoa_recognition::EmbedError> {
        panic!("tight crops must be embedded in a batch")
    }

    fn embed_crops(
        &self,
        crops: &[RgbImage],
    ) -> Result<Vec<Vec<f32>>, taphoa_recognition::EmbedError> {
        self.batches
            .lock()
            .unwrap()
            .push(crops.iter().map(RgbImage::dimensions).collect());
        std::thread::sleep(self.delay);
        Ok(vec![vec![1.0, 0.0]; crops.len()])
    }

    fn embed_crops_with_control(
        &self,
        crops: &[RgbImage],
        control: &taphoa_recognition::work::WorkControl,
    ) -> Result<Vec<Vec<f32>>, taphoa_recognition::EmbedError> {
        control.check()?;
        self.embed_crops(crops)
    }
}

#[tokio::test]
async fn partial_views_embed_only_four_highest_priority_tight_crops_in_one_batch() {
    let state = AppState::default();
    let index = InMemoryVectorIndex::default();
    let embedder = Arc::new(TightCropEmbedder {
        batches: Mutex::default(),
        delay: Duration::ZERO,
    });
    let store_id = Uuid::new_v4();
    let product_id = Uuid::new_v4();
    index
        .upsert_prototype(store_id, product_id, embedder.model(), vec![1.0, 0.0])
        .unwrap();
    let detections: Vec<_> = (0..10)
        .map(|i| BlockedDetection {
            bbox: [0.0, 30.0, (20 + i) as f32, 20.0],
            score: (i + 1) as f32 / 10.0,
            area: 20 * (20 + i),
            embedding: vec![0.70, 0.7141428],
            thumbnail: vec![],
            mask: Some(GrayImage::from_pixel(100, 100, image::Luma([255]))),
        })
        .collect();
    let mut hits = vec![
        vec![VectorHit {
            product_id,
            similarity: 0.70
        }];
        10
    ];

    refine_partial_views(
        Arc::new(RgbImage::new(100, 100)),
        &detections,
        &mut hits,
        store_id,
        ModelLease::fixed(embedder.clone()),
        &index,
        &state,
    )
    .await;

    assert_eq!(
        *embedder.batches.lock().unwrap(),
        [vec![(29, 20), (28, 20), (27, 20), (26, 20)]]
    );
    assert_eq!(
        hits.iter().filter(|row| row[0].similarity > 0.70).count(),
        4
    );
    assert!((hits[9][0].similarity - 0.73).abs() < 1e-6);
}

#[tokio::test]
async fn partial_views_keep_first_pass_when_tight_embedding_exceeds_budget() {
    let mut state = AppState::default();
    state.recognition.second_pass_budget_ms = 40;
    let index = InMemoryVectorIndex::default();
    let embedder = Arc::new(TightCropEmbedder {
        batches: Mutex::default(),
        delay: Duration::from_millis(240),
    });
    let store_id = Uuid::new_v4();
    let product_id = Uuid::new_v4();
    index
        .upsert_prototype(store_id, product_id, embedder.model(), vec![1.0, 0.0])
        .unwrap();
    let detections = [BlockedDetection {
        bbox: [20.0, 20.0, 30.0, 30.0],
        score: 0.9,
        area: 900,
        embedding: vec![0.70, 0.7141428],
        thumbnail: vec![],
        mask: Some(GrayImage::from_pixel(100, 100, image::Luma([255]))),
    }];
    let original = vec![vec![VectorHit {
        product_id,
        similarity: 0.70,
    }]];
    let mut hits = original.clone();

    refine_partial_views(
        Arc::new(RgbImage::new(100, 100)),
        &detections,
        &mut hits,
        store_id,
        ModelLease::fixed(embedder.clone()),
        &index,
        &state,
    )
    .await;

    assert_eq!(hits, original);
    assert_eq!(embedder.batches.lock().unwrap().len(), 1);
    assert_eq!(
        state.inference_slots.available_permits(),
        0,
        "running inference keeps admission after fallback"
    );
}

#[test]
fn partial_view_deadline_leaves_250_ms_for_completion() {
    let now = Instant::now();
    let second_pass = Duration::from_millis(350);
    let request_deadline = |ms| Some(now + Duration::from_millis(ms));
    assert_eq!(
        partial_view_deadline(now, second_pass, request_deadline(250)),
        None
    );
    assert_eq!(
        partial_view_deadline(now, second_pass, request_deadline(400)),
        request_deadline(150)
    );
    assert_eq!(
        partial_view_deadline(now, second_pass, request_deadline(700)),
        request_deadline(350)
    );
    assert_eq!(
        partial_view_deadline(now, second_pass, None),
        request_deadline(350)
    );
}

#[test]
fn system1_foreground_veto_keeps_strong_local_match_and_drops_weak_evidence() {
    use crate::recognition::system1::{Answer, scan::apply_answer};

    let mut strong = system1_detection(0.9);
    let mut weak = system1_detection(0.1);
    let veto = || Answer {
        choice: None,
        foreground: 0.0,
    };
    assert!(apply_answer(&mut strong, vec![], veto(), &HashMap::new()));
    assert_eq!(strong.class, MatchClass::Ambiguous);
    assert_eq!(strong.candidates.len(), 1);
    assert_eq!(
        strong.observation.presentation.decision.executed_action,
        PresentationAction::Ask
    );
    assert!(!apply_answer(&mut weak, vec![], veto(), &HashMap::new()));
}

#[test]
fn system1_ocr_only_choice_requires_confirmation() {
    use crate::recognition::system1::{Answer, scan::apply_answer};

    let mut detection = system1_detection(0.7);
    let mut choice = detection.candidates[0].clone();
    choice.snapshot.product_id = Uuid::new_v4();
    choice.snapshot.similarity = 0.0;
    let id = choice.snapshot.product_id;
    let answer = Answer {
        choice: Some(id),
        foreground: 1.0,
    };
    assert!(apply_answer(
        &mut detection,
        vec![choice],
        answer,
        &HashMap::new()
    ));
    assert_eq!(detection.class, MatchClass::Ambiguous);
    assert_eq!(detection.candidates[0].snapshot.product_id, id);
    assert_eq!(
        detection.observation.presentation.decision.executed_action,
        PresentationAction::Ask
    );
}

#[test]
fn block_pipeline_skips_sam_proposals_without_masks() {
    struct SamWithoutMask;
    impl Segmenter for SamWithoutMask {
        fn segment(
            &self,
            _: &[u8],
        ) -> Result<Vec<taphoa_recognition::Segment>, taphoa_recognition::SegmentError> {
            Ok(vec![taphoa_recognition::Segment {
                bbox: [0., 0., 8., 8.],
                score: 1.,
                area: 64,
            }])
        }
    }
    let mut bytes = std::io::Cursor::new(Vec::new());
    RgbImage::new(16, 16)
        .write_to(&mut bytes, image::ImageFormat::Png)
        .unwrap();
    let result = block_pipeline(
        &SamWithoutMask,
        &taphoa_recognition::MockEmbedder,
        bytes.get_ref(),
        ScanMode::Multi,
        8,
    )
    .unwrap();
    assert!(result.detections.is_empty());
}

fn system1_detection(similarity: f32) -> RatedDetection {
    RatedDetection {
        bbox: [0., 0., 50., 50.],
        score: 0.9,
        area: 2500,
        embedding: vec![],
        thumbnail: vec![],
        class: if similarity >= 0.72 {
            MatchClass::Matched
        } else {
            MatchClass::Unknown
        },
        system1_top_sim: similarity,
        candidates: vec![CandidateDisplay {
            snapshot: CandidateSnapshot {
                product_id: Uuid::new_v4(),
                similarity,
                name: None,
                price: 0,
                default_unit_id: None,
            },
            thumbnail_key: None,
        }],
        observation: ProposalObservation {
            candidates: vec![],
            presentation: PresentationMetadata {
                context: BanditContext {
                    top_score: similarity,
                    margin: 0.2,
                    visibility: 1.0,
                    proposal_quality: 0.9,
                    basket_confidence: 0.0,
                },
                system1_selected: false,
                decision: BanditDecision {
                    executed_action: PresentationAction::Accept,
                    shadow_action: PresentationAction::Accept,
                    propensity: 1.0,
                    feasible_actions: &[PresentationAction::Accept],
                },
            },
        },
        mask: None,
    }
}

#[test]
fn display_uses_executed_action_without_changing_baseline_deduplication() {
    let context = BanditContext {
        top_score: 0.7,
        margin: 0.01,
        visibility: 1.0,
        proposal_quality: 0.9,
        basket_confidence: 0.0,
    };
    let product_id = Uuid::new_v4();
    let detection = |bbox, mask, score, executed_action, propensity| RatedDetection {
        bbox,
        score,
        area: 2500,
        embedding: vec![],
        thumbnail: vec![],
        class: MatchClass::Ambiguous,
        system1_top_sim: 0.7,
        candidates: vec![CandidateDisplay {
            snapshot: CandidateSnapshot {
                product_id,
                similarity: 0.7,
                name: None,
                price: 0,
                default_unit_id: None,
            },
            thumbnail_key: None,
        }],
        observation: ProposalObservation {
            candidates: vec![],
            presentation: PresentationMetadata {
                context,
                system1_selected: false,
                decision: BanditDecision {
                    executed_action,
                    shadow_action: PresentationAction::Ask,
                    propensity,
                    feasible_actions: &[PresentationAction::Ask, PresentationAction::Unknown],
                },
            },
        },
        mask,
    };
    let mask = |foreground: fn(u32, u32) -> bool| {
        Some(GrayImage::from_fn(13, 10, |x, y| {
            image::Luma([u8::from(foreground(x, y))])
        }))
    };
    let outer = [0., 0., 10., 10.];
    for (scenario, second, first_mask, second_mask) in [
        ("box-only overlap", outer, None, None),
        (
            "containment with disjoint masks",
            [2., 2., 2., 2.],
            mask(|x, y| x < 10 && (x == 0 || x == 9 || y == 0 || y == 9)),
            mask(|x, y| (2..4).contains(&x) && (2..4).contains(&y)),
        ),
        (
            "mask overlap alone",
            [7., 0., 6., 10.],
            mask(|x, y| (7..10).contains(&x) || (x == 0 && y == 0)),
            mask(|x, y| (7..10).contains(&x) || (x == 12 && y == 0)),
        ),
    ] {
        let (displayed, suppressed) = arrange_display_order(vec![
            detection(outer, first_mask, 0.9, PresentationAction::Unknown, 0.01),
            detection(second, second_mask, 0.8, PresentationAction::Ask, 0.99),
        ]);
        assert_eq!(displayed.len(), 1, "{scenario}");
        assert_eq!(displayed[0].class, MatchClass::Unknown, "{scenario}");
        assert_eq!(
            displayed[0].observation.presentation.decision.propensity, 0.01,
            "{scenario}"
        );
        assert_eq!(suppressed.len(), 1, "{scenario}");
        assert_eq!(suppressed[0].bbox, second, "{scenario}");
    }

    let weaker = [0., 0., 5., 10.];
    let stronger = [4., 0., 5., 10.];
    let (displayed, suppressed) = arrange_display_order(vec![
        detection(
            weaker,
            mask(|x, _| x < 5),
            0.8,
            PresentationAction::Ask,
            0.99,
        ),
        detection(
            stronger,
            mask(|x, _| (4..9).contains(&x)),
            0.9,
            PresentationAction::Ask,
            0.99,
        ),
    ]);
    assert!(suppressed.is_empty());
    assert_eq!(displayed[0].bbox, weaker);
    let weak_mask = displayed[0].mask.as_ref().unwrap();
    let strong_mask = displayed[1].mask.as_ref().unwrap();
    assert_ne!(weak_mask[(3, 0)][0], 0);
    assert_eq!(weak_mask[(4, 0)][0], 0);
    assert_ne!(strong_mask[(4, 0)][0], 0);
    assert!(
        weak_mask
            .pixels()
            .zip(strong_mask.pixels())
            .all(|(a, b)| a[0] == 0 || b[0] == 0)
    );
}

#[tokio::test]
#[ignore = "real Postgres required"]
async fn persist_scan_writes_each_embedding_to_its_dimension_column() {
    let pool = PgPool::connect(&std::env::var("DATABASE_URL").unwrap())
        .await
        .unwrap();
    crate::MIGRATOR.run(&pool).await.unwrap();
    let store_id: Uuid =
        sqlx::query_scalar("INSERT INTO stores (name) VALUES ('Embedding test') RETURNING id")
            .fetch_one(&pool)
            .await
            .unwrap();
    let clerk_user_id = format!("test_{}", Uuid::new_v4());
    let member_id: Uuid = sqlx::query_scalar("INSERT INTO members (clerk_user_id, store_id, display_name, role) VALUES ($1, $2, 'Lead', 'lead') RETURNING id")
        .bind(&clerk_user_id).bind(store_id).fetch_one(&pool).await.unwrap();
    let image_id: Uuid = sqlx::query_scalar("INSERT INTO images (id, store_id, object_key, content_type, byte_size) VALUES (gen_random_uuid(), $1, $2, 'image/jpeg', 1) RETURNING id")
        .bind(store_id).bind(format!("{store_id}/scan")).fetch_one(&pool).await.unwrap();
    let actor = Actor {
        clerk_user_id,
        member_id,
        store_id,
        clerk_session_id: "test".into(),
        role: crate::auth::Role::Lead,
        can_enroll: false,
    };
    let scan = persist_scan(
        &pool,
        &actor,
        ScanDraft {
            image_id,
            mode: ScanMode::Multi,
            purpose: ScanPurpose::Checkout,
            embedder_model: "test".into(),
            segmenter_model: "mobilesam-onnx@1".into(),
            wall_time_ms: 10,
            timings_ms: json!({}),
            gallery_epoch: 0,
            policy_id: None,
            system1: Default::default(),
        },
        &[384, 768, 3].map(|dim| PersistDetection {
            id: Uuid::new_v4(),
            proposal_id: Uuid::new_v4(),
            bbox: [1., 2., 3., 4.],
            score: 0.9,
            area: 12,
            crop_key: format!("{store_id}/{dim}"),
            thumbnail_bytes: 1,
            embedding: vec![0.25; dim],
            class: MatchClass::Unknown,
            candidates: vec![],
            observation: {
                let context = BanditContext {
                    top_score: 0.0,
                    margin: 0.0,
                    visibility: 1.0,
                    proposal_quality: 0.9,
                    basket_confidence: 0.0,
                };
                ProposalObservation {
                    candidates: vec![],
                    presentation: PresentationMetadata {
                        context,
                        system1_selected: false,
                        decision: BanditPolicy::shadow_default()
                            .decide(context, PresentationAction::Unknown),
                    },
                }
            },
        }),
        &[],
    )
    .await
    .unwrap();
    let vectors: Vec<(Option<pgvector::Vector>, Option<pgvector::Vector>)> = sqlx::query_as(
        "SELECT embedding, embedding_768 FROM detections WHERE scan_id = $1 ORDER BY position",
    )
    .bind(scan.id)
    .fetch_all(&pool)
    .await
    .unwrap();
    let observation_dims: Vec<Option<i32>> = sqlx::query_scalar(
        "SELECT vector_dims(o.embedding) FROM recognition_observations o
             JOIN detections d ON d.id = o.detection_id
             WHERE o.store_id = $1 AND o.scan_id = $2 ORDER BY d.position",
    )
    .bind(store_id)
    .bind(scan.id)
    .fetch_all(&pool)
    .await
    .unwrap();
    sqlx::query("DELETE FROM stores WHERE id = $1")
        .bind(store_id)
        .execute(&pool)
        .await
        .unwrap();
    assert_eq!(
        vectors,
        [
            (Some(pgvector::Vector::from(vec![0.25; 384])), None),
            (None, Some(pgvector::Vector::from(vec![0.25; 768]))),
            (None, None),
        ]
    );
    assert_eq!(observation_dims, [Some(384), Some(768), Some(3)]);
}
