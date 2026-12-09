#[cfg(test)]
pub(crate) fn ready_remote(
    url: &str,
    token: &str,
    local: AppState,
) -> anyhow::Result<RemoteModels> {
    let remote = RemoteModels::new(url, token, local)?;
    *remote.circuit.lock().unwrap() = circuit::Circuit::Closed(0);
    Ok(remote)
}

#[cfg(test)]
mod tests {
    use super::*;
    use crate::AppState;
    use axum::{
        Router,
        body::Bytes,
        extract::State,
        http::{StatusCode, header},
        response::IntoResponse,
        routing::{get, post},
    };
    use std::sync::atomic::{AtomicUsize, Ordering};
    use std::sync::{Arc, Mutex};
    use std::time::{Duration, Instant};
    use taphoa_recognition::PointSegmenter;
    use taphoa_recognition::{Embedder, PointPrompt, Segment, SegmentError, Segmenter, wire};
    use taphoa_recognition::{
        MockEmbedder, MockPointSegmenter,
        ocr::{FakeReceiptOcr, FakeTextDetector},
    };
    const TOKEN: &str = "a-unit-test-token-at-least-32-characters";

    #[tokio::test]
    async fn worker_edge_health_only_accepts_runnable_states_on_edge() {
        let app =
            Router::new().route(
                "/healthz",
                get(
                    |headers: axum::http::HeaderMap,
                     axum::extract::State(state): axum::extract::State<
                        Arc<Mutex<&'static str>>,
                    >| async move {
                        assert_eq!(headers[header::AUTHORIZATION], format!("Bearer {TOKEN}"));
                        axum::Json(serde_json::json!({"state": *state.lock().unwrap()}))
                    },
                ),
            );
        let state = Arc::new(Mutex::new("running"));
        let listener = tokio::net::TcpListener::bind("127.0.0.1:0").await.unwrap();
        let url = format!("http://{}", listener.local_addr().unwrap());
        let app = app.with_state(state.clone());
        let server = tokio::spawn(async move { axum::serve(listener, app).await.unwrap() });
        let mut remote = RemoteModels::new(&url, TOKEN, AppState::default()).unwrap();
        assert!(
            remote.probe_health().await.is_err(),
            "edge state when edge is unconfigured"
        );
        remote.edge_embedder = true;
        for (value, ready) in [
            ("running", true),
            ("healthy", true),
            ("stopped", true),
            ("stopping", false),
            ("error", false),
            ("", false),
        ] {
            *state.lock().unwrap() = value;
            assert_eq!(remote.probe_health().await.is_ok(), ready, "{value}");
        }
        server.abort();
    }

    #[tokio::test]
    async fn detector_identity_is_rechecked_after_circuit_recovery_and_ttl() {
        let fixtures =
            std::path::Path::new(env!("CARGO_MANIFEST_DIR")).join("../recognition/tests/fixtures");
        let expected = taphoa_recognition::edge::ModelCard::load(
            &fixtures.join("edge-models.json"),
            &fixtures,
        )
        .unwrap()
        .detector
        .model;
        let calls = Arc::new(AtomicUsize::new(0));
        let counter = calls.clone();
        let identity = expected.clone();
        let app = Router::new().route(
            "/v2/capabilities",
            get(move || {
                let call = counter.fetch_add(1, Ordering::SeqCst);
                let checksum = if call.is_multiple_of(2) {
                    identity.sha256.clone()
                } else {
                    "0".repeat(64)
                };
                let model_key = identity.id.clone();
                async move {
                    (
                        [(header::CONTENT_TYPE, CONTENT_TYPE_V2)],
                        wire::encode(&CapabilitiesResponse {
                            version: VERSION_V2.into(),
                            provider: "cpu".into(),
                            models: vec![ModelCapability {
                                model_key,
                                dim: 0,
                                checksum,
                                preprocessing: DETECTOR_CAPABILITY.into(),
                            }],
                        })
                        .unwrap(),
                    )
                }
            }),
        );
        let listener = tokio::net::TcpListener::bind("127.0.0.1:0").await.unwrap();
        let url = format!("http://{}", listener.local_addr().unwrap());
        let server = tokio::spawn(async move { axum::serve(listener, app).await.unwrap() });
        let mut remote = RemoteModels::new(&url, TOKEN, AppState::default()).unwrap();
        remote.edge_detector = Some(expected);
        remote.set_health(0, Ok(()));
        tokio::task::spawn_blocking(move || {
            remote.check_edge_detector().unwrap();
            remote.check_edge_detector().unwrap();
            assert_eq!(calls.load(Ordering::SeqCst), 1);
            remote.set_health(1, Err(FailureReason::new("unit_failure")));
            remote.set_health(2, Ok(()));
            assert!(matches!(
                remote.check_edge_detector(),
                Err(CallError::Unavailable("worker_detector_model"))
            ));
            assert_eq!(calls.load(Ordering::SeqCst), 2);
            remote.check_edge_detector().unwrap();
            let mut verified = remote.detector_verified.lock().unwrap();
            *verified = Some((3, Instant::now() - DETECTOR_IDENTITY_TTL));
            drop(verified);
            assert!(matches!(
                remote.check_edge_detector(),
                Err(CallError::Unavailable("worker_detector_model"))
            ));
            assert_eq!(calls.load(Ordering::SeqCst), 4);
        })
        .await
        .unwrap();
        server.abort();
    }

    #[tokio::test]
    async fn finetune_client_authenticates_validates_and_opens_its_circuit() {
        let calls = Arc::new(AtomicUsize::new(0));
        let worker_calls = calls.clone();
        let app = Router::new().route(
            "/v2/finetune-store",
            post(move |headers: axum::http::HeaderMap, bytes: Bytes| {
                let calls = worker_calls.clone();
                async move {
                    assert_eq!(
                        headers[axum::http::header::AUTHORIZATION],
                        format!("Bearer {TOKEN}")
                    );
                    assert_eq!(headers[header::CONTENT_TYPE], CONTENT_TYPE_V2);
                    let request: FinetuneStoreRequest = wire::decode(&bytes).unwrap();
                    assert_eq!(request.positives.len(), 15);
                    assert_eq!(request.negatives.len(), 1);
                    let mut prototype = request.positives[0].clone();
                    if calls.fetch_add(1, Ordering::SeqCst) == 1 {
                        prototype[0] = 0.0;
                    }
                    (
                        [(header::CONTENT_TYPE, CONTENT_TYPE_V2)],
                        wire::encode(&FinetuneStoreResponse {
                            model_key: request.model_key,
                            dim: request.dim,
                            prototype,
                            accept_threshold: 0.75,
                            provider: "cuda".into(),
                        })
                        .unwrap(),
                    )
                }
            }),
        );
        let listener = tokio::net::TcpListener::bind("127.0.0.1:0").await.unwrap();
        let url = format!("http://{}", listener.local_addr().unwrap());
        let server = tokio::spawn(async move { axum::serve(listener, app).await.unwrap() });
        let remote = ready_remote(&url, TOKEN, AppState::default()).unwrap();
        let mut positive = vec![0.0; 384];
        positive[0] = 1.0;
        let mut negative = vec![0.0; 384];
        negative[1] = 1.0;
        let request = FinetuneStoreRequest {
            model_key: "test-model".into(),
            dim: 384,
            positives: vec![positive; 15],
            negatives: vec![negative],
            min_threshold: 0.6,
        };
        assert_eq!(
            remote.v2_finetune_store(&request).await.unwrap().provider,
            "cuda"
        );
        assert_eq!(
            remote
                .v2_finetune_store(&request)
                .await
                .err()
                .unwrap()
                .status,
            502
        );
        assert_eq!(
            remote
                .v2_finetune_store(&request)
                .await
                .err()
                .unwrap()
                .status,
            503
        );
        assert_eq!(calls.load(Ordering::SeqCst), 2);
        assert!(remote.healthy());
        server.abort();
    }
    #[tokio::test]
    async fn v2_client_checks_model_dimensions_and_view_order() {
        let app = Router::new()
            .route(
                "/v2/capabilities",
                get(|| async {
                    (
                        [(header::CONTENT_TYPE, CONTENT_TYPE_V2)],
                        wire::encode(&CapabilitiesResponse {
                            version: VERSION_V2.into(),
                            provider: "cpu".into(),
                            models: vec![ModelCapability {
                                model_key: "wide".into(),
                                dim: 768,
                                checksum: "ab".repeat(32),
                                preprocessing: "test".into(),
                            }],
                        })
                        .unwrap(),
                    )
                }),
            )
            .route(
                "/v2/embed-views",
                post(|bytes: Bytes| async move {
                    let request: EmbedViewsRequest = wire::decode(&bytes).unwrap();
                    let mut response = EmbedViewsResponse {
                        model_key: request.model_key,
                        dim: 768,
                        vectors: request
                            .views
                            .into_iter()
                            .map(|view| ViewVector {
                                id: view.id,
                                vector: vec![0.0; 768],
                            })
                            .collect(),
                        timings: TimingsMs::default(),
                    };
                    match request.deadline_ms {
                        1 => response.model_key = "wrong".into(),
                        2 => response.dim = 384,
                        3 => response.vectors.swap(0, 1),
                        4 => {
                            response.vectors[0].vector.pop();
                        }
                        _ => (),
                    }
                    (
                        [(header::CONTENT_TYPE, CONTENT_TYPE_V2)],
                        wire::encode(&response).unwrap(),
                    )
                }),
            )
            .route(
                "/v2/propose-embed",
                post(|bytes: Bytes| async move {
                    let request: ProposeEmbedRequest = wire::decode(&bytes).unwrap();
                    let mut response = ProposeEmbedResponse {
                        model_key: request.model_key,
                        dim: 768,
                        proposals: vec![ProposalViews {
                            id: 0,
                            bbox: [0.0, 0.0, 10.0, 10.0],
                            quality: 1.0,
                            area: 100,
                            views: PROPOSAL_VIEW_KINDS[..2]
                                .iter()
                                .map(|kind| ViewEmbedding {
                                    kind: (*kind).into(),
                                    vector: vec![0.0; 768],
                                })
                                .collect(),
                        }],
                        timings: TimingsMs::default(),
                    };
                    match request.deadline_ms {
                        1 => response.model_key = "wrong".into(),
                        2 => response.dim = 384,
                        3 => {
                            response.proposals[0].views[1].vector.pop();
                        }
                        _ => (),
                    }
                    (
                        [(header::CONTENT_TYPE, CONTENT_TYPE_V2)],
                        wire::encode(&response).unwrap(),
                    )
                }),
            );
        let listener = tokio::net::TcpListener::bind("127.0.0.1:0").await.unwrap();
        let remote = ready_remote(
            &format!("http://{}", listener.local_addr().unwrap()),
            TOKEN,
            AppState::default(),
        )
        .unwrap();
        let server = tokio::spawn(async move { axum::serve(listener, app).await.unwrap() });
        assert_eq!(remote.v2_capabilities().await.unwrap().models[0].dim, 768);
        let request = |deadline_ms| EmbedViewsRequest {
            model_key: "wide".into(),
            deadline_ms,
            views: ["z", "a"]
                .into_iter()
                .map(|id| ViewInput {
                    id: id.into(),
                    bytes: vec![],
                    bbox: None,
                    view_kind: "primary".into(),
                })
                .collect(),
        };
        assert_eq!(
            remote.v2_embed_views(request(5000)).await.unwrap().vectors[0].id,
            "z"
        );
        for invalid in 1..=4 {
            assert!(
                remote.v2_embed_views(request(invalid)).await.is_err(),
                "case {invalid}"
            );
        }
        let request = |model_key: &str, deadline_ms| ProposeEmbedRequest {
            image: vec![],
            model_key: model_key.into(),
            max_proposals: 1,
            max_extra_views: 1,
            deadline_ms,
        };
        let valid = remote
            .v2_propose_embed(request("wide", 5000))
            .await
            .unwrap();
        assert_eq!(valid.proposals[0].views.len(), 2);
        assert_eq!(
            remote
                .v2_propose_embed(request("unknown", 5000))
                .await
                .unwrap_err()
                .status,
            400
        );
        for (invalid, field) in [(1, "model_key"), (2, "dim"), (3, "view vector")] {
            assert_eq!(
                remote
                    .v2_propose_embed(request("wide", invalid))
                    .await
                    .unwrap_err()
                    .status,
                502,
                "invalid {field}"
            );
        }
        server.abort();
    }

    struct Local(Arc<AtomicUsize>);
    impl Segmenter for Local {
        fn segment(&self, _: &[u8]) -> Result<Vec<Segment>, SegmentError> {
            self.0.fetch_add(1, Ordering::SeqCst);
            Ok(vec![])
        }
    }
    #[derive(Clone)]
    struct Fake {
        status: Arc<AtomicUsize>,
        calls: Arc<AtomicUsize>,
        encodes: Arc<AtomicUsize>,
        decodes: Arc<AtomicUsize>,
        health_calls: Arc<AtomicUsize>,
        capability_calls: Arc<AtomicUsize>,
        health_hangs: Arc<std::sync::atomic::AtomicBool>,
        peers: Arc<Mutex<std::collections::HashSet<std::net::SocketAddr>>>,
    }
    async fn fake_segment(
        State(state): State<Fake>,
        axum::extract::ConnectInfo(peer): axum::extract::ConnectInfo<std::net::SocketAddr>,
    ) -> axum::response::Response {
        state.peers.lock().unwrap().insert(peer);
        state.calls.fetch_add(1, Ordering::SeqCst);
        (
            StatusCode::from_u16(state.status.load(Ordering::SeqCst) as u16).unwrap(),
            [(header::CONTENT_TYPE, CONTENT_TYPE)],
            wire::encode(&Vec::<Segment>::new()).unwrap(),
        )
            .into_response()
    }
    async fn fake_health(
        State(state): State<Fake>,
        axum::extract::ConnectInfo(peer): axum::extract::ConnectInfo<std::net::SocketAddr>,
    ) -> axum::response::Response {
        state.peers.lock().unwrap().insert(peer);
        state.health_calls.fetch_add(1, Ordering::SeqCst);
        if state.health_hangs.load(Ordering::SeqCst) {
            std::future::pending::<()>().await;
        }
        (
            StatusCode::from_u16(state.status.load(Ordering::SeqCst) as u16).unwrap(),
            axum::Json(Health {
                status: "ready".into(),
                provider: "cpu".into(),
                loaded: vec!["sam".into(), "dinov2".into(), "ocr".into()],
                version: "test".into(),
            }),
        )
            .into_response()
    }
    async fn fake_capabilities(State(state): State<Fake>) -> axum::response::Response {
        state.capability_calls.fetch_add(1, Ordering::SeqCst);
        (
            [(header::CONTENT_TYPE, CONTENT_TYPE_V2)],
            wire::encode(&CapabilitiesResponse {
                version: VERSION_V2.into(),
                provider: "cpu".into(),
                models: vec![],
            })
            .unwrap(),
        )
            .into_response()
    }
    async fn fake_encode(State(state): State<Fake>) -> axum::response::Response {
        let id = state.encodes.fetch_add(1, Ordering::SeqCst);
        (
            [(header::CONTENT_TYPE, CONTENT_TYPE)],
            wire::encode(&EncodingResponse {
                handle: id.to_string(),
                width: 2,
                height: 2,
            })
            .unwrap(),
        )
            .into_response()
    }
    async fn fake_decode(State(state): State<Fake>, bytes: Bytes) -> axum::response::Response {
        let _: PointsRequest = wire::decode(&bytes).unwrap();
        if state.decodes.fetch_add(1, Ordering::SeqCst) == 0 {
            return (
                StatusCode::GONE,
                [(header::CONTENT_TYPE, CONTENT_TYPE)],
                wire::encode(&ErrorResponse {
                    code: "unknown_encoding".into(),
                    message: "gone".into(),
                })
                .unwrap(),
            )
                .into_response();
        }
        (
            [(header::CONTENT_TYPE, CONTENT_TYPE)],
            wire::encode(&PointResponse {
                segment: Segment {
                    bbox: [0., 0., 2., 2.],
                    score: 1.,
                    area: 4,
                },
                width: 2,
                height: 2,
                mask: vec![15],
            })
            .unwrap(),
        )
            .into_response()
    }
    async fn worker() -> (String, Fake, tokio::task::JoinHandle<()>) {
        let fake = Fake {
            status: Arc::new(AtomicUsize::new(200)),
            calls: Arc::new(AtomicUsize::new(0)),
            encodes: Arc::new(AtomicUsize::new(0)),
            decodes: Arc::new(AtomicUsize::new(0)),
            health_calls: Arc::new(AtomicUsize::new(0)),
            capability_calls: Arc::new(AtomicUsize::new(0)),
            health_hangs: Arc::new(std::sync::atomic::AtomicBool::new(false)),
            peers: Arc::new(Mutex::new(std::collections::HashSet::new())),
        };
        let router = Router::new()
            .route("/v1/segment", post(fake_segment))
            .route("/v1/encode", post(fake_encode))
            .route("/v1/decode-points", post(fake_decode))
            .route("/healthz", get(fake_health))
            .route("/v2/capabilities", get(fake_capabilities))
            .with_state(fake.clone());
        let listener = tokio::net::TcpListener::bind("127.0.0.1:0").await.unwrap();
        let url = format!("http://{}", listener.local_addr().unwrap());
        let task = tokio::spawn(async move {
            axum::serve(
                listener,
                router.into_make_service_with_connect_info::<std::net::SocketAddr>(),
            )
            .await
            .unwrap();
        });
        (url, fake, task)
    }
    fn local() -> (AppState, Arc<AtomicUsize>) {
        let calls = Arc::new(AtomicUsize::new(0));
        (
            AppState {
                segmenter: Some(Arc::new(Local(calls.clone()))),
                point_segmenter: Some(Arc::new(MockPointSegmenter::default())),
                embedder: Some(Arc::new(MockEmbedder)),
                receipt_ocr: Some(Arc::new(FakeReceiptOcr::default())),
                text_detector: Some(Arc::new(FakeTextDetector::default())),
                ..AppState::default()
            },
            calls,
        )
    }
    async fn segment(remote: Arc<RemoteModels>) -> Result<Vec<Segment>, SegmentError> {
        tokio::task::spawn_blocking(move || remote.segment(&[1]))
            .await
            .unwrap()
    }
    #[tokio::test]
    async fn unsupported_worker_route_falls_back_without_opening_the_breaker() {
        let (url, fake, task) = worker().await;
        let (local, local_calls) = local();
        let remote = Arc::new(ready_remote(&url, TOKEN, local).unwrap());

        fake.status.store(501, Ordering::SeqCst);
        segment(remote.clone()).await.unwrap();
        assert_eq!(local_calls.load(Ordering::SeqCst), 1);
        fake.status.store(200, Ordering::SeqCst);
        segment(remote.clone()).await.unwrap();
        assert_eq!(local_calls.load(Ordering::SeqCst), 1);
        assert_eq!(fake.calls.load(Ordering::SeqCst), 2);
        task.abort();
    }

    #[tokio::test]
    async fn success_5xx_breaker_stays_open_until_health_recovery() {
        let (url, fake, task) = worker().await;
        let (local, local_calls) = local();
        let remote = Arc::new(ready_remote(&url, TOKEN, local).unwrap());
        segment(remote.clone()).await.unwrap();
        fake.status.store(503, Ordering::SeqCst);
        segment(remote.clone()).await.unwrap();
        segment(remote.clone()).await.unwrap();
        assert_eq!(fake.calls.load(Ordering::SeqCst), 2);
        assert_eq!(local_calls.load(Ordering::SeqCst), 2);
        assert!(remote.ticket().is_err());
        let generation = remote.circuit.lock().unwrap().generation();
        fake.status.store(200, Ordering::SeqCst);
        remote.set_health(generation, remote.probe_health().await);
        segment(remote.clone()).await.unwrap();
        assert!(remote.healthy());
        assert_eq!(local_calls.load(Ordering::SeqCst), 2);
        assert_eq!(fake.calls.load(Ordering::SeqCst), 3);
        task.abort();
    }
    #[tokio::test]
    async fn fresh_tls_connection_survives_800ms_delayed_accept() {
        use rustls::pki_types::{CertificateDer, PrivateKeyDer, pem::PemObject};
        use tokio::io::{AsyncReadExt, AsyncWriteExt};
        // Public, test-only certificate/key; no runtime key generation.
        let certificate = include_bytes!("../../tests/fixtures/remote-tls/cert.pem");
        let key = include_bytes!("../../tests/fixtures/remote-tls/key.pem");
        let _ = rustls::crypto::ring::default_provider().install_default();
        let tls = rustls::ServerConfig::builder()
            .with_no_client_auth()
            .with_single_cert(
                vec![CertificateDer::from_pem_slice(certificate).unwrap()],
                PrivateKeyDer::from_pem_slice(key).unwrap(),
            )
            .unwrap();
        let listener = tokio::net::TcpListener::bind("127.0.0.1:0").await.unwrap();
        let url = format!("https://{}", listener.local_addr().unwrap());
        let task = tokio::spawn(async move {
            tokio::time::sleep(Duration::from_millis(800)).await;
            let (socket, _) = listener.accept().await.unwrap();
            let mut socket = tokio_rustls::TlsAcceptor::from(Arc::new(tls))
                .accept(socket)
                .await
                .unwrap();
            let mut head = Vec::new();
            loop {
                head.push(socket.read_u8().await.unwrap());
                if head.ends_with(b"\r\n\r\n") {
                    break;
                }
            }
            let head = String::from_utf8(head).unwrap();
            assert!(head.starts_with("POST /v1/segment HTTP/1.1"));
            let size: usize = head
                .lines()
                .find_map(|line| line.strip_prefix("content-length: "))
                .unwrap()
                .parse()
                .unwrap();
            socket.read_exact(&mut vec![0; size]).await.unwrap();
            let body = wire::encode(&Vec::<Segment>::new()).unwrap();
            socket.write_all(format!("HTTP/1.1 200 OK\r\ncontent-type: {CONTENT_TYPE}\r\ncontent-length: {}\r\nconnection: close\r\n\r\n", body.len()).as_bytes()).await.unwrap();
            socket.write_all(&body).await.unwrap();
            socket.shutdown().await.unwrap();
        });
        let (local, local_calls) = local();
        let mut remote = ready_remote(&url, TOKEN, local).unwrap();
        remote.client = RemoteModels::client_builder()
            .add_root_certificate(reqwest::Certificate::from_pem(certificate).unwrap())
            .build()
            .unwrap();
        let started = Instant::now();
        segment(Arc::new(remote)).await.unwrap();
        assert!(started.elapsed() >= Duration::from_millis(800));
        assert_eq!(local_calls.load(Ordering::SeqCst), 0);
        task.await.unwrap();
    }
    async fn wait_health(remote: &RemoteModels, healthy: bool) {
        tokio::time::timeout(Duration::from_secs(4), async {
            while remote.healthy() != healthy {
                tokio::time::sleep(Duration::from_millis(10)).await;
            }
        })
        .await
        .expect("monitor must update breaker");
    }
    #[tokio::test]
    async fn background_monitor_opens_recovers_and_open_calls_never_contact_worker() {
        let (url, fake, task) = worker().await;
        let (local, local_calls) = local();
        let remote = Arc::new(RemoteModels::new(&url, TOKEN, local).unwrap());
        assert!(!remote.healthy());
        segment(remote.clone()).await.unwrap();
        assert_eq!(fake.calls.load(Ordering::SeqCst), 0);
        let (stop, stopped) = tokio::sync::watch::channel(false);
        let monitor = remote.spawn_monitor_with_interval(stopped, Duration::from_millis(50));
        wait_health(&remote, true).await;
        segment(remote.clone()).await.unwrap();
        assert_eq!(fake.calls.load(Ordering::SeqCst), 1);
        fake.health_hangs.store(true, Ordering::SeqCst);
        wait_health(&remote, false).await;
        let reached = fake.calls.swap(0, Ordering::SeqCst);
        assert_eq!(reached, 1);
        for _ in 0..3 {
            segment(remote.clone()).await.unwrap();
        }
        assert_eq!(fake.calls.load(Ordering::SeqCst), 0);
        assert_eq!(local_calls.load(Ordering::SeqCst), 4);
        fake.health_hangs.store(false, Ordering::SeqCst);
        wait_health(&remote, true).await;
        segment(remote.clone()).await.unwrap();
        assert_eq!(fake.calls.load(Ordering::SeqCst), 1);
        stop.send_replace(true);
        tokio::time::timeout(Duration::from_millis(250), monitor)
            .await
            .unwrap()
            .unwrap();
        task.abort();
    }
    #[tokio::test]
    async fn health_connection_is_reused_for_inference() {
        let (url, fake, task) = worker().await;
        let (local, _) = local();
        let remote = Arc::new(ready_remote(&url, TOKEN, local).unwrap());
        assert!(remote.probe_health().await.is_ok());
        segment(remote.clone()).await.unwrap();
        assert!(remote.probe_health().await.is_ok());
        assert_eq!(fake.health_calls.load(Ordering::SeqCst), 2);
        assert_eq!(fake.calls.load(Ordering::SeqCst), 1);
        assert_eq!(
            fake.peers.lock().unwrap().len(),
            1,
            "health and inference share one HTTP/1 connection"
        );
        task.abort();
    }
    #[tokio::test]
    async fn healthy_monitor_tick_does_not_discard_inflight_user_failure() {
        let remote = ready_remote("http://127.0.0.1:1", TOKEN, AppState::default()).unwrap();
        let ticket = remote.ticket().unwrap();
        remote.set_health(ticket.generation, Ok(()));
        remote.finish(ticket, Some(FailureReason::new("worker_connect")));
        assert!(!remote.healthy());
    }
    #[tokio::test]
    async fn monitor_shutdown_cancels_inflight_health() {
        let (url, fake, task) = worker().await;
        fake.health_hangs.store(true, Ordering::SeqCst);
        let remote = Arc::new(RemoteModels::new(&url, TOKEN, AppState::default()).unwrap());
        let (stop, stopped) = tokio::sync::watch::channel(false);
        let monitor = remote.spawn_monitor(stopped);
        while fake.health_calls.load(Ordering::SeqCst) == 0 {
            tokio::task::yield_now().await;
        }
        stop.send_replace(true);
        tokio::time::timeout(Duration::from_millis(250), monitor)
            .await
            .unwrap()
            .unwrap();
        task.abort();
    }
    #[tokio::test]
    async fn stale_health_success_cannot_close_newer_request_failure() {
        let remote = ready_remote("http://127.0.0.1:1", TOKEN, AppState::default()).unwrap();
        let generation = remote.circuit.lock().unwrap().generation();
        remote.finish(
            remote.ticket().unwrap(),
            Some(FailureReason::new("worker_connect")),
        );
        remote.set_health(generation, Ok(()));
        assert!(!remote.healthy());
    }
    #[tokio::test]
    async fn transport_failure_uses_local_once_and_missing_local_is_retryable() {
        let listener = std::net::TcpListener::bind("127.0.0.1:0").unwrap();
        let url = format!("http://{}", listener.local_addr().unwrap());
        drop(listener);
        let (local, calls) = local();
        let remote = Arc::new(ready_remote(&url, TOKEN, local).unwrap());
        segment(remote.clone()).await.unwrap();
        segment(remote.clone()).await.unwrap();
        assert_eq!(calls.load(Ordering::SeqCst), 2);
        assert!(matches!(
            *remote.circuit.lock().unwrap(),
            Circuit::Open { .. }
        ));
        let remote = Arc::new(ready_remote(&url, TOKEN, AppState::default()).unwrap());
        let error = segment(remote).await.unwrap_err();
        assert!(matches!(
            error,
            SegmentError::Remote(RemoteError { status: 503, .. })
        ));
    }
    #[tokio::test]
    async fn client_error_is_returned_with_no_fallback_or_breaker() {
        let (url, fake, task) = worker().await;
        fake.status.store(422, Ordering::SeqCst);
        let (local, calls) = local();
        let remote = Arc::new(ready_remote(&url, TOKEN, local).unwrap());
        let error = segment(remote.clone()).await.unwrap_err();
        assert!(matches!(
            error,
            SegmentError::Remote(RemoteError { status: 422, .. })
        ));
        assert_eq!(calls.load(Ordering::SeqCst), 0);
        assert!(matches!(
            *remote.circuit.lock().unwrap(),
            Circuit::Closed(_)
        ));
        task.abort();
    }
    #[tokio::test]
    async fn unknown_handle_reencodes_once_and_updates_cached_handle() {
        let (url, fake, task) = worker().await;
        let (local, _) = local();
        let remote = Arc::new(ready_remote(&url, TOKEN, local).unwrap());
        tokio::task::spawn_blocking(move || {
            let encoding = remote.encode(&[1]).unwrap();
            let points = [PointPrompt {
                x: 1.,
                y: 1.,
                label: 1,
            }];
            assert_eq!(
                remote
                    .decode_points(&encoding, &points)
                    .unwrap()
                    .mask
                    .as_raw(),
                &[255; 4]
            );
            remote.decode_points(&encoding, &points).unwrap();
        })
        .await
        .unwrap();
        assert_eq!(fake.encodes.load(Ordering::SeqCst), 2);
        assert_eq!(fake.decodes.load(Ordering::SeqCst), 3);
        task.abort();
    }
    #[tokio::test]
    async fn warm_reads_breaker_without_health_call_and_loads_local_when_down() {
        let (url, fake, task) = worker().await;
        let (mut local, _) = local();
        local.embedder = None;
        let loads = Arc::new(AtomicUsize::new(0));
        let count = loads.clone();
        local.models.dino = Some(crate::model_holder::ModelHolder::new(
            "dinov2",
            Duration::ZERO,
            move || {
                count.fetch_add(1, Ordering::SeqCst);
                Ok(Arc::new(MockEmbedder) as Arc<dyn Embedder>)
            },
        ));
        let mut state = local.clone();
        state.remote_models = Some(Arc::new(ready_remote(&url, TOKEN, local).unwrap()));
        let warm = crate::recognition::warm::warm_models(&state).await.unwrap();
        assert_eq!(
            serde_json::to_value(warm).unwrap()["sam"]["backend"],
            "remote"
        );
        assert_eq!(loads.load(Ordering::SeqCst), 0);
        assert_eq!(fake.health_calls.load(Ordering::SeqCst), 0);
        // Warm must reach the worker once so a sleeping container wakes and loads models.
        assert_eq!(fake.capability_calls.load(Ordering::SeqCst), 1);
        fake.status.store(503, Ordering::SeqCst);
        let remote = state.remote_models.as_ref().unwrap();
        let generation = remote.circuit.lock().unwrap().generation();
        remote.set_health(generation, remote.probe_health().await);
        let warm = crate::recognition::warm::warm_models(&state).await.unwrap();
        assert_eq!(
            serde_json::to_value(warm).unwrap()["dinov2"]["backend"],
            "local"
        );
        assert_eq!(loads.load(Ordering::SeqCst), 1);
        task.abort();
    }
    #[tokio::test]
    async fn warm_loads_local_ocr_when_edge_worker_cannot_serve_it() {
        let (url, fake, task) = worker().await;
        let (local, _) = local();
        let mut local = local;
        let loads = Arc::new(AtomicUsize::new(0));
        let count = loads.clone();
        local.models.ocr = Some(crate::model_holder::ModelHolder::new(
            "ocr",
            Duration::ZERO,
            move || {
                count.fetch_add(1, Ordering::SeqCst);
                anyhow::bail!("ocr fixture is not loadable")
            },
        ));
        let mut state = local.clone();
        let mut remote = ready_remote(&url, TOKEN, local.clone()).unwrap();
        // Without an edge worker the legacy worker is assumed to serve OCR itself.
        state.remote_models = Some(Arc::new(remote));
        crate::recognition::warm::warm_models(&state).await.unwrap();
        assert_eq!(loads.load(Ordering::SeqCst), 0);
        remote = ready_remote(&url, TOKEN, local).unwrap();
        remote.edge_embedder = true;
        state.remote_models = Some(Arc::new(remote));
        let warm = crate::recognition::warm::warm_models(&state).await.unwrap();
        let warm = serde_json::to_value(warm).unwrap();
        assert_eq!(warm["sam"]["backend"], "remote");
        assert_eq!(warm["dinov2"]["backend"], "remote");
        // The wake call still happens, and the local OCR family was asked to load.
        assert_eq!(fake.capability_calls.load(Ordering::SeqCst), 2);
        assert_eq!(loads.load(Ordering::SeqCst), 1);
        task.abort();
    }
    #[tokio::test]
    async fn cancelled_load_result_is_not_used_for_local_inference() {
        let remote = ready_remote("http://127.0.0.1:1", TOKEN, AppState::default()).unwrap();
        let error = tokio::task::spawn_blocking(move || {
            let control =
                taphoa_recognition::work::WorkControl::new(Instant::now() + Duration::from_secs(1));
            taphoa_recognition::work::scope(Some(control.clone()), || {
                remote
                    .local_lease(async {
                        control.cancel();
                        Ok(42)
                    })
                    .unwrap_err()
            })
        })
        .await
        .unwrap();
        assert_eq!(error.status, StatusCode::SERVICE_UNAVAILABLE);
    }
    #[tokio::test]
    async fn stale_success_cannot_close_a_newer_open_circuit() {
        let (url, _, task) = worker().await;
        let (local, _) = local();
        let remote = ready_remote(&url, TOKEN, local).unwrap();
        let old = remote.ticket().unwrap();
        let failed = remote.ticket().unwrap();
        remote.finish(failed, Some(FailureReason::new("worker_timeout")));
        remote.finish(old, None);
        assert!(matches!(
            *remote.circuit.lock().unwrap(),
            Circuit::Open { .. }
        ));
        task.abort();
    }
}

#[cfg(test)]
mod security_tests {
    use super::*;
    use crate::AppState;
    use axum::{
        Router,
        body::{Body, Bytes},
        routing::get,
    };
    use futures_util::StreamExt;
    use std::time::Duration;
    #[test]
    fn inference_transport_matrix_requires_encryption_unless_explicitly_overridden() {
        for url in [
            "http://127.0.0.1:8090",
            "http://127.12.3.4",
            "http://localhost",
            "http://LOCALHOST.",
            "http://[::1]",
            "http://[::ffff:127.0.0.1]",
            "https://inference.example",
            "https://192.168.1.20",
        ] {
            assert!(validate_url(url, false).is_ok(), "{url}");
        }
        for url in [
            "http://example.com",
            "http://192.168.1.20",
            "http://10.0.0.2",
            "http://[::]",
            "http://0.0.0.0",
            "http://127.0.0.1.evil",
            "http://worker.localhost",
        ] {
            assert!(
                validate_url(url, false)
                    .unwrap_err()
                    .to_string()
                    .contains("INFERENCE_ALLOW_PLAINTEXT=1"),
                "{url}"
            );
            assert!(validate_url(url, true).is_ok(), "{url}");
        }
        for url in [
            "ftp://example.com",
            "https://user:secret@example.com",
            "http://localhost?token=secret",
            "http://localhost#fragment",
        ] {
            assert!(validate_url(url, false).is_err());
            assert!(validate_url(url, true).is_err());
        }
        let config = |value: &str| {
            crate::config::Config::from_lookup(|name| match name {
                "CLERK_ISSUER" => Some("https://local.clerk.accounts.dev".into()),
                "INFERENCE_URL" => Some("http://192.168.1.20".into()),
                "INFERENCE_TOKEN" => Some("a-test-token-that-is-at-least-32-characters".into()),
                "INFERENCE_ALLOW_PLAINTEXT" => Some(value.into()),
                _ => None,
            })
        };
        assert!(config("0").is_err());
        assert!(config("true").is_err());
        assert!(config("1").unwrap().inference_allow_plaintext);
    }
    #[tokio::test]
    async fn edge_health_is_runnable_without_waking_it_and_sends_bearer_token() {
        let token = "health-test-token-with-at-least-32-characters";
        let app = Router::new().route(
            "/healthz",
            get(move |headers: axum::http::HeaderMap| async move {
                assert_eq!(
                    headers[axum::http::header::AUTHORIZATION],
                    format!("Bearer {token}")
                );
                axum::Json(serde_json::json!({"state": "stopped"}))
            }),
        );
        let listener = tokio::net::TcpListener::bind("127.0.0.1:0").await.unwrap();
        let url = format!("http://{}", listener.local_addr().unwrap());
        let server = tokio::spawn(async move { axum::serve(listener, app).await.unwrap() });
        let mut remote = RemoteModels::new(&url, token, AppState::default()).unwrap();
        remote.edge_embedder = true;
        assert!(remote.probe_health().await.is_ok());
        server.abort();
    }

    #[tokio::test]
    async fn oversized_chunked_health_is_stopped_before_body_completion() {
        let app = Router::new().route(
            "/healthz",
            get(|| async {
                let chunks = futures_util::stream::iter(
                    (0..16).map(|_| Ok::<_, std::io::Error>(Bytes::from(vec![b'x'; 1024]))),
                );
                // Never completes: bytes() would wait until the 2 s timeout.
                Body::from_stream(chunks.chain(futures_util::stream::pending()))
            }),
        );
        let listener = tokio::net::TcpListener::bind("127.0.0.1:0").await.unwrap();
        let url = format!("http://{}", listener.local_addr().unwrap());
        let server = tokio::spawn(async move {
            axum::serve(listener, app).await.unwrap();
        });
        let remote = ready_remote(
            &url,
            "health-test-token-with-at-least-32-characters",
            AppState::default(),
        )
        .unwrap();
        let response = remote
            .client
            .get(format!("{url}/healthz"))
            .send()
            .await
            .unwrap();
        assert!(response.content_length().is_none());
        drop(response);
        assert!(
            tokio::time::timeout(Duration::from_millis(250), remote.probe_health())
                .await
                .expect("must stop at 4 KiB without waiting for the full body")
                .is_err()
        );
        server.abort();
    }
}

#[cfg(test)]
mod ocr_limit_tests {
    use super::*;
    use crate::AppState;
    use axum::{
        Router,
        http::{StatusCode, header},
        routing::post,
    };
    use std::sync::Arc;
    use std::sync::atomic::{AtomicUsize, Ordering};
    use taphoa_recognition::ocr::{OcrError, OcrLine, ReceiptOcr};
    use taphoa_recognition::wire;
    struct Local(Arc<AtomicUsize>);
    impl ReceiptOcr for Local {
        fn read_lines(&self, _: &[u8]) -> Result<Vec<OcrLine>, OcrError> {
            self.0.fetch_add(1, Ordering::SeqCst);
            Ok(Vec::new())
        }
    }
    #[tokio::test]
    async fn worker_ocr_work_limit_is_a_client_error_and_never_falls_back() {
        let router = Router::new().route(
            "/v1/read-lines",
            post(|| async {
                (
                    StatusCode::UNPROCESSABLE_ENTITY,
                    [(header::CONTENT_TYPE, CONTENT_TYPE)],
                    wire::encode(&ErrorResponse {
                        code: "ocr_work_limit".into(),
                        message: "too many text boxes".into(),
                    })
                    .unwrap(),
                )
            }),
        );
        let listener = tokio::net::TcpListener::bind("127.0.0.1:0").await.unwrap();
        let url = format!("http://{}", listener.local_addr().unwrap());
        let task = tokio::spawn(async move {
            axum::serve(listener, router).await.unwrap();
        });
        let calls = Arc::new(AtomicUsize::new(0));
        let local = AppState {
            receipt_ocr: Some(Arc::new(Local(calls.clone()))),
            ..AppState::default()
        };
        let remote = Arc::new(
            ready_remote(&url, "receipt-test-token-at-least-32-characters", local).unwrap(),
        );
        let copy = remote.clone();
        let error = tokio::task::spawn_blocking(move || copy.read_lines(&[0]))
            .await
            .unwrap()
            .unwrap_err();
        let OcrError::Remote(error) = error else {
            panic!("expected client error")
        };
        assert_eq!(api_error(error).status, StatusCode::UNPROCESSABLE_ENTITY);
        assert_eq!(calls.load(Ordering::SeqCst), 0);
        assert!(matches!(
            *remote.circuit.lock().unwrap(),
            Circuit::Closed(_)
        ));
        task.abort();
    }
}

#[cfg(test)]
mod crop_transport_tests {
    use super::transport::{crops_per_request, transport_crops};
    use super::*;
    use crate::AppState;
    use std::sync::{Arc, Mutex};
    use taphoa_recognition::wire;

    fn embedding_request(crops: &[image::RgbImage], side: u32) -> CropsRequest {
        transport_crops(crops, side, None)
    }
    #[test]
    fn remote_crop_tensors_match_local_exactly_at_every_side() {
        let crop = image::RgbImage::from_fn(371, 193, |x, y| {
            image::Rgb([(x % 256) as u8, (y % 256) as u8, ((x + y) % 256) as u8])
        });
        for side in (56..=224).step_by(14) {
            let request = embedding_request(std::slice::from_ref(&crop), side);
            let decoded: CropsRequest = wire::decode(&wire::encode(&request).unwrap()).unwrap();
            let rgb = &decoded.crops[0];
            let worker =
                image::RgbImage::from_raw(rgb.width, rgb.height, rgb.pixels.clone()).unwrap();
            let mut local_tensor = vec![0.; 3 * side as usize * side as usize];
            let mut worker_tensor = local_tensor.clone();
            taphoa_recognition::crop::normalize_into(&crop, &mut local_tensor, side);
            taphoa_recognition::crop::normalize_into(&worker, &mut worker_tensor, side);
            assert_eq!(local_tensor, worker_tensor, "side {side}");
        }
    }
    #[tokio::test]
    async fn large_crops_reach_worker_in_bounded_batches() {
        use axum::{Router, body::Bytes, http::header, routing::post};
        use std::sync::atomic::{AtomicUsize, Ordering};
        let calls = Arc::new(AtomicUsize::new(0));
        let seen = calls.clone();
        let app = Router::new().route(
            "/v1/embed-crops",
            post(move |bytes: Bytes| {
                let seen = seen.clone();
                async move {
                    let request: CropsRequest = wire::decode(&bytes).unwrap();
                    let side = request.crops[0].width;
                    for crop in &request.crops {
                        assert_eq!((crop.width, crop.height), (side, side));
                        assert!(side <= 224);
                    }
                    seen.fetch_add(1, Ordering::SeqCst);
                    (
                        [(header::CONTENT_TYPE, CONTENT_TYPE)],
                        wire::encode(&EmbeddingResponse {
                            model: format!("dinov2-vits14-onnx@1/{side}"),
                            dim: 384,
                            vectors: vec![vec![1. / (384f32).sqrt(); 384]; request.crops.len()],
                        })
                        .unwrap(),
                    )
                }
            }),
        );
        let listener = tokio::net::TcpListener::bind("127.0.0.1:0").await.unwrap();
        let url = format!("http://{}", listener.local_addr().unwrap());
        let server = tokio::spawn(async move {
            axum::serve(listener, app).await.unwrap();
        });
        let remote = ready_remote(
            &url,
            "a-crop-transport-token-at-least-32-characters",
            AppState::default(),
        )
        .unwrap();
        // Incompressible full-size RGB exceeds the wire limit even as PNG.
        let mut noise = 0x12345678u32;
        let large = image::RgbImage::from_fn(2200, 1700, |_, _| {
            noise ^= noise << 13;
            noise ^= noise >> 17;
            noise ^= noise << 5;
            image::Rgb([noise as u8, (noise >> 8) as u8, (noise >> 16) as u8])
        });
        let mut png = std::io::Cursor::new(Vec::new());
        large.write_to(&mut png, image::ImageFormat::Png).unwrap();
        assert!(png.get_ref().len() > BODY_LIMIT);
        let mut crops = vec![image::RgbImage::new(32, 64); 8];
        crops.push(large);
        let result = tokio::task::spawn_blocking(move || remote.embed_crops(&crops))
            .await
            .unwrap()
            .unwrap();
        assert_eq!(result.len(), 9);
        // Nine crops at the default side fit one request; oversized originals are resized.
        assert_eq!(calls.load(Ordering::SeqCst), 1);
        server.abort();
    }
    #[tokio::test]
    async fn a_twenty_detection_scan_embeds_in_one_worker_call() {
        use axum::{Router, body::Bytes, http::header, routing::post};
        let sizes = Arc::new(Mutex::new(Vec::new()));
        let seen = sizes.clone();
        let app = Router::new()
            .route(
                "/v1/embed-crops",
                post(move |bytes: Bytes| {
                    let seen = seen.clone();
                    async move {
                        let request: CropsRequest = wire::decode(&bytes).unwrap();
                        seen.lock().unwrap().push(request.crops.len());
                        (
                            [(header::CONTENT_TYPE, CONTENT_TYPE)],
                            wire::encode(&EmbeddingResponse {
                                model: "dinov2-vits14-onnx@1/112".into(),
                                dim: 384,
                                vectors: vec![vec![1. / (384f32).sqrt(); 384]; request.crops.len()],
                            })
                            .unwrap(),
                        )
                    }
                }),
            )
            .layer(axum::extract::DefaultBodyLimit::max(BODY_LIMIT));
        let listener = tokio::net::TcpListener::bind("127.0.0.1:0").await.unwrap();
        let url = format!("http://{}", listener.local_addr().unwrap());
        let server = tokio::spawn(async move {
            axum::serve(listener, app).await.unwrap();
        });
        let remote = ready_remote(
            &url,
            "a-crop-transport-token-at-least-32-characters",
            AppState::default(),
        )
        .unwrap();
        assert_eq!(remote.side, 112);
        let remote = Arc::new(remote);
        for (count, expected) in [
            (20usize, vec![20usize]),
            (64, vec![64]),
            (65, vec![64, 1]),
            (130, vec![64, 64, 2]),
        ] {
            sizes.lock().unwrap().clear();
            let remote = remote.clone();
            let crops = vec![image::RgbImage::new(40, 40); count];
            let vectors = tokio::task::spawn_blocking(move || remote.embed_crops(&crops))
                .await
                .unwrap()
                .unwrap();
            assert_eq!(vectors.len(), count);
            assert_eq!(*sizes.lock().unwrap(), expected);
        }
        server.abort();
    }
    #[test]
    fn crop_batches_are_few_and_fit_the_worker_and_wire_limits() {
        // A 20-detection scan is one worker round trip at the default side.
        assert_eq!(crops_per_request(112), 64);
        assert_eq!(crops_per_request(224), 27);
        for side in (56..=224).step_by(14) {
            let per_request = crops_per_request(side);
            assert!((1..=64).contains(&per_request));
            // Real encoded request of a full batch, and of one crop more than fits.
            let crop = image::RgbImage::new(300, 200);
            let full = wire::encode(&embedding_request(&vec![crop.clone(); per_request], side))
                .unwrap()
                .len();
            assert!(full < 4 * 1024 * 1024, "side {side}: {full} bytes");
            assert!(full < BODY_LIMIT);
            if per_request < 64 {
                let over = wire::encode(&embedding_request(&vec![crop; per_request + 1], side))
                    .unwrap()
                    .len();
                assert!(over > 4 * 1024 * 1024, "side {side}");
            }
        }
    }
    #[test]
    fn oversized_crop_and_maximum_batches_fit_the_wire_limit() {
        let crop = image::RgbImage::new(4096, 4096);
        assert!(
            wire::encode(&CropsRequest {
                crops: vec![RgbCrop {
                    width: 4096,
                    height: 4096,
                    pixels: crop.as_raw().clone()
                }]
            })
            .is_err()
        );
        let resized = taphoa_recognition::crop::resize_for_embedding(&crop, 224).into_owned();
        let request = embedding_request(&vec![resized; 8], 224);
        let bytes = wire::encode(&request).unwrap();
        assert_eq!(bytes.len(), 8 + 8 * (16 + 224 * 224 * 3));
        assert!(bytes.len() < BODY_LIMIT);
    }
}
