use crate::ratelimit::{ClientIpSource, RateLimits};
use anyhow::{Context, bail};
use base64::{Engine as _, engine::general_purpose::STANDARD_NO_PAD_INDIFFERENT};
use std::{
    path::{Path, PathBuf},
    process::Command,
    sync::Arc,
};
use taphoa_recognition::ocr::VietOcr;
use taphoa_recognition::{
    DinoEmbedder, Embedder, ModelSpec, OnnxEmbedder, SamOptions, SamSegmenter, Segmenter,
};

// No Debug: contains the optional Clerk secret key.
#[derive(Clone)]
pub struct ClerkSettings {
    pub issuer: String,
    pub jwks_url: String,
    pub api_url: String,
    pub authorized_parties: Vec<String>,
    pub secret_key: Option<String>,
}
impl ClerkSettings {
    pub fn from_lookup(get: impl Fn(&str) -> Option<String>) -> anyhow::Result<Option<Self>> {
        // Values are trimmed, because a trailing newline or padding from a `.env` file or a
        // secret store breaks a header or an exact issuer match. A blank value (an empty
        // line, a whitespace-only secret) counts as unset.
        let get = |name: &str| {
            get(name)
                .map(|value| value.trim().to_owned())
                .filter(|value| !value.is_empty())
        };
        let derived_issuer = get("CLERK_PUBLISHABLE_KEY")
            .map(|key| -> anyhow::Result<String> {
                let encoded = key
                    .strip_prefix("pk_test_")
                    .or_else(|| key.strip_prefix("pk_live_"))
                    .context("CLERK_PUBLISHABLE_KEY must start with pk_test_ or pk_live_")?;
                let decoded = STANDARD_NO_PAD_INDIFFERENT
                    .decode(encoded)
                    .context("CLERK_PUBLISHABLE_KEY must contain standard base64")?;
                let decoded = String::from_utf8(decoded)
                    .context("CLERK_PUBLISHABLE_KEY must encode a frontend API host")?;
                let host = decoded.strip_suffix('$').unwrap_or(&decoded);
                if host.is_empty()
                    || host.len() > 253
                    || !host.split('.').all(|label| {
                        !label.is_empty()
                            && label.len() <= 63
                            && !label.starts_with('-')
                            && !label.ends_with('-')
                            && label
                                .bytes()
                                .all(|b| b.is_ascii_alphanumeric() || b == b'-')
                    })
                {
                    bail!("CLERK_PUBLISHABLE_KEY must encode a frontend API host");
                }
                Ok(format!("https://{host}"))
            })
            .transpose()?;
        let Some(issuer) = get("CLERK_ISSUER").or(derived_issuer) else {
            return Ok(None);
        };
        Ok(Some(Self {
            jwks_url: get("CLERK_JWKS_URL")
                .unwrap_or_else(|| format!("{issuer}/.well-known/jwks.json")),
            issuer,
            api_url: get("CLERK_API_URL").unwrap_or_else(|| "https://api.clerk.com".into()),
            authorized_parties: get("CLERK_AUTHORIZED_PARTIES")
                .unwrap_or_default()
                .split(',')
                .map(str::trim)
                .filter(|party| !party.is_empty())
                .map(str::to_owned)
                .collect(),
            secret_key: get("CLERK_SECRET_KEY"),
        }))
    }
}

// No Debug: contains the optional Clerk secret key.
#[derive(Clone)]
pub struct Config {
    pub clock: crate::time::Clock,
    pub sale_window: crate::time::SaleWindow,
    pub port: u16,
    pub database_url: Option<String>,
    pub redis_url: Option<String>,
    pub encoder: Option<PathBuf>,
    pub decoder: Option<PathBuf>,
    pub dino_model: Option<PathBuf>,
    pub siglip2_model: Option<PathBuf>,
    pub embedder_name: String,
    pub edge_card: Option<Arc<taphoa_recognition::edge::ModelCard>>,
    edge_card_path: Option<PathBuf>,
    edge_model_dir: PathBuf,
    pub edge_segmenter: bool,
    pub edge_ort_threads: usize,
    pub embed_threads: usize,
    pub ocr_det: Option<PathBuf>,
    pub ocr_encoder: Option<PathBuf>,
    pub ocr_decoder: Option<PathBuf>,
    pub ocr_vocab: Option<PathBuf>,
    pub ocr_threads: usize,
    pub model_idle_unload_secs: u64,
    pub inference_url: Option<String>,
    pub inference_token: Option<String>,
    pub inference_allow_plaintext: bool,
    pub document_probe_concurrency: usize,
    pub clerk: Option<ClerkSettings>,
    pub db_max_connections: u32,
    pub rate_limits: RateLimits,
    pub client_ip: ClientIpSource,
}
impl Config {
    pub fn from_env() -> anyhow::Result<Self> {
        Self::from_lookup(|name| std::env::var(name).ok())
    }
    pub fn from_lookup(get: impl Fn(&str) -> Option<String>) -> anyhow::Result<Self> {
        let embedder_name = get("EMBEDDER")
            .filter(|value| !value.is_empty())
            .unwrap_or_else(|| "dinov2".into());
        if !matches!(
            embedder_name.as_str(),
            "dinov2" | "siglip2" | "edge" | "mock"
        ) {
            bail!("EMBEDDER must be dinov2, siglip2 or edge (mock is for local/e2e only)");
        }
        let edge_segmenter = match get("SEGMENTER").as_deref() {
            None | Some("" | "sam") => false,
            Some("edge") => true,
            _ => bail!("SEGMENTER must be sam or edge"),
        };
        let edge_card_path = get("EDGE_MODELS_CARD").map(PathBuf::from);
        let edge_model_dir = get("MODEL_DIR")
            .map(PathBuf::from)
            .unwrap_or_else(|| PathBuf::from("models"));
        let edge_card = edge_card_path
            .as_deref()
            .map(|path| {
                taphoa_recognition::edge::ModelCard::load(path, &edge_model_dir)
                    .with_context(|| format!("load EDGE_MODELS_CARD {}", path.display()))
                    .map(Arc::new)
            })
            .transpose()?;
        if (edge_segmenter || embedder_name == "edge") && edge_card.is_none() {
            bail!("edge models require EDGE_MODELS_CARD");
        }
        if embedder_name == "edge"
            && let Some(card) = &edge_card
        {
            crate::vector::register_edge_model(&card.embedder.model.id);
        }
        let inference_url = get("INFERENCE_URL").filter(|url| !url.trim().is_empty());
        let inference_token = inference_url
            .as_ref()
            .map(|_| {
                get("INFERENCE_TOKEN")
                    .filter(|token| !token.trim().is_empty())
                    .context("INFERENCE_TOKEN is required when INFERENCE_URL is set")
            })
            .transpose()?;
        let inference_allow_plaintext = match get("INFERENCE_ALLOW_PLAINTEXT").as_deref() {
            None | Some("0") => false,
            Some("1") => true,
            _ => bail!("INFERENCE_ALLOW_PLAINTEXT must be 0 or 1"),
        };
        if let Some(url) = &inference_url {
            crate::remote_models::validate_url(url, inference_allow_plaintext)?;
        }
        let clerk = ClerkSettings::from_lookup(&get)?;
        if clerk.is_none() {
            bail!("CLERK_PUBLISHABLE_KEY or CLERK_ISSUER is required");
        }
        let db_max_connections = get("DB_MAX_CONNECTIONS")
            .unwrap_or_else(|| "10".into())
            .parse()
            .context("DB_MAX_CONNECTIONS must be a positive integer")?;
        if db_max_connections == 0 {
            bail!("DB_MAX_CONNECTIONS must be a positive integer");
        }
        let positive = |name: &str, default: u32| -> anyhow::Result<u32> {
            let value = match get(name) {
                Some(raw) => raw
                    .parse()
                    .with_context(|| format!("{name} must be a positive integer"))?,
                None => default,
            };
            if value == 0 {
                bail!("{name} must be a positive integer");
            }
            Ok(value)
        };
        let ocr_det = get("OCR_DET_PATH").map(PathBuf::from);
        let ocr_encoder = get("OCR_ENCODER_PATH").map(PathBuf::from);
        let ocr_decoder = get("OCR_DECODER_PATH").map(PathBuf::from);
        let ocr_vocab = get("OCR_VOCAB_PATH").map(PathBuf::from);
        let configured = [&ocr_det, &ocr_encoder, &ocr_decoder, &ocr_vocab]
            .iter()
            .filter(|p| p.is_some())
            .count();
        if configured != 0 && configured != 4 {
            bail!(
                "set all OCR_DET_PATH, OCR_ENCODER_PATH, OCR_DECODER_PATH and OCR_VOCAB_PATH, or none"
            );
        }
        let ocr_threads = positive("OCR_THREADS", 4)? as usize;
        let embed_threads = positive("EMBED_THREADS", 4)? as usize;
        let defaults = RateLimits::default();
        let rate_limits = RateLimits {
            store_create_per_hour: positive(
                "RATE_LIMIT_STORE_CREATE_PER_HOUR",
                defaults.store_create_per_hour,
            )?,
            join_per_hour: positive("RATE_LIMIT_JOIN_PER_HOUR", defaults.join_per_hour)?,
            pin_attempts: positive("RATE_LIMIT_PIN_ATTEMPTS", defaults.pin_attempts)?,
            scan_per_minute: positive("RATE_LIMIT_SCAN_PER_MINUTE", defaults.scan_per_minute)?,
            segment_per_minute: positive(
                "RATE_LIMIT_SEGMENT_PER_MINUTE",
                defaults.segment_per_minute,
            )?,
            receipt_per_minute: positive(
                "RATE_LIMIT_RECEIPT_PER_MINUTE",
                defaults.receipt_per_minute,
            )?,
            receipt_store_per_day: positive(
                "RATE_LIMIT_RECEIPT_STORE_PER_DAY",
                defaults.receipt_store_per_day,
            )?,
        };
        let hops = positive("TRUSTED_PROXY_HOPS", 1)? as usize;
        let client_ip = ClientIpSource::parse(
            &get("CLIENT_IP_SOURCE").unwrap_or_else(|| "peer".into()),
            hops,
        )?;
        let window_defaults = crate::time::SaleWindow::default();
        let sale_window = crate::time::SaleWindow {
            max_age: chrono::Duration::hours(positive(
                "SALE_MAX_AGE_HOURS",
                window_defaults.max_age.num_hours() as u32,
            )? as i64),
            max_future: chrono::Duration::seconds(positive(
                "SALE_MAX_FUTURE_SECONDS",
                window_defaults.max_future.num_seconds() as u32,
            )? as i64),
        };
        Ok(Self {
            clock: crate::time::Clock::from_lookup(&get)?,
            sale_window,
            ocr_det,
            ocr_encoder,
            ocr_decoder,
            ocr_vocab,
            ocr_threads,
            inference_url,
            inference_token,
            inference_allow_plaintext,
            model_idle_unload_secs: get("MODEL_IDLE_UNLOAD_SECS")
                .unwrap_or_else(|| "900".into())
                .parse()
                .context("MODEL_IDLE_UNLOAD_SECS must be a nonnegative integer")?,
            document_probe_concurrency: positive("DOCUMENT_PROBE_CONCURRENCY", 1)? as usize,
            rate_limits,
            client_ip,
            port: get("PORT")
                .unwrap_or_else(|| "8080".into())
                .parse()
                .context("PORT must be a u16")?,
            database_url: get("DATABASE_URL"),
            redis_url: get("REDIS_URL"),
            encoder: get("SAM_ENCODER_PATH").map(PathBuf::from),
            decoder: get("SAM_DECODER_PATH").map(PathBuf::from),
            dino_model: get("DINO_MODEL_PATH").map(PathBuf::from),
            siglip2_model: get("SIGLIP2_MODEL_PATH").map(PathBuf::from),
            embedder_name,
            edge_card,
            edge_card_path,
            edge_model_dir,
            edge_segmenter,
            edge_ort_threads: taphoa_recognition::edge::ort_threads(
                get("EDGE_ORT_THREADS").as_deref(),
            )?,
            embed_threads,
            clerk,
            db_max_connections,
        })
    }
    /// Optional OCR adapter. Its detector() shares the detection session with scan callers.
    pub fn ocr(&self) -> anyhow::Result<Option<Arc<VietOcr>>> {
        match (
            &self.ocr_det,
            &self.ocr_encoder,
            &self.ocr_decoder,
            &self.ocr_vocab,
        ) {
            (None, None, None, None) => Ok(None),
            (Some(det), Some(enc), Some(dec), Some(vocab)) => {
                let paths = [det, enc, dec, vocab];
                if paths.iter().all(|p| !p.exists()) {
                    tracing::warn!("OCR weights absent; receipt OCR is unavailable");
                    return Ok(None);
                }
                if paths.iter().any(|p| !p.is_file()) {
                    bail!("OCR model files must all be present");
                }
                Ok(Some(Arc::new(VietOcr::load_paths(
                    det,
                    enc,
                    dec,
                    vocab,
                    self.ocr_threads,
                )?)))
            }
            _ => bail!("set all four OCR paths, or none"),
        }
    }
    pub fn sam_segmenter(&self) -> anyhow::Result<Option<Arc<SamSegmenter>>> {
        match (&self.encoder, &self.decoder) {
            (None, None) => Ok(None),
            (Some(encoder), Some(decoder)) if !encoder.exists() && !decoder.exists() => {
                tracing::warn!("SAM weights absent; segmentation is unavailable");
                Ok(None)
            }
            (Some(encoder), Some(decoder)) => Ok(Some(Arc::new(SamSegmenter::load(
                encoder,
                decoder,
                SamOptions::from_env(),
            )?))),
            _ => bail!("set both SAM_ENCODER_PATH and SAM_DECODER_PATH, or neither"),
        }
    }
    pub fn segmenter(&self) -> anyhow::Result<Option<Arc<dyn Segmenter>>> {
        Ok(self.sam_segmenter()?.map(|s| s as Arc<dyn Segmenter>))
    }
    pub fn embedding_identity(&self) -> (String, usize, u32) {
        match self.embedder_name.as_str() {
            "edge" => {
                let spec = &self
                    .edge_card
                    .as_ref()
                    .expect("validated edge config")
                    .embedder;
                (
                    spec.model.id.clone(),
                    spec.output_dim,
                    spec.model.input_side,
                )
            }
            "mock" => {
                let model = taphoa_recognition::MockEmbedder;
                (
                    model.model().into(),
                    model.dim(),
                    DinoEmbedder::DEFAULT_SIDE,
                )
            }
            name => {
                let spec = if name == "siglip2" {
                    ModelSpec::siglip2()
                } else {
                    ModelSpec::dinov2(DinoEmbedder::configured_side())
                        .expect("validated DINOv2 side")
                };
                (spec.model_id(), spec.dim, spec.side)
            }
        }
    }

    pub(crate) fn ensure_edge_artifact(&self, role: &str, path: &Path) -> anyhow::Result<()> {
        if path.try_exists()? {
            return Ok(());
        }
        let card = self
            .edge_card_path
            .as_deref()
            .context("missing edge model card")?;
        let status = Command::new("python3")
            .arg("/usr/local/libexec/fetch-edge-models.py")
            .arg(card)
            .arg(&self.edge_model_dir)
            .args(["0", role])
            .status()
            .context("run edge model downloader")?;
        anyhow::ensure!(status.success(), "edge {role} download failed ({status})");
        Ok(())
    }

    pub fn embedder(&self) -> anyhow::Result<Option<Arc<dyn Embedder>>> {
        if self.embedder_name == "mock" {
            return Ok(Some(Arc::new(taphoa_recognition::MockEmbedder)));
        }
        if self.embedder_name == "edge" {
            let card = self.edge_card.as_ref().context("missing edge model card")?;
            self.ensure_edge_artifact("embedder", &card.embedder.model.path)?;
            return Ok(Some(Arc::new(OnnxEmbedder::load_edge(
                &card.embedder,
                self.edge_ort_threads,
            )?)));
        }
        let path = if self.embedder_name == "siglip2" {
            &self.siglip2_model
        } else {
            &self.dino_model
        };
        match path {
            None => Ok(None),
            Some(model) if !model.exists() => {
                tracing::warn!(
                    embedder = self.embedder_name,
                    "embedder weights absent; scan recognition is unavailable"
                );
                Ok(None)
            }
            Some(model) => {
                let embedder = if self.embedder_name == "siglip2" {
                    OnnxEmbedder::load_with_spec(model, self.embed_threads, ModelSpec::siglip2())?
                } else {
                    DinoEmbedder::load(model, self.embed_threads)?
                };
                Ok(Some(Arc::new(embedder)))
            }
        }
    }
}
#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn embedder_selection_defaults_to_dinov2_and_optional_model_is_not_loaded_by_default() {
        let config = Config::from_lookup(|name| match name {
            "CLERK_ISSUER" => Some("https://test.clerk.accounts.dev".into()),
            "DINO_MODEL_PATH" => Some("dino.onnx".into()),
            "SIGLIP2_MODEL_PATH" => Some("siglip.onnx".into()),
            _ => None,
        })
        .unwrap();
        assert_eq!(config.embedder_name, "dinov2");
        assert_eq!(config.embed_threads, 4);
        assert_eq!(config.siglip2_model, Some(PathBuf::from("siglip.onnx")));
        assert_eq!(config.dino_model, Some(PathBuf::from("dino.onnx")));

        let siglip = Config::from_lookup(|name| match name {
            "CLERK_ISSUER" => Some("https://test.clerk.accounts.dev".into()),
            "EMBEDDER" => Some("siglip2".into()),
            _ => None,
        })
        .unwrap();
        assert_eq!(siglip.embedder_name, "siglip2");

        assert!(
            Config::from_lookup(|name| match name {
                "CLERK_ISSUER" => Some("https://test.clerk.accounts.dev".into()),
                "EMBEDDER" => Some("siglip-typo".into()),
                _ => None,
            })
            .is_err()
        );
    }
    #[test]
    fn idle_timeout_defaults_and_accepts_zero() {
        for (raw, expected) in [
            (None, Some(900)),
            (Some("0"), Some(0)),
            (Some("15"), Some(15)),
            (Some("-1"), None),
            (Some("bad"), None),
        ] {
            let config = Config::from_lookup(|name| match name {
                "CLERK_ISSUER" => Some("https://test.clerk.accounts.dev".into()),
                "MODEL_IDLE_UNLOAD_SECS" => raw.map(str::to_owned),
                _ => None,
            });
            assert_eq!(config.ok().map(|c| c.model_idle_unload_secs), expected);
        }
    }
    #[test]
    fn startup_validates_business_clock_override() {
        for (raw, environment, valid) in [
            ("2026-01-15T10:00:00+07:00", "test", true),
            ("10:00", "test", true),
            ("2026-01-15T10:00:00+07:00", "production", false),
            ("10:00", "production", false),
        ] {
            let config = Config::from_lookup(|name| match name {
                "CLERK_ISSUER" => Some("https://test.clerk.accounts.dev".into()),
                "TAPHOA_TEST_NOW" => Some(raw.into()),
                "RAILWAY_ENVIRONMENT_NAME" => Some(environment.into()),
                _ => None,
            });
            assert_eq!(config.is_ok(), valid);
            if let Ok(config) = config {
                assert_eq!(
                    config
                        .clock
                        .now()
                        .with_timezone(&crate::time::STORE_TZ)
                        .format("%H")
                        .to_string(),
                    "10"
                );
                if raw != "10:00" {
                    assert_eq!(config.clock.today().to_string(), "2026-01-15");
                }
            }
        }
    }

    #[test]
    fn ocr_paths_are_all_or_none_and_threads_are_positive() {
        let keys = [
            "OCR_DET_PATH",
            "OCR_ENCODER_PATH",
            "OCR_DECODER_PATH",
            "OCR_VOCAB_PATH",
        ];
        for mask in 0u8..16 {
            let config = Config::from_lookup(|name| {
                if name == "CLERK_ISSUER" {
                    return Some("https://test.clerk.accounts.dev".into());
                }
                keys.iter()
                    .position(|k| *k == name)
                    .filter(|i| mask & (1 << i) != 0)
                    .map(|_| "/missing/ocr".into())
            });
            if mask == 0 || mask == 15 {
                let config = config.unwrap();
                assert_eq!(config.ocr_threads, 4);
                assert!(config.ocr().unwrap().is_none());
            } else {
                assert!(config.err().unwrap().to_string().contains("OCR_"));
            }
        }
        for value in ["0", "bad", "-1"] {
            assert!(
                Config::from_lookup(|name| match name {
                    "CLERK_ISSUER" => Some("https://test.clerk.accounts.dev".into()),
                    "OCR_THREADS" => Some(value.into()),
                    _ => None,
                })
                .is_err()
            );
        }
        let config = Config::from_lookup(|name| match name {
            "CLERK_ISSUER" => Some("https://test.clerk.accounts.dev".into()),
            "OCR_THREADS" => Some("2".into()),
            _ => None,
        })
        .unwrap();
        assert_eq!(config.ocr_threads, 2);
    }
    #[test]
    fn validates_without_exposing_secret() {
        assert!(
            Config::from_lookup(|_| None)
                .err()
                .unwrap()
                .to_string()
                .contains("CLERK_ISSUER")
        );
        let secret = "private-short-value";
        let error = Config::from_lookup(|_| Some(secret.into()))
            .err()
            .unwrap()
            .to_string();
        assert!(!error.contains(secret));
        let defaults = Config::from_lookup(|name| {
            (name == "CLERK_ISSUER").then(|| "https://test.clerk.accounts.dev".into())
        })
        .unwrap();
        assert_eq!(defaults.port, 8080);
        assert_eq!(defaults.db_max_connections, 10);
        assert_eq!(defaults.document_probe_concurrency, 1);
        assert_eq!(defaults.rate_limits, RateLimits::default());
        assert_eq!(defaults.client_ip, ClientIpSource::Peer);
        assert!(defaults.segmenter().unwrap().is_none());
        for (key, value) in [
            ("PORT", "65536"),
            ("DB_MAX_CONNECTIONS", "0"),
            ("DB_MAX_CONNECTIONS", "bad"),
            ("DOCUMENT_PROBE_CONCURRENCY", "0"),
            ("DOCUMENT_PROBE_CONCURRENCY", "bad"),
            ("DOCUMENT_PROBE_CONCURRENCY", "-1"),
            ("RATE_LIMIT_PIN_ATTEMPTS", "0"),
            ("RATE_LIMIT_JOIN_PER_HOUR", "x"),
            ("CLIENT_IP_SOURCE", "spoofable"),
            ("TRUSTED_PROXY_HOPS", "0"),
        ] {
            assert!(
                Config::from_lookup(|name| match name {
                    "CLERK_ISSUER" => Some("https://test.clerk.accounts.dev".into()),
                    name if name == key => Some(value.into()),
                    _ => None,
                })
                .is_err()
            );
        }
    }
    const BLANKS: [&str; 4] = ["", " ", "\t", " \n "];

    #[test]
    fn blank_clerk_values_are_unset() {
        let issuer = "https://test.clerk.accounts.dev";
        for blank in BLANKS {
            let settings = ClerkSettings::from_lookup(|name| match name {
                "CLERK_ISSUER" => Some(issuer.into()),
                n if n.starts_with("CLERK_") => Some(blank.into()),
                _ => None,
            })
            .unwrap()
            .unwrap();
            assert_eq!(settings.issuer, issuer);
            assert_eq!(settings.jwks_url, format!("{issuer}/.well-known/jwks.json"));
            assert_eq!(settings.api_url, "https://api.clerk.com");
            assert!(settings.authorized_parties.is_empty());
            assert!(settings.secret_key.is_none(), "{blank:?}");
        }
        for blank in BLANKS {
            let derived = ClerkSettings::from_lookup(|name| match name {
                "CLERK_PUBLISHABLE_KEY" => Some("pk_test_dGVzdC5jbGVyay5hY2NvdW50cy5kZXYk".into()),
                n if n.starts_with("CLERK_") => Some(blank.into()),
                _ => None,
            })
            .unwrap()
            .unwrap();
            assert_eq!(derived.issuer, issuer, "{blank:?}");
        }
    }

    #[test]
    fn blank_publishable_key_without_issuer_is_not_configured() {
        for blank in BLANKS {
            let lookup = |name: &str| match name {
                "CLERK_PUBLISHABLE_KEY" | "CLERK_ISSUER" | "CLERK_SECRET_KEY" => {
                    Some(blank.to_string())
                }
                _ => None,
            };
            assert!(ClerkSettings::from_lookup(lookup).unwrap().is_none());
            let error = Config::from_lookup(lookup).err().unwrap().to_string();
            assert_eq!(error, "CLERK_PUBLISHABLE_KEY or CLERK_ISSUER is required");
        }
        let config = Config::from_lookup(|name| match name {
            "CLERK_PUBLISHABLE_KEY" => Some(" ".into()),
            "CLERK_ISSUER" => Some("https://test.clerk.accounts.dev".into()),
            _ => None,
        })
        .unwrap();
        assert!(config.clerk.unwrap().secret_key.is_none());
    }

    #[test]
    fn reads_service_and_model_settings() {
        let config = Config::from_lookup(|name| {
            if name.starts_with("CLERK_") && name != "CLERK_ISSUER" {
                return None;
            }
            Some(match name {
                "CLERK_ISSUER" => "https://test.clerk.accounts.dev".into(),
                "PORT" => "9000".into(),
                "INFERENCE_URL" => "https://inference.example".into(),
                "INFERENCE_TOKEN" => "config-test-token-at-least-32-characters".into(),
                "INFERENCE_ALLOW_PLAINTEXT" => "0".into(),
                "DB_MAX_CONNECTIONS" => "24".into(),
                "OCR_THREADS" => "4".into(),
                "MODEL_IDLE_UNLOAD_SECS" => "900".into(),
                "DOCUMENT_PROBE_CONCURRENCY" => "2".into(),
                "RATE_LIMIT_PIN_ATTEMPTS" => "3".into(),
                "CLIENT_IP_SOURCE" => "x-real-ip".into(),
                "TRUSTED_PROXY_HOPS" => "2".into(),
                "EMBEDDER" => "dinov2".into(),
                "SEGMENTER" => "sam".into(),
                "EDGE_MODELS_CARD" => return None,
                "EDGE_ORT_THREADS" => "3".into(),
                "EMBED_THREADS" => "4".into(),
                "TAPHOA_TEST_NOW" => return None,
                "SALE_MAX_AGE_HOURS" => "48".into(),
                "SALE_MAX_FUTURE_SECONDS" => "120".into(),
                n if n.starts_with("RATE_LIMIT_") => "7".into(),
                _ => name.into(),
            })
        })
        .unwrap();
        assert_eq!(config.port, 9000);
        assert_eq!(config.sale_window.max_age, chrono::Duration::hours(48));
        assert_eq!(
            config.sale_window.max_future,
            chrono::Duration::seconds(120)
        );
        assert_eq!(config.db_max_connections, 24);
        assert_eq!(config.document_probe_concurrency, 2);
        assert_eq!(config.rate_limits.pin_attempts, 3);
        assert_eq!(config.rate_limits.join_per_hour, 7);
        assert_eq!(config.client_ip, ClientIpSource::XRealIp);
        assert_eq!(config.database_url.as_deref(), Some("DATABASE_URL"));
        assert_eq!(config.redis_url.as_deref(), Some("REDIS_URL"));
        assert_eq!(config.encoder, Some(PathBuf::from("SAM_ENCODER_PATH")));
        assert_eq!(config.decoder, Some(PathBuf::from("SAM_DECODER_PATH")));
        assert_eq!(config.embedder_name, "dinov2");
        assert_eq!(config.embed_threads, 4);
        assert_eq!(config.edge_ort_threads, 3);
        assert!(!config.edge_segmenter);
    }
}

#[cfg(test)]
mod deployment_variables_tests {
    use super::*;

    #[test]
    fn missing_worker_url_keeps_edge_models_local() {
        let config = |url: Option<&str>, token: Option<&str>| {
            Config::from_lookup(|name| match name {
                "CLERK_ISSUER" => Some("https://test.clerk.example".into()),
                "EMBEDDER" | "SEGMENTER" => Some("edge".into()),
                "EDGE_MODELS_CARD" => Some(
                    concat!(
                        env!("CARGO_MANIFEST_DIR"),
                        "/../recognition/tests/fixtures/edge-models.json"
                    )
                    .into(),
                ),
                "INFERENCE_URL" => url.map(str::to_string),
                "INFERENCE_TOKEN" => token.map(str::to_string),
                _ => None,
            })
        };
        for url in [None, Some("")] {
            let config = config(url, Some("retained-token")).unwrap();
            assert!(config.edge_segmenter);
            assert!(config.edge_card.is_some());
            assert!(config.inference_url.is_none());
            assert!(config.inference_token.is_none());
        }
        assert!(config(Some("https://inference.example"), None).is_err());
    }

    #[test]
    fn new_inference_variables_are_preserved_and_documented() {
        let railway = include_str!(concat!(
            env!("CARGO_MANIFEST_DIR"),
            "/../../../../.railway/railway.ts"
        ));
        let example = include_str!(concat!(env!("CARGO_MANIFEST_DIR"), "/../../.env.example"));
        for variable in [
            "MODEL_IDLE_UNLOAD_SECS",
            "INFERENCE_URL",
            "INFERENCE_TOKEN",
            "INFERENCE_ALLOW_PLAINTEXT",
            "INFERENCE_PROVIDER",
            "INFERENCE_GPU_MEM_MB",
        ] {
            assert!(
                railway.contains(&format!("{variable}: preserve()")),
                "{variable} must survive IaC apply"
            );
            assert!(
                example.contains(&format!("{variable}=")),
                "{variable} must be discoverable locally"
            );
        }
    }
}
