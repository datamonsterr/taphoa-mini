#[cfg(test)]
mod tests {
    use super::engine::{ENCODING_LIMIT, ENCODING_TTL, Engine, unpack};
    use super::*;
    use axum::http::{StatusCode, header};
    use axum::response::Response;
    use axum::{
        body::{Body, to_bytes},
        http::Request,
    };
    use serde::Serialize;
    use serde::de::DeserializeOwned;
    use std::collections::VecDeque;
    use std::sync::Arc;
    use std::time::{Duration, Instant};
    use taphoa_recognition::finetune::PrototypeFitter;
    use taphoa_recognition::provider::Provider;
    use taphoa_recognition::wire::*;
    use taphoa_recognition::{Embedder, SegmentError, Segmenter, wire};
    use tower::ServiceExt;
    const TOKEN: &str = "a-test-token-with-at-least-32-characters";
    pub(crate) fn fake() -> Models {
        Models {
            segmenter: Some(Arc::new(taphoa_recognition::MockSegmenter::default())),
            points: Some(Arc::new(taphoa_recognition::MockPointSegmenter::default())),
            embedder: Some(Arc::new(taphoa_recognition::MockEmbedder)),
            edge_detector: None,
            edge_artifacts: Vec::new(),
            embedders: [
                Arc::new(taphoa_recognition::MockEmbedder) as Arc<dyn Embedder>,
                Arc::new(taphoa_recognition::MockEmbedder768),
            ]
            .into_iter()
            .map(|embedder| {
                (
                    embedder.model().into(),
                    RegisteredEmbedder {
                        embedder,
                        checksum: "ab".repeat(32),
                        preprocessing: "test".into(),
                    },
                )
            })
            .collect(),
            detector: Some(Arc::new(
                taphoa_recognition::ocr::FakeTextDetector::default(),
            )),
            ocr: Some(Arc::new(taphoa_recognition::ocr::FakeReceiptOcr::default())),
        }
    }
    pub(crate) fn photo(width: u32, height: u32) -> Vec<u8> {
        let mut bytes = Vec::new();
        image::RgbImage::new(width, height)
            .write_to(
                &mut std::io::Cursor::new(&mut bytes),
                image::ImageFormat::Png,
            )
            .unwrap();
        bytes
    }
    fn request(path: &str, token: Option<&str>, body: Vec<u8>) -> Request<Body> {
        let mut request = Request::post(path).header(header::CONTENT_TYPE, CONTENT_TYPE);
        if let Some(token) = token {
            request = request.header(header::AUTHORIZATION, format!("Bearer {token}"));
        }
        request.body(Body::from(body)).unwrap()
    }
    fn request_v2(path: &str, payload: &impl Serialize) -> Request<Body> {
        Request::post(path)
            .header(header::CONTENT_TYPE, CONTENT_TYPE_V2)
            .header(header::AUTHORIZATION, format!("Bearer {TOKEN}"))
            .body(Body::from(wire::encode(payload).unwrap()))
            .unwrap()
    }
    async fn response_v2<T: DeserializeOwned>(response: Response) -> T {
        assert_eq!(response.status(), StatusCode::OK);
        assert_eq!(response.headers()[header::CONTENT_TYPE], CONTENT_TYPE_V2);
        wire::decode(&to_bytes(response.into_body(), BODY_LIMIT).await.unwrap()).unwrap()
    }

    #[tokio::test]
    async fn finetune_store_authenticates_and_calibrates_fifteen_samples() {
        let app = Service::new(fake(), TOKEN, "cpu").unwrap().router();
        let mut positive = vec![0.0; 384];
        positive[0] = 1.0;
        let mut negative = vec![0.0; 384];
        negative[1] = 1.0;
        let mut input = FinetuneStoreRequest {
            model_key: taphoa_recognition::MockEmbedder.model().into(),
            dim: 384,
            positives: vec![positive; 15],
            negatives: vec![negative],
            min_threshold: 0.65,
        };
        let path = "/v2/finetune-store";
        let mut unauthorized = request_v2(path, &input);
        unauthorized.headers_mut().remove(header::AUTHORIZATION);
        assert_eq!(
            app.clone().oneshot(unauthorized).await.unwrap().status(),
            StatusCode::UNAUTHORIZED
        );
        let response: FinetuneStoreResponse =
            response_v2(app.clone().oneshot(request_v2(path, &input)).await.unwrap()).await;
        assert_eq!(response.model_key, input.model_key);
        assert_eq!(response.dim, 384);
        assert_eq!(response.provider, "cpu");
        assert!(response.prototype[0] > 0.95);
        assert!((0.65..=1.0).contains(&response.accept_threshold));
        input.positives.push(input.positives[0].clone());
        assert_eq!(
            app.clone()
                .oneshot(request_v2(path, &input))
                .await
                .unwrap()
                .status(),
            StatusCode::BAD_REQUEST
        );
        input.positives.pop();
        input.negatives[0][1] = f32::NAN;
        assert_eq!(
            app.oneshot(request_v2(path, &input))
                .await
                .unwrap()
                .status(),
            StatusCode::BAD_REQUEST
        );
    }
    #[tokio::test]
    async fn absent_model_families_return_501() {
        let mut models = fake();
        models.points = None;
        models.detector = None;
        models.ocr = None;
        let app = Service::new(models, TOKEN, "cpu").unwrap().router();
        let body = wire::encode(&ImageRequest { image: photo(8, 8) }).unwrap();
        for operation in [
            "/v1/encode",
            "/v1/detect-text",
            "/v1/document-signal",
            "/v1/read-lines",
        ] {
            let response = app
                .clone()
                .oneshot(request(operation, Some(TOKEN), body.clone()))
                .await
                .unwrap();
            assert_eq!(
                response.status(),
                StatusCode::NOT_IMPLEMENTED,
                "{operation}"
            );
        }
    }

    #[tokio::test]
    async fn propose_embed_skips_sam_proposals_without_masks() {
        use taphoa_recognition::Segment;

        struct SamWithoutMask;
        impl Segmenter for SamWithoutMask {
            fn segment(&self, _: &[u8]) -> Result<Vec<Segment>, SegmentError> {
                Ok(vec![Segment {
                    bbox: [0., 0., 8., 8.],
                    score: 1.,
                    area: 64,
                }])
            }
        }
        let mut models = fake();
        models.segmenter = Some(Arc::new(SamWithoutMask));
        let app = Service::new(models, TOKEN, "cpu").unwrap().router();
        let response: ProposeEmbedResponse = response_v2(
            app.oneshot(request_v2(
                "/v2/propose-embed",
                &ProposeEmbedRequest {
                    image: photo(16, 16),
                    model_key: taphoa_recognition::MockEmbedder.model().into(),
                    max_proposals: 1,
                    max_extra_views: 0,
                    deadline_ms: 1000,
                },
            ))
            .await
            .unwrap(),
        )
        .await;
        assert!(response.proposals.is_empty());
    }

    #[tokio::test]
    async fn corrupt_edge_artifact_reports_not_ready_without_loading_onnx() {
        let fixtures =
            std::path::Path::new(env!("CARGO_MANIFEST_DIR")).join("../recognition/tests/fixtures");
        let mut card = taphoa_recognition::edge::ModelCard::load(
            &fixtures.join("edge-models.json"),
            &fixtures,
        )
        .unwrap();
        card.embedder.model.sha256 = "0".repeat(64);
        let mut models = Models::default();
        models
            .register_edge(card, true, true, Duration::ZERO, 1)
            .unwrap();
        let response = Service::new(models, TOKEN, "cpu")
            .unwrap()
            .router()
            .oneshot(Request::get("/healthz").body(Body::empty()).unwrap())
            .await
            .unwrap();
        assert_eq!(response.status(), StatusCode::SERVICE_UNAVAILABLE);
        let health: Health =
            serde_json::from_slice(&to_bytes(response.into_body(), BODY_LIMIT).await.unwrap())
                .unwrap();
        assert_eq!(health.status, "not_ready");
        assert!(!health.loaded.iter().any(|family| family == "edge"));
    }

    #[tokio::test]
    #[ignore = "requires ONNX Runtime; set ORT_DYLIB_PATH"]
    async fn edge_pair_is_discoverable_and_box_proposals_are_embedded() {
        if std::env::var_os("ORT_DYLIB_PATH").is_none() {
            eprintln!("SKIP edge inference fixture: set ORT_DYLIB_PATH");
            return;
        }
        let fixtures =
            std::path::Path::new(env!("CARGO_MANIFEST_DIR")).join("../recognition/tests/fixtures");
        let card = taphoa_recognition::edge::ModelCard::load(
            &fixtures.join("edge-models.json"),
            &fixtures,
        )
        .unwrap();
        let mut models = fake();
        models
            .register_edge(card, true, true, std::time::Duration::from_secs(1), 1)
            .unwrap();
        let app = Service::new(models, TOKEN, "cpu").unwrap().router();
        let capabilities: CapabilitiesResponse = response_v2(
            app.clone()
                .oneshot(
                    Request::get("/v2/capabilities")
                        .header(header::AUTHORIZATION, format!("Bearer {TOKEN}"))
                        .body(Body::empty())
                        .unwrap(),
                )
                .await
                .unwrap(),
        )
        .await;
        assert!(
            capabilities
                .models
                .iter()
                .any(|model| model.model_key == "fixture-detector@1" && model.dim == 0)
        );
        assert!(
            capabilities
                .models
                .iter()
                .any(|model| model.model_key == "fixture-embedder@1" && model.dim == 1152)
        );
        let response: ProposeEmbedResponse = response_v2(
            app.oneshot(request_v2(
                "/v2/propose-embed",
                &ProposeEmbedRequest {
                    image: photo(80, 40),
                    model_key: "fixture-embedder@1".into(),
                    max_proposals: 8,
                    max_extra_views: 0,
                    deadline_ms: 10000,
                },
            ))
            .await
            .unwrap(),
        )
        .await;
        assert_eq!(response.proposals.len(), 2);
        assert_eq!(response.proposals[0].bbox, [0., 0., 40., 40.]);
        assert_eq!(response.proposals[0].views[0].vector.len(), 1152);
    }

    #[tokio::test]
    async fn v2_discovers_models_and_returns_ordered_proposals_and_views() {
        let mut models = fake();
        models.segmenter = Some(Arc::new(taphoa_recognition::MockSegmenter {
            segments: (0..30)
                .map(|n| taphoa_recognition::Segment {
                    bbox: [n as f32, 0., 8., 8.],
                    score: 0.9,
                    area: 64,
                })
                .collect(),
        }));
        let app = Service::new(models, TOKEN, "cpu").unwrap().router();
        let capabilities = || Request::get("/v2/capabilities");
        assert_eq!(
            app.clone()
                .oneshot(capabilities().body(Body::empty()).unwrap())
                .await
                .unwrap()
                .status(),
            StatusCode::UNAUTHORIZED
        );
        let models: CapabilitiesResponse = response_v2(
            app.clone()
                .oneshot(
                    capabilities()
                        .header(header::AUTHORIZATION, format!("Bearer {TOKEN}"))
                        .body(Body::empty())
                        .unwrap(),
                )
                .await
                .unwrap(),
        )
        .await;
        assert_eq!(models.provider, "cpu");
        assert_eq!(
            models.models.iter().map(|m| m.dim).collect::<Vec<_>>(),
            [384, 768]
        );
        let model_key = models.models[1].model_key.clone();
        let response: ProposeEmbedResponse = response_v2(
            app.clone()
                .oneshot(request_v2(
                    "/v2/propose-embed",
                    &ProposeEmbedRequest {
                        image: photo(42, 10),
                        model_key: model_key.clone(),
                        max_proposals: 100,
                        max_extra_views: 100,
                        deadline_ms: 5000,
                    },
                ))
                .await
                .unwrap(),
        )
        .await;
        assert_eq!(response.model_key, model_key);
        assert_eq!(response.dim, 768);
        assert_eq!(response.proposals.len(), 24);
        for (n, proposal) in response.proposals.iter().enumerate() {
            assert_eq!(proposal.id, n as u32);
            assert_eq!(proposal.bbox[0], n as f32);
            assert_eq!(proposal.views.len(), 5);
            assert_eq!(proposal.views[0].kind, "primary");
            assert!(proposal.views.iter().all(|v| v.vector.len() == 768));
        }
        let mut request = EmbedViewsRequest {
            model_key: model_key.clone(),
            views: [("z", [0.5, 0., 0.5, 1.]), ("a", [2., 0., 2., 4.])]
                .into_iter()
                .map(|(id, bbox)| ViewInput {
                    id: id.into(),
                    bytes: photo(4, 4),
                    bbox: Some(bbox),
                    view_kind: "tight".into(),
                })
                .collect(),
            deadline_ms: 5000,
        };
        let response: EmbedViewsResponse = response_v2(
            app.clone()
                .oneshot(request_v2("/v2/embed-views", &request))
                .await
                .unwrap(),
        )
        .await;
        assert_eq!(response.model_key, model_key);
        assert_eq!(response.dim, 768);
        assert_eq!(
            response
                .vectors
                .iter()
                .map(|v| v.id.as_str())
                .collect::<Vec<_>>(),
            ["z", "a"]
        );
        assert_eq!(response.vectors[0].vector, response.vectors[1].vector);
        request.deadline_ms = 0;
        assert_eq!(
            app.clone()
                .oneshot(request_v2("/v2/embed-views", &request))
                .await
                .unwrap()
                .status(),
            StatusCode::GATEWAY_TIMEOUT
        );
        request.deadline_ms = 5000;
        request.views.clear();
        assert_eq!(
            app.clone()
                .oneshot(request_v2("/v2/embed-views", &request))
                .await
                .unwrap()
                .status(),
            StatusCode::BAD_REQUEST
        );
        request.model_key = "unknown".into();
        assert_eq!(
            app.oneshot(request_v2("/v2/embed-views", &request))
                .await
                .unwrap()
                .status(),
            StatusCode::BAD_REQUEST
        );
    }
    #[tokio::test]
    async fn auth_body_limit_validation_and_public_health() {
        assert!(Service::new(fake(), "short", "cpu").is_err());
        let service = Service::new(fake(), TOKEN, "cpu").unwrap();
        let app = service.router();
        let bytes = wire::encode(&ImageRequest { image: photo(2, 2) }).unwrap();
        for token in [None, Some("wrong")] {
            assert_eq!(
                app.clone()
                    .oneshot(request("/v1/segment", token, bytes.clone()))
                    .await
                    .unwrap()
                    .status(),
                StatusCode::UNAUTHORIZED
            );
        }
        assert_eq!(
            app.clone()
                .oneshot(request("/v1/segment", Some(TOKEN), bytes))
                .await
                .unwrap()
                .status(),
            StatusCode::OK
        );
        assert_eq!(
            app.clone()
                .oneshot(request("/v1/segment", Some(TOKEN), vec![0; BODY_LIMIT + 1]))
                .await
                .unwrap()
                .status(),
            StatusCode::PAYLOAD_TOO_LARGE
        );
        for image in [vec![0; 10], photo(4097, 1)] {
            assert_eq!(
                app.clone()
                    .oneshot(request(
                        "/v1/segment",
                        Some(TOKEN),
                        wire::encode(&ImageRequest { image }).unwrap()
                    ))
                    .await
                    .unwrap()
                    .status(),
                StatusCode::BAD_REQUEST
            );
        }
        let health = app
            .oneshot(Request::get("/healthz").body(Body::empty()).unwrap())
            .await
            .unwrap();
        let value: serde_json::Value =
            serde_json::from_slice(&to_bytes(health.into_body(), 1024).await.unwrap()).unwrap();
        assert_eq!(value.as_object().unwrap().len(), 4);
        assert_eq!(value["status"], "ready");
        assert_eq!(value["provider"], "cpu");
    }
    #[tokio::test]
    async fn saturated_admission_returns_retry_after_and_releases_on_cancel() {
        let service = Service::new(fake(), TOKEN, "cpu").unwrap();
        let permit = service
            .slots
            .clone()
            .acquire_many_owned((QUEUE_SIZE + 1) as u32)
            .await
            .unwrap();
        for request in [
            request("/v1/segment", Some(TOKEN), vec![]),
            request_v2("/v2/embed-views", &()),
        ] {
            let response = service.clone().router().oneshot(request).await.unwrap();
            assert_eq!(response.status(), StatusCode::SERVICE_UNAVAILABLE);
            assert_eq!(response.headers()[header::RETRY_AFTER], "1");
        }
        drop(permit);
        assert_eq!(service.slots.available_permits(), QUEUE_SIZE + 1);
    }
    #[tokio::test]
    async fn encoding_cache_is_bounded_and_unknown_expired_handles_are_distinct() {
        let mut engine = Engine {
            models: fake(),
            encodings: VecDeque::new(),
            fitter: PrototypeFitter::new(Provider::Cpu),
        };
        let bytes = wire::encode(&ImageRequest { image: photo(2, 2) }).unwrap();
        let first: EncodingResponse = unpack(&engine.run("encode", &bytes).unwrap()).unwrap();
        for _ in 0..ENCODING_LIMIT {
            engine.run("encode", &bytes).unwrap();
        }
        assert_eq!(engine.encodings.len(), ENCODING_LIMIT);
        let points = vec![taphoa_recognition::PointPrompt {
            x: 1.,
            y: 1.,
            label: 1,
        }];
        let gone = engine
            .run(
                "decode-points",
                &wire::encode(&PointsRequest {
                    handle: first.handle,
                    points: points.clone(),
                })
                .unwrap(),
            )
            .unwrap_err();
        assert_eq!((gone.0, gone.1), (StatusCode::GONE, "unknown_encoding"));
        let last = engine.encodings.back_mut().unwrap();
        last.created = Instant::now() - ENCODING_TTL;
        let handle = last.handle.clone();
        assert_eq!(
            engine
                .run(
                    "decode-points",
                    &wire::encode(&PointsRequest { handle, points }).unwrap()
                )
                .unwrap_err()
                .0,
            StatusCode::GONE
        );
        let bad = wire::encode(&CropsRequest {
            crops: vec![RgbCrop {
                width: u32::MAX,
                height: u32::MAX,
                pixels: vec![],
            }],
        })
        .unwrap();
        assert_eq!(
            engine.run("embed-crops", &bad).unwrap_err().0,
            StatusCode::BAD_REQUEST
        );
    }
}

#[cfg(test)]
mod lifecycle_tests {
    use super::service::Command;
    use super::*;
    use axum::http::{StatusCode, header};
    use axum::{
        body::{Body, to_bytes},
        http::Request,
    };
    use std::sync::atomic::Ordering;
    use std::sync::{Arc, Mutex};
    use std::time::Duration;
    use taphoa_recognition::ocr::{OcrError, ReceiptOcr, ReceiptOptions};
    use taphoa_recognition::wire::*;
    use taphoa_recognition::work::WorkControl;
    use taphoa_recognition::{SegmentError, Segmenter, wire};
    use tower::ServiceExt;
    const TOKEN: &str = "lifecycle-test-token-at-least-32-characters";
    fn request() -> Request<Body> {
        Request::post("/v1/segment")
            .header(header::AUTHORIZATION, format!("Bearer {TOKEN}"))
            .header(header::CONTENT_TYPE, CONTENT_TYPE)
            .body(Body::from(
                wire::encode(&ImageRequest {
                    image: crate::tests::photo(2, 2),
                })
                .unwrap(),
            ))
            .unwrap()
    }
    struct Panicking {
        calls: Arc<std::sync::atomic::AtomicUsize>,
        poison: Mutex<()>,
    }
    impl Segmenter for Panicking {
        fn segment(&self, _: &[u8]) -> Result<Vec<taphoa_recognition::Segment>, SegmentError> {
            self.calls.fetch_add(1, Ordering::SeqCst);
            let _lock = self.poison.lock().unwrap();
            panic!("intentional decoder panic");
        }
    }
    #[tokio::test]
    async fn panic_marks_unready_supervisor_fails_and_poisoned_model_is_never_reused() {
        let calls = Arc::new(std::sync::atomic::AtomicUsize::new(0));
        let mut models = crate::tests::fake();
        models.segmenter = Some(Arc::new(Panicking {
            calls: calls.clone(),
            poison: Mutex::new(()),
        }));
        let service = Service::new(models, TOKEN, "cpu").unwrap();
        let router = service.clone().router();
        assert_eq!(
            router.clone().oneshot(request()).await.unwrap().status(),
            StatusCode::SERVICE_UNAVAILABLE
        );
        let response = router
            .clone()
            .oneshot(Request::get("/healthz").body(Body::empty()).unwrap())
            .await
            .unwrap();
        assert_eq!(response.status(), StatusCode::SERVICE_UNAVAILABLE);
        let health: Health =
            serde_json::from_slice(&to_bytes(response.into_body(), 4096).await.unwrap()).unwrap();
        assert_eq!(health.status, "not_ready");
        assert!(
            service
                .supervise()
                .await
                .unwrap_err()
                .to_string()
                .contains("panicked")
        );
        assert_eq!(
            router.oneshot(request()).await.unwrap().status(),
            StatusCode::SERVICE_UNAVAILABLE
        );
        assert_eq!(calls.load(Ordering::SeqCst), 1);
    }
    #[tokio::test]
    async fn only_deliberate_shutdown_allows_a_clean_engine_exit() {
        let service = Service::new(crate::tests::fake(), TOKEN, "cpu").unwrap();
        service.sender.send(Command::Stop).await.unwrap();
        assert!(
            service
                .supervise()
                .await
                .unwrap_err()
                .to_string()
                .contains("unexpectedly")
        );
        let service = Service::new(crate::tests::fake(), TOKEN, "cpu").unwrap();
        service.stop_engine().await.unwrap();
        service.supervise().await.unwrap();
    }
    struct Cancellable {
        started: Arc<tokio::sync::Notify>,
        stopped: Arc<tokio::sync::Notify>,
        calls: std::sync::atomic::AtomicUsize,
    }
    impl Segmenter for Cancellable {
        fn segment(&self, _: &[u8]) -> Result<Vec<taphoa_recognition::Segment>, SegmentError> {
            panic!("controlled method required")
        }
        fn segment_with_control(
            &self,
            _: &[u8],
            control: &WorkControl,
        ) -> Result<Vec<taphoa_recognition::Segment>, SegmentError> {
            if self.calls.fetch_add(1, Ordering::SeqCst) > 0 {
                return Ok(Vec::new());
            }
            self.started.notify_one();
            loop {
                if let Err(error) = control.check() {
                    self.stopped.notify_one();
                    return Err(error.into());
                }
                std::thread::sleep(Duration::from_millis(1));
            }
        }
    }
    #[tokio::test]
    async fn abandoned_request_cancels_active_work_and_engine_accepts_next_job() {
        let started = Arc::new(tokio::sync::Notify::new());
        let stopped = Arc::new(tokio::sync::Notify::new());
        let mut models = crate::tests::fake();
        models.segmenter = Some(Arc::new(Cancellable {
            started: started.clone(),
            stopped: stopped.clone(),
            calls: std::sync::atomic::AtomicUsize::new(0),
        }));
        let service = Service::new(models, TOKEN, "cpu").unwrap();
        let router = service.clone().router();
        let pending = tokio::spawn(router.clone().oneshot(request()));
        tokio::time::timeout(Duration::from_secs(1), started.notified())
            .await
            .unwrap();
        pending.abort();
        let _ = pending.await;
        tokio::time::timeout(Duration::from_secs(1), stopped.notified())
            .await
            .unwrap();
        assert_eq!(
            router.oneshot(request()).await.unwrap().status(),
            StatusCode::OK
        );
        service.stop_engine().await.unwrap();
        service.supervise().await.unwrap();
    }
    struct TooDense;
    impl ReceiptOcr for TooDense {
        fn read_lines(&self, _: &[u8]) -> Result<Vec<taphoa_recognition::ocr::OcrLine>, OcrError> {
            panic!("worker must supply options")
        }
        fn read_lines_with_options(
            &self,
            _: &[u8],
            options: Option<&ReceiptOptions<'_>>,
        ) -> Result<Vec<taphoa_recognition::ocr::OcrLine>, OcrError> {
            let options = options.unwrap();
            assert_eq!(options.limits.unwrap().max_boxes, 512);
            assert!(options.control.is_some());
            Err(OcrError::LimitExceeded("too many detected text boxes"))
        }
    }
    #[tokio::test]
    async fn ocr_budget_rejection_is_a_distinct_client_error() {
        let mut models = crate::tests::fake();
        models.ocr = Some(Arc::new(TooDense));
        let service = Service::new(models, TOKEN, "cpu").unwrap();
        let mut request = request();
        *request.uri_mut() = "/v1/read-lines".parse().unwrap();
        let response = service.clone().router().oneshot(request).await.unwrap();
        assert_eq!(response.status(), StatusCode::UNPROCESSABLE_ENTITY);
        let error: ErrorResponse =
            wire::decode(&to_bytes(response.into_body(), 4096).await.unwrap()).unwrap();
        assert_eq!(error.code, "ocr_work_limit");
        assert!(service.alive.load(Ordering::Acquire));
    }
}
