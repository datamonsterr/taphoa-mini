use super::*;
use axum::{
    Json, Router,
    http::{HeaderMap, StatusCode},
    routing::post,
};
use image::RgbImage;
use std::sync::atomic::{AtomicUsize, Ordering};

#[test]
fn typesafe_requires_a_nonempty_key_to_enable_system1() {
    for (key, enabled) in [(None, false), (Some("  "), false), (Some("test-key"), true)] {
        let system = System1::from_config(|name| match name {
            "SYSTEM1_PROVIDER" => Some("typesafe".into()),
            "TYPESAFE_API_KEY" => key.map(str::to_string),
            _ => None,
        })
        .unwrap();
        assert_eq!(system.enabled(), enabled);
    }
}

#[test]
fn basket_gate() {
    let cases = [
        ("empty", vec![], false, false),
        (
            "clean",
            vec![[Some(0.9), Some(0.7)], [Some(0.72), Some(0.62)]],
            false,
            false,
        ),
        ("boundary", vec![[Some(0.82), Some(0.72)]], false, false),
        ("low top", vec![[Some(0.71), Some(0.3)]], false, true),
        (
            "close sibling",
            vec![[Some(0.92), Some(0.7)], [Some(0.91), Some(0.82)]],
            false,
            true,
        ),
        ("singleton catalog", vec![[Some(0.8), None]], false, false),
        ("unidentified", vec![[None, None]], false, true),
        ("non-finite", vec![[Some(0.8), Some(f32::NAN)]], false, true),
        ("count mismatch", vec![[Some(0.9), Some(0.7)]], true, true),
    ];
    for (label, scores, mismatch, expected) in cases {
        assert_eq!(should_escalate(scores, 0.72, mismatch), expected, "{label}");
    }
    assert!(should_escalate([[Some(0.78), Some(0.5)]], 0.8, false));
}

#[tokio::test]
#[ignore = "requires DATABASE_URL"]
async fn budget_is_shared_atomic_and_resets_at_utc_day_boundary() {
    let database = std::env::var("DATABASE_URL").expect("set DATABASE_URL for integration");
    let first = sqlx::PgPool::connect(&database).await.unwrap();
    let second = sqlx::PgPool::connect(&database).await.unwrap();
    crate::MIGRATOR.run(&first).await.unwrap();
    let day = chrono::NaiveDate::from_ymd_opt(2020, 1, 1).unwrap();
    let next = day.succ_opt().unwrap();
    let reset = || {
        sqlx::query("DELETE FROM system1_daily_budget WHERE utc_day IN ($1,$2)")
            .bind(day)
            .bind(next)
            .execute(&first)
    };
    reset().await.unwrap();
    let mut attempts = Vec::new();
    for i in 0..12 {
        let pool = if i % 2 == 0 {
            first.clone()
        } else {
            second.clone()
        };
        attempts.push(tokio::spawn(async move {
            reserve_budget(&pool, day, 2).await.unwrap()
        }));
    }
    let mut accepted = 0;
    for attempt in attempts {
        accepted += usize::from(attempt.await.unwrap());
    }
    assert_eq!(accepted, 2);
    second.close().await;
    let restarted = sqlx::PgPool::connect(&database).await.unwrap();
    assert!(!reserve_budget(&restarted, day, 2).await.unwrap());
    assert!(!reserve_budget(&restarted, next, 0).await.unwrap());
    assert!(reserve_budget(&restarted, next, 2).await.unwrap());
    reset().await.unwrap();
}

fn basket() -> Basket {
    let jpeg = square_jpeg(&RgbImage::new(40, 24), 384).unwrap();
    Basket {
        scene: jpeg.clone(),
        items: (0..2)
            .map(|position| BasketItem {
                position,
                jpeg: jpeg.clone(),
                bbox: [0.0, 0.0, 1.0, 1.0],
                ocr_hint: "chanh 330 ml".into(),
                candidates: (1..=8)
                    .map(|id| Choice {
                        id: Uuid::from_u128(id),
                        name: format!("Sản phẩm {id}"),
                    })
                    .collect(),
            })
            .collect(),
    }
}

fn typesafe_answers() -> Value {
    json!({"model":"jev-1.14.0","answers":{
        "sku_0":{"choice":"p1"}, "fg_0":{"noul":0.8},
        "sku_1":{"choice":"p7"}, "fg_1":{"noul":0.0}
    }})
}

#[test]
fn typesafe_parsing_validates_every_item_and_candidate() {
    let basket = basket();
    let answers = decode_typesafe(typesafe_answers(), &basket).unwrap();
    assert_eq!(answers[0].choice, Some(Uuid::from_u128(2)));
    assert_eq!(answers[1].foreground, 0.0);
    for (question, answer) in [
        ("sku_0", json!({"choice":"p8"})),
        ("sku_1", Value::Null),
        ("fg_0", json!({"noul":1.1})),
        ("fg_1", json!({"noul":"true"})),
    ] {
        let mut response = typesafe_answers();
        response["answers"][question] = answer;
        assert_eq!(
            decode_typesafe(response, &basket).unwrap_err(),
            Failure::InvalidResponse
        );
    }
}

async fn mock(app: Router) -> String {
    let listener = tokio::net::TcpListener::bind("127.0.0.1:0").await.unwrap();
    let address = listener.local_addr().unwrap();
    tokio::spawn(async move { axum::serve(listener, app).await.unwrap() });
    format!("http://{address}")
}

#[tokio::test]
async fn typesafe_posts_one_dual_head_request_with_base64_jpeg_assets() {
    let calls = Arc::new(AtomicUsize::new(0));
    let counter = calls.clone();
    let base = mock(Router::new().route(
        "/v1/systemone",
        post(move |headers: HeaderMap, Json(body): Json<Value>| {
            let counter = counter.clone();
            async move {
                assert_eq!(headers["authorization"], "Bearer mock-key");
                assert_eq!(headers["typesafe-danger-zone-images"], "true");
                assert_eq!(body["model"], "jev-1.14.0");
                assert_eq!(body["state"]["items"]["item_0"]["ocr_hint"], "chanh 330 ml");
                assert_eq!(body["questions"]["fg_1"]["type"], "noul");
                assert_eq!(
                    body["questions"]["sku_1"]["criteria"]
                        .as_object()
                        .unwrap()
                        .len()
                        - 1,
                    8
                );
                for part in ["full_basket_photo", "crop_0", "crop_1"] {
                    let data = body["assets"][part]["data_base64"].as_str().unwrap();
                    let jpeg = BASE64.decode(data).unwrap();
                    let image =
                        image::load_from_memory_with_format(&jpeg, image::ImageFormat::Jpeg)
                            .unwrap();
                    assert!(image.width().min(image.height()) >= 280);
                }
                counter.fetch_add(1, Ordering::SeqCst);
                Json(typesafe_answers())
            }
        }),
    ))
    .await;
    let provider =
        TypesafeJev::new(&format!("{base}/v1/systemone"), "mock-key", "jev-1.14.0").unwrap();
    let answers = provider.rerank(&basket()).await.unwrap();
    assert_eq!(calls.load(Ordering::SeqCst), 1);
    assert_eq!(answers[0].choice, Some(Uuid::from_u128(2)));
}

#[tokio::test]
async fn openrouter_posts_one_multimodal_batch_and_rejects_rate_limits() {
    let base = mock(
        Router::new()
            .route(
                "/api/v1/chat/completions",
                post(|headers: HeaderMap, Json(body): Json<Value>| async move {
                    assert_eq!(headers["authorization"], "Bearer mock-key");
                    assert_eq!(body["model"], "test/vision");
                    let parts = body["messages"][1]["content"].as_array().unwrap();
                    assert_eq!(
                        parts
                            .iter()
                            .filter(|part| part["type"] == "image_url")
                            .count(),
                        3
                    );
                    assert!(
                        parts[1]["image_url"]["url"]
                            .as_str()
                            .unwrap()
                            .starts_with("data:image/jpeg;base64,")
                    );
                    let answers = json!({"items":[
                        {"item":1,"choice":"p0","foreground":false},
                        {"item":0,"choice":"p2","foreground":true}
                    ]});
                    Json(json!({"choices":[{"message":{"content":answers.to_string()}}]}))
                }),
            )
            .route("/limited", post(|| async { StatusCode::TOO_MANY_REQUESTS })),
    )
    .await;
    let provider = OpenRouterVlm::new(
        &format!("{base}/api/v1/chat/completions"),
        "mock-key",
        "test/vision",
    )
    .unwrap();
    let answers = provider.rerank(&basket()).await.unwrap();
    assert_eq!(answers[0].choice, Some(Uuid::from_u128(3)));
    assert_eq!(answers[1].foreground, 0.0);
    let limited =
        OpenRouterVlm::new(&format!("{base}/limited"), "mock-key", "test/vision").unwrap();
    assert_eq!(
        limited.rerank(&basket()).await.unwrap_err(),
        Failure::RateLimited
    );
}

#[test]
fn configured_edge_card_must_be_readable_even_with_provider_off() {
    let result = System1::from_config(|key| match key {
        "SYSTEM1_PROVIDER" => Some("off".into()),
        "EDGE_MODELS_CARD" => Some("/nonexistent/taphoa-test-edge-card.json".into()),
        _ => None,
    });
    assert!(
        result
            .err()
            .unwrap()
            .to_string()
            .contains("EDGE_MODELS_CARD")
    );
}
