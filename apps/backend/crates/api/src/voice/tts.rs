//! Text-to-speech proxy for short prompts from the voice UI.
use crate::{ApiError, AppState, auth::Actor, error::ValidJson, time::business_date};
use async_trait::async_trait;
use axum::{
    body::Bytes,
    extract::State,
    http::{HeaderValue, StatusCode, header},
    response::{IntoResponse, Response},
};
use redis::aio::ConnectionManager;
use serde::Deserialize;
use sha2::{Digest, Sha256};
use std::{
    collections::HashMap,
    sync::{LazyLock, Mutex},
    time::{Duration, Instant},
};
use tokio::task::JoinHandle;
use uuid::Uuid;

const CACHE_ENTRIES: usize = 256;
const QUOTA_TTL_SECS: u64 = 172_800;

#[derive(Deserialize)]
pub struct TtsRequest {
    pub text: String,
    pub language: Option<String>,
    pub voice_id: Option<String>,
    pub output_format: Option<String>,
}

pub struct SynthesizeRequest {
    pub text: String,
    pub model_id: String,
    pub voice_id: String,
    pub language: String,
    pub output_format: String,
}

#[derive(Debug, thiserror::Error)]
pub enum TtsError {
    #[error("TTS upstream error: {0}")]
    Http(#[from] reqwest::Error),
    #[error("invalid ElevenLabs API key header")]
    InvalidApiKey(#[from] header::InvalidHeaderValue),
    #[error("TTS upstream returned {0}")]
    Status(StatusCode),
    #[error("TTS upstream returned empty audio")]
    EmptyAudio,
}

#[async_trait]
pub trait TtsProvider: Send + Sync {
    async fn synthesize(&self, req: &SynthesizeRequest) -> Result<Vec<u8>, TtsError>;
    fn provider_name(&self) -> &'static str;
}

pub struct ElevenLabsTts {
    client: reqwest::Client,
    base_url: String,
    api_key: String,
}

impl ElevenLabsTts {
    pub fn new(api_key: String, timeout: Duration) -> Result<Self, reqwest::Error> {
        let client = reqwest::Client::builder()
            .timeout(timeout)
            .redirect(reqwest::redirect::Policy::none())
            .build()?;
        Ok(Self {
            client,
            base_url: "https://api.elevenlabs.io".into(),
            api_key,
        })
    }

    pub fn with_base_url(mut self, base_url: String) -> Self {
        self.base_url = base_url;
        self
    }

    fn build_request(&self, req: &SynthesizeRequest) -> Result<reqwest::Request, TtsError> {
        let url = format!(
            "{}/v1/text-to-speech/{}",
            self.base_url.trim_end_matches('/'),
            req.voice_id
        );
        let mut api_key = HeaderValue::from_str(&self.api_key)?;
        api_key.set_sensitive(true);
        Ok(self
            .client
            .post(url)
            .query(&[("output_format", req.output_format.as_str())])
            .header("xi-api-key", api_key)
            .header(header::ACCEPT, "audio/mpeg")
            .json(&serde_json::json!({
                "text": req.text,
                "model_id": req.model_id,
                "language_code": req.language,
                "voice_settings": {"stability": 0.5, "similarity_boost": 0.75},
            }))
            .build()?)
    }
}

#[async_trait]
impl TtsProvider for ElevenLabsTts {
    async fn synthesize(&self, req: &SynthesizeRequest) -> Result<Vec<u8>, TtsError> {
        let response = self.client.execute(self.build_request(req)?).await?;
        if response.status() != StatusCode::OK {
            return Err(TtsError::Status(response.status()));
        }
        let audio = response.bytes().await?;
        if audio.is_empty() {
            return Err(TtsError::EmptyAudio);
        }
        Ok(audio.to_vec())
    }

    fn provider_name(&self) -> &'static str {
        "elevenlabs"
    }
}

pub struct ScriptedTts;

#[async_trait]
impl TtsProvider for ScriptedTts {
    async fn synthesize(&self, req: &SynthesizeRequest) -> Result<Vec<u8>, TtsError> {
        let mut audio = vec![0xff, 0xf3, 0x40, 0x00];
        audio.extend_from_slice(req.text.as_bytes());
        Ok(audio)
    }

    fn provider_name(&self) -> &'static str {
        "scripted"
    }
}

struct CachedAudio {
    audio: Bytes,
    inserted_at: Instant,
    ttl: Duration,
}

#[derive(Default)]
pub struct TtsCache {
    entries: Mutex<HashMap<String, CachedAudio>>,
}

impl TtsCache {
    async fn get(&self, redis: Option<&ConnectionManager>, key: &str) -> Option<Bytes> {
        {
            let mut entries = self.entries.lock().unwrap();
            if let Some(entry) = entries.get(key) {
                if entry.inserted_at.elapsed() < entry.ttl {
                    return Some(entry.audio.clone());
                }
                entries.remove(key);
            }
        }
        let redis = redis?;
        let lookup_started = Instant::now();
        let result = redis::pipe()
            .atomic()
            .cmd("GET")
            .arg(key)
            .cmd("PTTL")
            .arg(key)
            .query_async::<(Option<Vec<u8>>, i64)>(&mut redis.clone())
            .await;
        match result {
            Ok((Some(audio), ttl)) if ttl > 0 => {
                let audio = Bytes::from(audio);
                let remaining =
                    Duration::from_millis(ttl as u64).saturating_sub(lookup_started.elapsed());
                self.insert(key.to_owned(), audio.clone(), remaining);
                Some(audio)
            }
            Ok(_) => None,
            Err(error) => {
                tracing::warn!(%error, "TTS cache lookup failed");
                None
            }
        }
    }

    async fn put(
        &self,
        redis: Option<&ConnectionManager>,
        key: String,
        audio: Bytes,
        ttl_secs: u64,
    ) {
        self.insert(key.clone(), audio.clone(), Duration::from_secs(ttl_secs));
        if let Some(redis) = redis
            && let Err(error) = redis::cmd("SET")
                .arg(key)
                .arg(audio.as_ref())
                .arg("EX")
                .arg(ttl_secs)
                .query_async::<()>(&mut redis.clone())
                .await
        {
            tracing::warn!(%error, "TTS cache write failed");
        }
    }

    fn insert(&self, key: String, audio: Bytes, ttl: Duration) {
        let mut entries = self.entries.lock().unwrap();
        entries.retain(|_, entry| entry.inserted_at.elapsed() < entry.ttl);
        if entries.len() >= CACHE_ENTRIES
            && !entries.contains_key(&key)
            && let Some(oldest) = entries
                .iter()
                .min_by_key(|(_, entry)| entry.inserted_at)
                .map(|(key, _)| key.clone())
        {
            entries.remove(&oldest);
        }
        entries.insert(
            key,
            CachedAudio {
                audio,
                inserted_at: Instant::now(),
                ttl,
            },
        );
    }
}

struct LocalUsage {
    chars: u32,
    created_at: Instant,
}

static LOCAL_QUOTA: LazyLock<Mutex<HashMap<String, LocalUsage>>> = LazyLock::new(Mutex::default);

async fn reserve_chars(
    redis: Option<&ConnectionManager>,
    key: &str,
    chars: u32,
    cap: u32,
) -> redis::RedisResult<bool> {
    if let Some(redis) = redis {
        return redis::Script::new(
            r#"
            local used = tonumber(redis.call('GET', KEYS[1]) or '0')
            if used + tonumber(ARGV[1]) > tonumber(ARGV[2]) then return 0 end
            redis.call('INCRBY', KEYS[1], ARGV[1])
            redis.call('EXPIRE', KEYS[1], ARGV[3])
            return 1
            "#,
        )
        .key(key)
        .arg(chars)
        .arg(cap)
        .arg(QUOTA_TTL_SECS)
        .invoke_async(&mut redis.clone())
        .await;
    }

    let mut entries = LOCAL_QUOTA.lock().unwrap();
    entries.retain(|_, entry| entry.created_at.elapsed() < Duration::from_secs(QUOTA_TTL_SECS));
    let used = entries.get(key).map_or(0, |entry| entry.chars);
    if chars > cap.saturating_sub(used) {
        return Ok(false);
    }
    entries
        .entry(key.to_owned())
        .or_insert_with(|| LocalUsage {
            chars: 0,
            created_at: Instant::now(),
        })
        .chars += chars;
    Ok(true)
}

struct QuotaRefundGuard {
    redis: Option<ConnectionManager>,
    key: Option<String>,
    chars: u32,
}

impl QuotaRefundGuard {
    fn commit(mut self) {
        self.key = None;
    }

    fn start_refund(&mut self) -> Option<JoinHandle<()>> {
        let key = self.key.take()?;
        let chars = self.chars;
        if let Some(redis) = self.redis.take() {
            return Some(tokio::spawn(refund_chars(redis, key, chars)));
        }
        if let Some(used) = LOCAL_QUOTA.lock().unwrap().get_mut(&key) {
            used.chars = used.chars.saturating_sub(chars);
        }
        None
    }
}

impl Drop for QuotaRefundGuard {
    fn drop(&mut self) {
        drop(self.start_refund());
    }
}

async fn refund_chars(mut redis: ConnectionManager, key: String, chars: u32) {
    if let Err(error) = redis::Script::new(
        r#"
            local used = tonumber(redis.call('GET', KEYS[1]) or '0')
            if used > 0 then redis.call('DECRBY', KEYS[1], math.min(used, tonumber(ARGV[1]))) end
        "#,
    )
    .key(key)
    .arg(chars)
    .invoke_async::<()>(&mut redis)
    .await
    {
        tracing::warn!(%error, "TTS quota refund failed");
    }
}

fn valid_voice_id(voice_id: &str) -> bool {
    !voice_id.is_empty()
        && voice_id.len() <= 64
        && voice_id
            .bytes()
            .all(|byte| byte.is_ascii_alphanumeric() || matches!(byte, b'-' | b'_'))
}

fn content_type(format: &str) -> Option<&'static str> {
    match format {
        "mp3_22050_32" | "mp3_44100_128" | "mp3_44100_64" => Some("audio/mpeg"),
        "pcm_16000" | "pcm_22050" | "pcm_24000" | "pcm_44100" => Some("audio/pcm"),
        _ => None,
    }
}

fn cache_key(provider: &str, request: &SynthesizeRequest) -> String {
    let digest = Sha256::digest(format!(
        "{}|{}|{}|{}|{}|{}",
        provider,
        request.model_id,
        request.voice_id,
        request.language,
        request.output_format,
        request.text
    ));
    format!("voice:tts:v1:{}", hex::encode(digest))
}

fn fallback(error: ApiError) -> Response {
    let mut response = error.into_response();
    response
        .headers_mut()
        .insert("x-tts-fallback", HeaderValue::from_static("device"));
    response
}

fn unavailable() -> Response {
    fallback(ApiError::new(
        StatusCode::SERVICE_UNAVAILABLE,
        "tts_unavailable",
        "text-to-speech is unavailable",
    ))
}

fn audio_response(audio: Bytes, content_type: &str, cache: &str, provider: &str) -> Response {
    (
        [
            (header::CONTENT_TYPE.as_str(), content_type),
            (header::CACHE_CONTROL.as_str(), "private, max-age=86400"),
            ("x-tts-cache", cache),
            ("x-tts-provider", provider),
        ],
        audio,
    )
        .into_response()
}

pub async fn create_tts(
    State(state): State<AppState>,
    actor: Actor,
    ValidJson(request): ValidJson<TtsRequest>,
) -> Response {
    synthesize(&state, actor.store_id, request).await
}

async fn synthesize(state: &AppState, store_id: Uuid, request: TtsRequest) -> Response {
    let config = &state.voice.config.tts;
    let text = request.text.trim();
    if text.is_empty() || text.chars().count() > config.max_chars {
        return ApiError::validation_failed(
            "text must be non-empty and within the character limit",
        )
        .into_response();
    }
    let language = request.language.unwrap_or_else(|| "vi".into());
    if !matches!(language.as_str(), "vi" | "en") {
        return ApiError::validation_failed("language must be vi or en").into_response();
    }
    let voice_id = request.voice_id.unwrap_or_else(|| config.voice_id.clone());
    if !valid_voice_id(&voice_id) {
        return ApiError::validation_failed("invalid voice_id").into_response();
    }
    let output_format = request
        .output_format
        .unwrap_or_else(|| config.output_format.clone());
    let Some(media_type) = content_type(&output_format) else {
        return ApiError::validation_failed("unsupported output_format").into_response();
    };
    let text = text.split_whitespace().collect::<Vec<_>>().join(" ");
    let request = SynthesizeRequest {
        text,
        model_id: config.model_id.clone(),
        voice_id,
        language,
        output_format,
    };
    let Some(provider) = state.voice.tts.as_ref() else {
        return unavailable();
    };
    let provider_name = provider.provider_name();
    let cache_key = cache_key(provider_name, &request);
    let redis = state.redis.as_ref();
    let cache = &state.voice.tts_cache;
    if let Some(audio) = cache.get(redis, &cache_key).await {
        return audio_response(audio, media_type, "hit", "cache");
    }
    let now = state.clock.now();
    let quota_key = format!("voice:tts:quota:{store_id}:{}", business_date(now));
    let chars = request.text.chars().count() as u32;
    match reserve_chars(redis, &quota_key, chars, config.daily_chars_per_store).await {
        Ok(true) => {}
        Ok(false) => {
            return fallback(
                ApiError::new(
                    StatusCode::TOO_MANY_REQUESTS,
                    "tts_quota",
                    "daily text-to-speech limit reached for this store",
                )
                .with_retry_after(super::quota::seconds_to_reset(now)),
            );
        }
        Err(error) => {
            tracing::error!(%error, "TTS quota reservation failed");
            return unavailable();
        }
    }
    let mut reservation = QuotaRefundGuard {
        redis: redis.cloned(),
        key: Some(quota_key),
        chars,
    };

    match provider.synthesize(&request).await {
        Ok(audio) => {
            reservation.commit();
            let audio = Bytes::from(audio);
            cache
                .put(redis, cache_key, audio.clone(), config.cache_ttl_secs)
                .await;
            audio_response(audio, media_type, "miss", provider_name)
        }
        Err(error) => {
            tracing::warn!(%error, provider = provider_name, "TTS synthesis failed");
            if let Some(refund) = reservation.start_refund() {
                let _ = refund.await;
            }
            unavailable()
        }
    }
}

#[cfg(test)]
mod tests {
    use super::*;
    use crate::auth::Role;
    use axum::{
        Json, Router,
        body::{Body, to_bytes},
        extract::Extension,
        http::{HeaderMap, Request, Uri},
        routing::post,
    };
    use serde_json::{Value, json};
    use std::sync::{
        Arc,
        atomic::{AtomicUsize, Ordering},
    };
    use tower::ServiceExt;

    const TEST_API_KEY: &str = "test-api-key";

    struct CountingTts {
        calls: AtomicUsize,
        fail_first: bool,
    }

    #[async_trait]
    impl TtsProvider for CountingTts {
        async fn synthesize(&self, req: &SynthesizeRequest) -> Result<Vec<u8>, TtsError> {
            if self.calls.fetch_add(1, Ordering::Relaxed) == 0 && self.fail_first {
                return Err(TtsError::EmptyAudio);
            }
            ScriptedTts.synthesize(req).await
        }

        fn provider_name(&self) -> &'static str {
            "scripted"
        }
    }

    fn router(max_chars: usize, cap: u32, provider: Option<Arc<dyn TtsProvider>>) -> Router {
        let mut state = AppState::default();
        state.voice.tts = provider;
        let tts = &mut Arc::make_mut(&mut state.voice.config).tts;
        tts.max_chars = max_chars;
        tts.daily_chars_per_store = cap;
        router_with_state(state)
    }

    fn router_with_state(state: AppState) -> Router {
        // Use the same JSON extractor and handler as production with a preselected store.
        Router::new()
            .route(
                "/v1/voice/tts",
                post(
                    |State(state): State<AppState>,
                     Extension(store): Extension<Uuid>,
                     request: ValidJson<TtsRequest>| async move {
                        let actor = Actor {
                            clerk_user_id: String::new(),
                            member_id: Uuid::nil(),
                            store_id: store,
                            clerk_session_id: String::new(),
                            role: Role::Lead,
                            can_enroll: false,
                        };
                        create_tts(State(state), actor, request).await
                    },
                ),
            )
            .with_state(state)
    }

    async fn send(app: &Router, store: Uuid, json: Value) -> Response {
        let mut request = Request::post("/v1/voice/tts")
            .header(header::CONTENT_TYPE, "application/json")
            .body(Body::from(json.to_string()))
            .unwrap();
        request.extensions_mut().insert(store);
        app.clone().oneshot(request).await.unwrap()
    }

    async fn body(response: Response) -> axum::body::Bytes {
        to_bytes(response.into_body(), 1024).await.unwrap()
    }

    async fn assert_error(response: Response, status: StatusCode, code: &str) {
        assert_eq!(response.status(), status);
        assert_eq!(response.headers()["x-tts-fallback"], "device");
        let error: Value = serde_json::from_slice(&body(response).await).unwrap();
        assert_eq!(error["code"], code);
    }

    #[tokio::test]
    async fn tts_is_registered_and_requires_store_authentication() {
        let response = send(
            &crate::router(AppState::default()),
            Uuid::new_v4(),
            json!({"text":"xin chào"}),
        )
        .await;
        assert_eq!(response.status(), StatusCode::UNAUTHORIZED);
    }

    #[tokio::test]
    async fn rejects_invalid_tts_fields() {
        let app = router(3, 10, Some(Arc::new(ScriptedTts)));
        let store = Uuid::new_v4();
        for invalid in [
            json!({"text":"   \n"}),
            json!({"text":"ấễộự"}),
            json!({"text":"a    b"}),
            json!({"text":"hi","language":"fr"}),
            json!({"text":"hi","voice_id":"../voice"}),
            json!({"text":"hi","voice_id":"a".repeat(65)}),
            json!({"text":"hi","voice_id":""}),
            json!({"text":"hi","output_format":"mp3"}),
        ] {
            assert_eq!(
                send(&app, store, invalid).await.status(),
                StatusCode::BAD_REQUEST
            );
        }
        let response = send(
            &app,
            store,
            json!({"text":"  ấễộ  ","language":"en","voice_id":"test_2-voice","output_format":"pcm_24000"}),
        )
        .await;
        assert_eq!(response.status(), StatusCode::OK);
        assert_eq!(response.headers()[header::CONTENT_TYPE], "audio/pcm");
    }

    #[tokio::test]
    async fn normalized_cache_hit_uses_no_provider_call_or_budget() {
        let provider = Arc::new(CountingTts {
            calls: AtomicUsize::new(0),
            fail_first: false,
        });
        let app = router(16, 7, Some(provider.clone()));
        let store = Uuid::new_v4();

        let miss = send(&app, store, json!({"text":"đã trả"})).await;
        assert_eq!(miss.status(), StatusCode::OK);
        assert_eq!(miss.headers()[header::CONTENT_TYPE], "audio/mpeg");
        assert_eq!(
            miss.headers()[header::CACHE_CONTROL],
            "private, max-age=86400"
        );
        assert_eq!(miss.headers()["x-tts-cache"], "miss");
        assert_eq!(miss.headers()["x-tts-provider"], "scripted");
        let audio = body(miss).await;

        let hit = send(&app, store, json!({"text":"\tđã   trả\n","language":"vi"})).await;
        assert_eq!(hit.status(), StatusCode::OK);
        assert_eq!(hit.headers()["x-tts-cache"], "hit");
        assert_eq!(hit.headers()["x-tts-provider"], "cache");
        assert_eq!(body(hit).await, audio);
        assert_eq!(provider.calls.load(Ordering::Relaxed), 1);

        let last_char = send(&app, store, json!({"text":"a"})).await;
        assert_eq!(last_char.status(), StatusCode::OK);
        assert_eq!(provider.calls.load(Ordering::Relaxed), 2);
    }

    #[test]
    fn cache_keys_differ_by_provider() {
        let req = request();
        assert_ne!(
            cache_key(ScriptedTts.provider_name(), &req),
            cache_key(elevenlabs().provider_name(), &req),
        );
    }

    #[tokio::test]
    async fn in_memory_cache_expires_entries_at_their_ttl() {
        let cache = TtsCache::default();
        let audio = Bytes::from_static(b"audio");
        let key = "tts-key";
        let ttl_secs = 60;
        cache.put(None, key.into(), audio.clone(), ttl_secs).await;
        assert_eq!(cache.get(None, key).await, Some(audio));

        cache
            .entries
            .lock()
            .unwrap()
            .get_mut(key)
            .unwrap()
            .inserted_at -= Duration::from_secs(ttl_secs);
        assert!(cache.get(None, key).await.is_none());
        assert!(!cache.entries.lock().unwrap().contains_key(key));
    }

    #[tokio::test]
    async fn quota_is_per_store_and_exposes_device_fallback_and_reset() {
        let app = router(16, 3, Some(Arc::new(ScriptedTts)));
        let store = Uuid::new_v4();
        assert_eq!(
            send(&app, store, json!({"text":"ba"})).await.status(),
            StatusCode::OK
        );
        let response = send(&app, store, json!({"text":"bốn"})).await;
        let retry_after: u64 = response.headers()[header::RETRY_AFTER]
            .to_str()
            .unwrap()
            .parse()
            .unwrap();
        assert!((1..=86_400).contains(&retry_after));
        assert_error(response, StatusCode::TOO_MANY_REQUESTS, "tts_quota").await;
        assert_eq!(
            send(&app, store, json!({"text":"a"})).await.status(),
            StatusCode::OK
        );
        assert_eq!(
            send(&app, Uuid::new_v4(), json!({"text":"bốn"}))
                .await
                .status(),
            StatusCode::OK
        );
    }

    #[tokio::test]
    async fn provider_failure_exposes_device_fallback_and_refunds_budget() {
        let provider = Arc::new(CountingTts {
            calls: AtomicUsize::new(0),
            fail_first: true,
        });
        let app = router(16, 3, Some(provider.clone()));
        let store = Uuid::new_v4();
        let first = send(&app, store, json!({"text":"một"})).await;
        assert_error(first, StatusCode::SERVICE_UNAVAILABLE, "tts_unavailable").await;
        let retry = send(&app, store, json!({"text":"một"})).await;
        assert_eq!(retry.status(), StatusCode::OK);
        assert_eq!(retry.headers()["x-tts-cache"], "miss");
        assert_eq!(provider.calls.load(Ordering::Relaxed), 2);
    }

    #[tokio::test]
    async fn cancelled_synthesis_refunds_budget() {
        #[derive(Default)]
        struct PendingTts(tokio::sync::Notify);

        #[async_trait]
        impl TtsProvider for PendingTts {
            async fn synthesize(&self, req: &SynthesizeRequest) -> Result<Vec<u8>, TtsError> {
                if req.text == "một" {
                    self.0.notify_one();
                    return std::future::pending().await;
                }
                ScriptedTts.synthesize(req).await
            }

            fn provider_name(&self) -> &'static str {
                "scripted"
            }
        }

        let provider = Arc::new(PendingTts::default());
        let app = router(16, 3, Some(provider.clone()));
        let store = Uuid::new_v4();
        let pending = tokio::spawn({
            let app = app.clone();
            async move { send(&app, store, json!({"text":"một"})).await }
        });
        tokio::time::timeout(Duration::from_secs(5), provider.0.notified())
            .await
            .expect("synthesis must start after quota is reserved");
        assert_error(
            send(&app, store, json!({"text":"hai"})).await,
            StatusCode::TOO_MANY_REQUESTS,
            "tts_quota",
        )
        .await;

        pending.abort();
        assert!(pending.await.unwrap_err().is_cancelled());
        let retry = send(&app, store, json!({"text":"hai"})).await;
        assert_eq!(retry.status(), StatusCode::OK);
        assert_eq!(retry.headers()["x-tts-cache"], "miss");
    }

    #[tokio::test]
    async fn unconfigured_provider_exposes_device_fallback() {
        let response = send(&router(16, 3, None), Uuid::new_v4(), json!({"text":"một"})).await;
        assert_error(response, StatusCode::SERVICE_UNAVAILABLE, "tts_unavailable").await;
    }

    fn redis_test_url(get: impl Fn(&str) -> Option<String>) -> Option<String> {
        ["REDIS_URL", "TTS_TEST_REDIS_URL"]
            .into_iter()
            .filter_map(get)
            .find(|url| !url.is_empty())
    }

    #[test]
    fn redis_test_url_prefers_redis_url_and_falls_back_to_tts_test_redis_url() {
        let both = |k: &str| match k {
            "REDIS_URL" => Some("redis://primary:6379".into()),
            "TTS_TEST_REDIS_URL" => Some("redis://fallback:6379".into()),
            _ => None,
        };
        assert_eq!(redis_test_url(both), Some("redis://primary:6379".into()));

        let fallback_only = |k: &str| match k {
            "REDIS_URL" => Some(String::new()),
            "TTS_TEST_REDIS_URL" => Some("redis://fallback:6379".into()),
            _ => None,
        };
        assert_eq!(
            redis_test_url(fallback_only),
            Some("redis://fallback:6379".into())
        );

        assert_eq!(redis_test_url(|_| None), None);
    }

    #[tokio::test]
    #[ignore = "requires REDIS_URL"]
    async fn redis_tts_cache_and_quota_are_shared_across_instances() {
        let url = redis_test_url(|k| std::env::var(k).ok()).expect("REDIS_URL must be set");
        let client = redis::Client::open(url).unwrap();
        let connection = ConnectionManager::new(client).await.unwrap();
        let provider = Arc::new(CountingTts {
            calls: AtomicUsize::new(0),
            fail_first: true,
        });
        let mut state = AppState {
            redis: Some(connection),
            ..Default::default()
        };
        state.voice.tts = Some(provider.clone());
        Arc::make_mut(&mut state.voice.config)
            .tts
            .daily_chars_per_store = 36;
        let app = router_with_state(state.clone());
        state.voice.tts_cache = Arc::default();
        let other_app = router_with_state(state);
        let store = Uuid::new_v4();
        let phrase = json!({"text": Uuid::new_v4().to_string()});
        assert_error(
            send(&app, store, phrase.clone()).await,
            StatusCode::SERVICE_UNAVAILABLE,
            "tts_unavailable",
        )
        .await;
        let miss = send(&app, store, phrase.clone()).await;
        assert_eq!(miss.status(), StatusCode::OK);
        assert_eq!(miss.headers()["x-tts-cache"], "miss");
        let hit = send(&other_app, store, phrase).await;
        assert_eq!(hit.status(), StatusCode::OK);
        assert_eq!(hit.headers()["x-tts-cache"], "hit");
        assert_eq!(body(hit).await, body(miss).await);
        assert_eq!(provider.calls.load(Ordering::Relaxed), 2);
        assert_error(
            send(&other_app, store, json!({"text": "kiểm tra Redis"})).await,
            StatusCode::TOO_MANY_REQUESTS,
            "tts_quota",
        )
        .await;
    }

    fn request() -> SynthesizeRequest {
        SynthesizeRequest {
            text: "Xin chào".into(),
            model_id: "eleven_flash_v2_5".into(),
            voice_id: "voice_1".into(),
            language: "vi".into(),
            output_format: "mp3_22050_32".into(),
        }
    }

    fn elevenlabs() -> ElevenLabsTts {
        let _ = rustls::crypto::ring::default_provider().install_default();
        ElevenLabsTts::new(TEST_API_KEY.into(), Duration::from_secs(1)).unwrap()
    }

    async fn mock_elevenlabs(remote: Router) -> (ElevenLabsTts, JoinHandle<()>) {
        let listener = tokio::net::TcpListener::bind("127.0.0.1:0").await.unwrap();
        let base_url = format!("http://{}", listener.local_addr().unwrap());
        let server = tokio::spawn(async move { axum::serve(listener, remote).await.unwrap() });
        (elevenlabs().with_base_url(base_url), server)
    }

    #[test]
    fn elevenlabs_request_debug_redacts_api_key() {
        let request = elevenlabs().build_request(&request()).unwrap();
        assert_eq!(request.headers()["xi-api-key"], TEST_API_KEY);
        assert!(request.headers()["xi-api-key"].is_sensitive());
        assert!(!format!("{request:?}").contains(TEST_API_KEY));
    }

    #[tokio::test]
    async fn elevenlabs_http_error_exposes_device_fallback_and_refunds_budget() {
        let calls = Arc::new(AtomicUsize::new(0));
        let remote = Router::new().route(
            "/v1/text-to-speech/{voice_id}",
            post({
                let calls = calls.clone();
                move || async move {
                    if calls.fetch_add(1, Ordering::Relaxed) == 0 {
                        return StatusCode::INTERNAL_SERVER_ERROR.into_response();
                    }
                    [0xff, 0xf3, 0x40, 0x00].into_response()
                }
            }),
        );
        let (provider, server) = mock_elevenlabs(remote).await;
        let app = router(16, 3, Some(Arc::new(provider)));
        let store = Uuid::new_v4();
        let response = send(&app, store, json!({"text":"một"})).await;
        assert_error(response, StatusCode::SERVICE_UNAVAILABLE, "tts_unavailable").await;
        assert_eq!(calls.load(Ordering::Relaxed), 1);
        let retry = send(&app, store, json!({"text":"một"})).await;
        assert_eq!(retry.status(), StatusCode::OK);
        assert_eq!(retry.headers()["x-tts-cache"], "miss");
        assert_eq!(calls.load(Ordering::Relaxed), 2);
        server.abort();
    }

    #[tokio::test]
    async fn elevenlabs_sends_flash_vietnamese_request_and_returns_raw_audio() {
        let remote = Router::new().route(
            "/v1/text-to-speech/voice_1",
            post(
                |uri: Uri, headers: HeaderMap, Json(payload): Json<Value>| async move {
                    assert_eq!(
                        uri.to_string(),
                        "/v1/text-to-speech/voice_1?output_format=mp3_22050_32"
                    );
                    assert_eq!(headers["xi-api-key"], TEST_API_KEY);
                    assert_eq!(headers[header::CONTENT_TYPE], "application/json");
                    assert_eq!(headers[header::ACCEPT], "audio/mpeg");
                    assert_eq!(
                        payload,
                        json!({
                            "text":"Xin chào", "model_id":"eleven_flash_v2_5", "language_code":"vi",
                            "voice_settings":{"stability":0.5,"similarity_boost":0.75}
                        })
                    );
                    (
                        [(header::CONTENT_TYPE, "audio/mpeg")],
                        [0xff, 0xf3, 0x40, 0x00],
                    )
                },
            ),
        );
        let (provider, server) = mock_elevenlabs(remote).await;
        assert_eq!(
            provider.synthesize(&request()).await.unwrap(),
            [0xff, 0xf3, 0x40, 0x00]
        );
        assert_eq!(provider.provider_name(), "elevenlabs");
        server.abort();
    }

    #[tokio::test]
    async fn scripted_synthesis_is_deterministic_with_mpeg_sync() {
        let req = request();
        let first = ScriptedTts.synthesize(&req).await.unwrap();
        let second = ScriptedTts.synthesize(&req).await.unwrap();
        assert_eq!(first, second);
        assert_eq!(first[0], 0xff);
        assert_eq!(first[1] & 0xe0, 0xe0);
        assert!(first.ends_with("Xin chào".as_bytes()));
        assert_eq!(ScriptedTts.provider_name(), "scripted");
    }
}
