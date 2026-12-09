//! Voice settings from the environment. Paid slugs are allowed here (the assistant accepts
//! only `:free` ones): one audio-native call per utterance is cheap and must be fast.
use super::gemini::{self, GeminiConfig};
use anyhow::{Context, bail, ensure};
use std::{fmt, time::Duration};

pub const DEFAULT_MODELS: &str = "google/gemini-3.1-flash-lite,google/gemini-2.5-flash-lite";
/// Text-only parse after the STT fallback.
pub const DEFAULT_PARSE_MODELS: &str = "google/gemini-2.5-flash-lite,google/gemini-3.1-flash-lite";
pub const DEFAULT_STT_MODEL: &str = "openai/whisper-large-v3-turbo";
/// Extra bytes allowed in the multipart body besides the audio part.
pub const MULTIPART_OVERHEAD: usize = 64 * 1024;

#[derive(Debug, Clone, Copy, PartialEq, Eq, Default)]
pub enum VoiceProvider {
    #[default]
    OpenRouter,
    /// Direct Google Gemini API (`GEMINI_API_KEY`); model ids are bare (`gemini-3.5-flash-lite`).
    Gemini,
    /// Deterministic local/e2e model; forbidden in production.
    Scripted,
}

#[derive(Debug, Clone, Copy, PartialEq, Eq, Default)]
pub enum TtsProviderKind {
    #[default]
    ElevenLabs,
    Scripted,
}

#[derive(Clone, PartialEq, Eq)]
pub struct TtsConfig {
    pub provider: TtsProviderKind,
    pub api_key: Option<String>,
    pub voice_id: String,
    pub model_id: String,
    pub output_format: String,
    pub daily_chars_per_store: u32,
    pub max_chars: usize,
    pub timeout_ms: u64,
    pub cache_ttl_secs: u64,
}

impl fmt::Debug for TtsConfig {
    fn fmt(&self, f: &mut fmt::Formatter<'_>) -> fmt::Result {
        f.debug_struct("TtsConfig")
            .field("provider", &self.provider)
            .field("voice_id", &self.voice_id)
            .field("model_id", &self.model_id)
            .field("output_format", &self.output_format)
            .field("daily_chars_per_store", &self.daily_chars_per_store)
            .field("max_chars", &self.max_chars)
            .field("timeout_ms", &self.timeout_ms)
            .field("cache_ttl_secs", &self.cache_ttl_secs)
            .finish_non_exhaustive()
    }
}

impl Default for TtsConfig {
    fn default() -> Self {
        Self {
            provider: TtsProviderKind::ElevenLabs,
            api_key: None,
            voice_id: "JBFqnCBsd6RMkjVDRZzb".into(),
            model_id: "eleven_flash_v2_5".into(),
            output_format: "mp3_22050_32".into(),
            daily_chars_per_store: 20_000,
            max_chars: 300,
            timeout_ms: 4_000,
            cache_ttl_secs: 86_400,
        }
    }
}

#[derive(Debug, Clone, PartialEq, Eq)]
pub struct VoiceConfig {
    /// Ordered audio-native models; the first that answers wins.
    pub models: Vec<String>,
    /// Text-only models for the parse after the STT fallback, in order.
    pub parse_models: Vec<String>,
    pub stt_model: String,
    pub daily_utterances_per_store: u32,
    pub max_seconds: u32,
    pub max_bytes: usize,
    /// Timeout of one model call.
    pub model_timeout: Duration,
    /// Deadline for the whole utterance, measured from the start of the request; the chain
    /// stops and the answer is 503 `voice_unavailable` once it passes.
    pub total_timeout: Duration,
    /// Honor `X-Taphoa-Eval-Model` (test environments only, never production).
    pub allow_eval_headers: bool,
    pub hint_ttl: Duration,
    /// Route only to zero-data-retention endpoints (some models have none).
    pub require_zdr: bool,
    pub provider: VoiceProvider,
    pub donated_retention_days: i32,
    pub tts: TtsConfig,
}
impl Default for VoiceConfig {
    fn default() -> Self {
        Self {
            models: DEFAULT_MODELS.split(',').map(str::to_owned).collect(),
            parse_models: DEFAULT_PARSE_MODELS.split(',').map(str::to_owned).collect(),
            stt_model: DEFAULT_STT_MODEL.into(),
            daily_utterances_per_store: 300,
            max_seconds: 30,
            max_bytes: 1_048_576,
            model_timeout: Duration::from_secs(6),
            total_timeout: Duration::from_secs(8),
            allow_eval_headers: false,
            hint_ttl: Duration::from_secs(300),
            require_zdr: false,
            provider: VoiceProvider::OpenRouter,
            donated_retention_days: 30,
            tts: TtsConfig::default(),
        }
    }
}

fn slug(value: &str) -> bool {
    !value.is_empty()
        && value.len() <= 100
        && value.contains('/')
        && !value.chars().any(|c| c.is_whitespace() || c.is_control())
}

fn trimmed(get: &impl Fn(&str) -> Option<String>, name: &str) -> Option<String> {
    get(name)
        .map(|value| value.trim().to_owned())
        .filter(|value| !value.is_empty())
}

fn positive(get: &impl Fn(&str) -> Option<String>, name: &str) -> anyhow::Result<Option<u64>> {
    get(name)
        .map(|value| {
            value
                .parse::<u64>()
                .ok()
                .filter(|n| *n > 0)
                .with_context(|| format!("{name} must be a positive integer"))
        })
        .transpose()
}

fn flag(get: &impl Fn(&str) -> Option<String>, name: &str) -> bool {
    get(name).is_some_and(|v| v == "1" || v.eq_ignore_ascii_case("true"))
}

fn require_scripted_opt_in(
    get: &impl Fn(&str) -> Option<String>,
    name: &str,
) -> anyhow::Result<()> {
    ensure!(
        flag(get, "VOICE_ALLOW_SCRIPTED"),
        "{name}=scripted requires VOICE_ALLOW_SCRIPTED=1"
    );
    ensure!(
        !get("RAILWAY_ENVIRONMENT_NAME").is_some_and(|v| v.eq_ignore_ascii_case("production")),
        "{name}=scripted is forbidden in production"
    );
    Ok(())
}

impl TtsConfig {
    pub fn from_lookup(get: impl Fn(&str) -> Option<String>) -> anyhow::Result<Self> {
        let get = |name: &str| trimmed(&get, name);
        let mut config = Self {
            api_key: get("ELEVENLABS_API_KEY"),
            ..Self::default()
        };
        if let Some(value) = get("VOICE_TTS_PROVIDER") {
            config.provider = match value.to_ascii_lowercase().as_str() {
                "elevenlabs" => TtsProviderKind::ElevenLabs,
                "scripted" => TtsProviderKind::Scripted,
                _ => bail!("VOICE_TTS_PROVIDER must be elevenlabs or scripted"),
            };
        }
        if config.provider == TtsProviderKind::Scripted {
            require_scripted_opt_in(&get, "VOICE_TTS_PROVIDER")?;
        }
        if let Some(value) = get("ELEVENLABS_VOICE_ID") {
            config.voice_id = value;
        }
        if let Some(value) = get("ELEVENLABS_MODEL_ID") {
            config.model_id = value;
        }
        if let Some(value) = get("ELEVENLABS_OUTPUT_FORMAT") {
            config.output_format = value;
        }
        if let Some(n) = positive(&get, "VOICE_TTS_DAILY_CHARS_PER_STORE")? {
            config.daily_chars_per_store =
                u32::try_from(n).context("VOICE_TTS_DAILY_CHARS_PER_STORE is too large")?;
        }
        if let Some(n) = positive(&get, "VOICE_TTS_MAX_CHARS")? {
            config.max_chars = usize::try_from(n).context("VOICE_TTS_MAX_CHARS is too large")?;
        }
        if let Some(n) = positive(&get, "VOICE_TTS_TIMEOUT_MS")? {
            config.timeout_ms = n;
        }
        if let Some(n) = positive(&get, "VOICE_TTS_CACHE_TTL_SECS")? {
            config.cache_ttl_secs = n;
        }
        Ok(config)
    }
}

impl VoiceConfig {
    pub fn from_lookup(get: impl Fn(&str) -> Option<String>) -> anyhow::Result<Self> {
        let tts = TtsConfig::from_lookup(&get)?;
        let get = |name: &str| trimmed(&get, name);
        let positive = |name: &str| positive(&get, name);
        let mut config = Self {
            tts,
            ..Self::default()
        };
        if let Some(value) = get("VOICE_MODEL_PROVIDER") {
            config.provider = match value.to_ascii_lowercase().as_str() {
                "openrouter" => VoiceProvider::OpenRouter,
                "gemini" => VoiceProvider::Gemini,
                "scripted" => VoiceProvider::Scripted,
                _ => bail!("VOICE_MODEL_PROVIDER must be openrouter, gemini or scripted"),
            };
        }
        let gemini = config.provider == VoiceProvider::Gemini;
        if gemini {
            GeminiConfig::from_lookup(get)?;
            // The Gemini API has no per-request zero-data-retention switch; fail closed.
            ensure!(
                !flag(&get, "VOICE_REQUIRE_ZDR"),
                "VOICE_REQUIRE_ZDR=1 cannot be honored with VOICE_MODEL_PROVIDER=gemini \
                 (the Gemini API has no zero-data-retention option); unset it or use openrouter"
            );
            config.models = gemini::DEFAULT_MODELS
                .split(',')
                .filter_map(gemini::normalize_model)
                .collect();
            config.parse_models = gemini::DEFAULT_PARSE_MODELS
                .split(',')
                .filter_map(gemini::normalize_model)
                .collect();
            config.stt_model = gemini::DEFAULT_STT_MODEL.into();
        }
        // Gemini mode takes bare ids or `google/` slugs; OpenRouter mode takes provider/model slugs.
        let valid = |m: &str| {
            if gemini {
                gemini::normalize_model(m).is_some()
            } else {
                slug(m)
            }
        };
        let kept = |m: String| {
            if gemini {
                gemini::normalize_model(&m).unwrap_or(m)
            } else {
                m
            }
        };
        if let Some(value) = get("VOICE_MODELS") {
            let models: Vec<String> = value.split(',').map(|s| s.trim().to_owned()).collect();
            ensure!(
                !models.is_empty() && models.len() <= 5 && models.iter().all(|m| valid(m)),
                "VOICE_MODELS must be 1-5 comma-separated provider/model slugs"
            );
            config.models = models.into_iter().map(kept).collect();
        }
        if let Some(value) = get("VOICE_PARSE_MODELS") {
            let models: Vec<String> = value.split(',').map(|s| s.trim().to_owned()).collect();
            ensure!(
                !models.is_empty() && models.len() <= 5 && models.iter().all(|m| valid(m)),
                "VOICE_PARSE_MODELS must be 1-5 comma-separated provider/model slugs"
            );
            config.parse_models = models.into_iter().map(kept).collect();
        }
        if let Some(value) = get("VOICE_STT_MODEL") {
            ensure!(
                valid(&value),
                "VOICE_STT_MODEL must be a provider/model slug"
            );
            config.stt_model = kept(value);
        }
        if let Some(n) = positive("VOICE_DAILY_UTTERANCES_PER_STORE")? {
            config.daily_utterances_per_store =
                u32::try_from(n).context("VOICE_DAILY_UTTERANCES_PER_STORE is too large")?;
        }
        if let Some(n) = positive("VOICE_DONATED_RETENTION_DAYS")? {
            ensure!(n <= 30, "VOICE_DONATED_RETENTION_DAYS must be at most 30");
            config.donated_retention_days =
                i32::try_from(n).context("VOICE_DONATED_RETENTION_DAYS is too large")?;
        }
        if let Some(n) = positive("VOICE_MAX_SECONDS")? {
            ensure!(n <= 300, "VOICE_MAX_SECONDS must be at most 300");
            config.max_seconds = n as u32;
        }
        if let Some(n) = positive("VOICE_MAX_BYTES")? {
            ensure!(
                n <= 8 * 1024 * 1024,
                "VOICE_MAX_BYTES must be at most 8388608"
            );
            config.max_bytes = n as usize;
        }
        if let Some(n) = positive("VOICE_MODEL_TIMEOUT_MS")? {
            config.model_timeout = Duration::from_millis(n);
        }
        if let Some(n) = positive("VOICE_TOTAL_TIMEOUT_MS")? {
            config.total_timeout = Duration::from_millis(n);
        }
        config.require_zdr = flag(&get, "VOICE_REQUIRE_ZDR");
        config.allow_eval_headers = flag(&get, "VOICE_ALLOW_EVAL_HEADERS");
        if config.provider == VoiceProvider::Scripted {
            require_scripted_opt_in(&get, "VOICE_MODEL_PROVIDER")?;
            config.models = vec!["scripted/voice".into()];
            config.parse_models = vec!["scripted/voice".into()];
        }
        Ok(config)
    }
    pub fn from_env() -> anyhow::Result<Self> {
        Self::from_lookup(|name| std::env::var(name).ok())
    }
}

#[cfg(test)]
mod tests {
    use super::*;
    fn lookup(pairs: &'static [(&'static str, &'static str)]) -> impl Fn(&str) -> Option<String> {
        move |name| {
            pairs
                .iter()
                .find(|(k, _)| *k == name)
                .map(|(_, v)| (*v).to_owned())
        }
    }
    #[test]
    fn defaults() {
        let c = VoiceConfig::from_lookup(lookup(&[])).unwrap();
        assert_eq!(c, VoiceConfig::default());
        assert_eq!(c.models.len(), 2);
        // 3.1 is faster and more accurate; 2.5 backs it up.
        assert_eq!(c.models[0], "google/gemini-3.1-flash-lite");
        assert_eq!(c.parse_models[0], "google/gemini-2.5-flash-lite");
        assert_eq!(c.daily_utterances_per_store, 300);
        assert_eq!(c.donated_retention_days, 30);
        assert_eq!((c.max_seconds, c.max_bytes), (30, 1_048_576));
        assert_eq!(c.model_timeout, Duration::from_secs(6));
        assert_eq!(c.total_timeout, Duration::from_secs(8));
        assert!(!c.allow_eval_headers, "eval headers are off by default");
    }
    #[test]
    fn overrides_and_paid_slugs() {
        let c = VoiceConfig::from_lookup(lookup(&[
            ("VOICE_MODELS", "a/b, c/d"),
            ("VOICE_PARSE_MODELS", "e/f"),
            ("VOICE_STT_MODEL", "x/y"),
            ("VOICE_DAILY_UTTERANCES_PER_STORE", "5"),
            ("VOICE_MAX_SECONDS", "10"),
            ("VOICE_DONATED_RETENTION_DAYS", "7"),
            ("VOICE_MAX_BYTES", "2048"),
            ("VOICE_REQUIRE_ZDR", "true"),
            ("VOICE_ALLOW_EVAL_HEADERS", "1"),
            ("VOICE_TOTAL_TIMEOUT_MS", "2500"),
        ]))
        .unwrap();
        assert_eq!(c.models, ["a/b", "c/d"]);
        assert_eq!(c.parse_models, ["e/f"]);
        assert_eq!(c.stt_model, "x/y");
        assert_eq!(
            (
                c.daily_utterances_per_store,
                c.max_seconds,
                c.max_bytes,
                c.require_zdr
            ),
            (5, 10, 2048, true)
        );
        assert_eq!(c.donated_retention_days, 7);
        assert!(c.allow_eval_headers);
        assert_eq!(c.total_timeout, Duration::from_millis(2500));
    }
    #[test]
    fn tts_defaults() {
        let voice = VoiceConfig::from_lookup(lookup(&[])).unwrap();
        let tts = voice.tts;
        assert_eq!(tts, TtsConfig::default());
        assert_eq!(tts.provider, TtsProviderKind::ElevenLabs);
        assert_eq!(tts.api_key, None);
        assert_eq!(tts.voice_id, "JBFqnCBsd6RMkjVDRZzb");
        assert_eq!(tts.model_id, "eleven_flash_v2_5");
        assert_eq!(tts.output_format, "mp3_22050_32");
        assert_eq!(tts.daily_chars_per_store, 20_000);
        assert_eq!(tts.max_chars, 300);
        assert_eq!(tts.timeout_ms, 4_000);
        assert_eq!(tts.cache_ttl_secs, 86_400);
    }
    #[test]
    fn tts_overrides_and_redacts_api_key() {
        let config = VoiceConfig::from_lookup(lookup(&[
            ("ELEVENLABS_API_KEY", "secret-key-for-test"),
            ("ELEVENLABS_VOICE_ID", "vi_test-2"),
            ("ELEVENLABS_MODEL_ID", "test_model"),
            ("ELEVENLABS_OUTPUT_FORMAT", "pcm_24000"),
            ("VOICE_TTS_DAILY_CHARS_PER_STORE", "1000"),
            ("VOICE_TTS_MAX_CHARS", "100"),
            ("VOICE_TTS_TIMEOUT_MS", "800"),
            ("VOICE_TTS_CACHE_TTL_SECS", "60"),
            ("VOICE_TTS_PROVIDER", "elevenlabs"),
        ]))
        .unwrap();
        assert!(!format!("{config:?}").contains("secret-key-for-test"));
        let tts = config.tts;
        assert_eq!(tts.api_key.as_deref(), Some("secret-key-for-test"));
        assert_eq!(tts.voice_id, "vi_test-2");
        assert_eq!(tts.model_id, "test_model");
        assert_eq!(tts.output_format, "pcm_24000");
        assert_eq!(tts.daily_chars_per_store, 1000);
        assert_eq!(tts.max_chars, 100);
        assert_eq!(tts.timeout_ms, 800);
        assert_eq!(tts.cache_ttl_secs, 60);
    }
    #[test]
    fn tts_scripted_requires_opt_in_and_is_forbidden_in_production() {
        assert!(VoiceConfig::from_lookup(lookup(&[("VOICE_TTS_PROVIDER", "scripted")])).is_err());
        let local = VoiceConfig::from_lookup(lookup(&[
            ("VOICE_TTS_PROVIDER", "scripted"),
            ("VOICE_ALLOW_SCRIPTED", "1"),
        ]))
        .unwrap();
        assert_eq!(local.tts.provider, TtsProviderKind::Scripted);
        assert_eq!(local.provider, VoiceProvider::OpenRouter);
        assert!(
            VoiceConfig::from_lookup(lookup(&[
                ("VOICE_TTS_PROVIDER", "scripted"),
                ("VOICE_ALLOW_SCRIPTED", "1"),
                ("RAILWAY_ENVIRONMENT_NAME", "Production"),
            ]))
            .is_err()
        );
    }
    #[test]
    fn donated_retention_cannot_exceed_thirty_days() {
        assert!(
            VoiceConfig::from_lookup(lookup(&[("VOICE_DONATED_RETENTION_DAYS", "31")])).is_err()
        );
    }
    #[test]
    fn rejects_bad_values() {
        for pairs in [
            &[("VOICE_MODELS", "noslash")][..],
            &[("VOICE_PARSE_MODELS", "noslash")],
            &[("VOICE_DAILY_UTTERANCES_PER_STORE", "0")],
            &[("VOICE_MAX_BYTES", "abc")],
            &[("VOICE_DONATED_RETENTION_DAYS", "0")],
            &[("VOICE_MODEL_PROVIDER", "other")],
        ] {
            let pairs: &'static [(&str, &str)] = Box::leak(pairs.to_vec().into_boxed_slice());
            assert!(
                VoiceConfig::from_lookup(lookup(pairs)).is_err(),
                "{pairs:?}"
            );
        }
    }
    #[test]
    fn gemini_provider_defaults_and_overrides() {
        let c = VoiceConfig::from_lookup(lookup(&[
            ("VOICE_MODEL_PROVIDER", "Gemini"),
            ("GEMINI_API_KEY", "k"),
        ]))
        .unwrap();
        assert_eq!(c.provider, VoiceProvider::Gemini);
        assert_eq!(c.models, ["gemini-3.1-flash-lite", "gemini-3.5-flash-lite"]);
        assert_eq!(
            c.parse_models,
            ["gemini-3.5-flash-lite", "gemini-3.1-flash-lite"]
        );
        assert_eq!(c.stt_model, "gemini-3.5-flash-lite");
        let c = VoiceConfig::from_lookup(lookup(&[
            ("VOICE_MODEL_PROVIDER", "gemini"),
            ("GEMINI_API_KEY", "k"),
            ("VOICE_MODELS", "google/gemini-x, gemini-y"),
            ("VOICE_PARSE_MODELS", "gemini-z"),
            ("VOICE_STT_MODEL", "google/gemini-s"),
        ]))
        .unwrap();
        assert_eq!(c.models, ["gemini-x", "gemini-y"]);
        assert_eq!(c.parse_models, ["gemini-z"]);
        assert_eq!(c.stt_model, "gemini-s");
        assert!(
            VoiceConfig::from_lookup(lookup(&[
                ("VOICE_MODEL_PROVIDER", "gemini"),
                ("GEMINI_API_KEY", "k"),
                ("VOICE_MODELS", "openai/gpt-4o"),
            ]))
            .is_err()
        );
    }
    #[test]
    fn gemini_requires_key_and_refuses_zdr() {
        assert!(VoiceConfig::from_lookup(lookup(&[("VOICE_MODEL_PROVIDER", "gemini")])).is_err());
        assert!(
            VoiceConfig::from_lookup(lookup(&[
                ("VOICE_MODEL_PROVIDER", "gemini"),
                ("GEMINI_API_KEY", " "),
            ]))
            .is_err()
        );
        assert!(
            VoiceConfig::from_lookup(lookup(&[
                ("VOICE_MODEL_PROVIDER", "gemini"),
                ("GEMINI_API_KEY", "k"),
                ("VOICE_REQUIRE_ZDR", "1"),
            ]))
            .is_err()
        );
        // The key is only required in gemini mode.
        assert!(VoiceConfig::from_lookup(lookup(&[])).is_ok());
    }
    #[test]
    fn scripted_forbidden_in_production() {
        // Without the explicit opt-in the scripted provider is refused anywhere.
        assert!(VoiceConfig::from_lookup(lookup(&[("VOICE_MODEL_PROVIDER", "scripted")])).is_err());
        let ok = VoiceConfig::from_lookup(lookup(&[
            ("VOICE_MODEL_PROVIDER", "scripted"),
            ("VOICE_ALLOW_SCRIPTED", "1"),
        ]))
        .unwrap();
        assert_eq!(ok.provider, VoiceProvider::Scripted);
        assert!(
            VoiceConfig::from_lookup(lookup(&[
                ("VOICE_MODEL_PROVIDER", "scripted"),
                ("VOICE_ALLOW_SCRIPTED", "1"),
                ("RAILWAY_ENVIRONMENT_NAME", "production")
            ]))
            .is_err()
        );
    }
}
