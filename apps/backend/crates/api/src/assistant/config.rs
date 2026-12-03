//! `ASSISTANT_*` variables. Paid models are permitted; defaults have no eval
//! headers, no PostHog survey.
use anyhow::{Context, bail, ensure};
use std::time::Duration;

/// Ordered tool-capable fallbacks; measured selection is recorded in eval results.
pub const DEFAULT_MODELS: &str = "z-ai/glm-5.3-flash,nvidia/nemotron-3.5-lightning:free";
pub const DEFAULT_ZAI_MODELS: &str = "glm-5.3-flash";
/// `reasoning.effort` values OpenRouter documents (checked 2026-10-25).
const REASONING_EFFORTS: [&str; 7] = ["max", "xhigh", "high", "medium", "low", "minimal", "none"];

/// Which `ChatModel` main.rs builds.
#[derive(Debug, Clone, Copy, PartialEq, Eq, Default)]
pub enum ModelProvider {
    #[default]
    OpenRouter,
    Zai,
    Scripted,
}
impl ModelProvider {
    pub fn as_str(self) -> &'static str {
        match self {
            Self::OpenRouter => "openrouter",
            Self::Zai => "zai",
            Self::Scripted => "scripted",
        }
    }

    pub(super) fn valid_model_id(self, id: &str) -> bool {
        match self {
            Self::Zai => {
                (1..=200).contains(&id.len())
                    && id
                        .bytes()
                        .all(|c| c.is_ascii_alphanumeric() || b".-_".contains(&c))
            }
            Self::OpenRouter | Self::Scripted => valid_model_id(id),
        }
    }
}

#[derive(Debug, Clone, PartialEq, Eq)]
pub struct AssistantConfig {
    /// Ordered provider model IDs, or `["scripted"]` for local/e2e rules.
    pub models: Vec<String>,
    pub daily_messages_per_store: u32,
    pub digest_model_max_per_day: u32,
    /// Honour `X-Taphoa-Eval-*` headers (test and eval deployments only).
    pub allow_eval_headers: bool,
    pub reasoning_effort: String,
    pub model_provider: ModelProvider,
    pub max_model_calls: usize,
    pub tool_timeout: Duration,
    pub feedback_survey_id: Option<String>,
    pub feedback_question_id: Option<String>,
    pub feedback_comment_question_id: Option<String>,
}
impl Default for AssistantConfig {
    fn default() -> Self {
        Self {
            models: DEFAULT_MODELS.split(',').map(str::to_owned).collect(),
            daily_messages_per_store: 60,
            digest_model_max_per_day: 200,
            allow_eval_headers: false,
            reasoning_effort: "low".into(),
            model_provider: ModelProvider::default(),
            max_model_calls: 6,
            tool_timeout: Duration::from_secs(5),
            feedback_survey_id: None,
            feedback_question_id: None,
            feedback_comment_question_id: None,
        }
    }
}
impl AssistantConfig {
    pub fn from_lookup(get: impl Fn(&str) -> Option<String>) -> anyhow::Result<Self> {
        // A variable that is set but blank counts as unset, like an empty Railway value.
        let get = |name: &str| {
            get(name)
                .map(|v| v.trim().to_owned())
                .filter(|v| !v.is_empty())
        };
        let mut config = Self::default();
        if let Some(value) = get("ASSISTANT_MODEL_PROVIDER") {
            config.model_provider = match value.to_ascii_lowercase().as_str() {
                "openrouter" => ModelProvider::OpenRouter,
                "zai" => ModelProvider::Zai,
                "scripted" => ModelProvider::Scripted,
                _ => bail!("ASSISTANT_MODEL_PROVIDER must be openrouter, zai, or scripted"),
            };
        }
        if let Some(value) = get("ASSISTANT_MODELS") {
            config.models = parse_models(&value, config.model_provider)?;
        } else if config.model_provider == ModelProvider::Zai {
            config.models = vec![DEFAULT_ZAI_MODELS.into()];
        }
        if let Some(value) = get("ASSISTANT_DAILY_MESSAGES_PER_STORE") {
            config.daily_messages_per_store = value
                .parse::<u32>()
                .ok()
                .filter(|cap| *cap > 0)
                .context("ASSISTANT_DAILY_MESSAGES_PER_STORE must be a positive integer")?;
        }
        if let Some(value) = get("DIGEST_MODEL_MAX_PER_DAY") {
            config.digest_model_max_per_day = value
                .parse::<u32>()
                .ok()
                .filter(|cap| *cap > 0)
                .context("DIGEST_MODEL_MAX_PER_DAY must be a positive integer")?;
        }
        config.allow_eval_headers = get("ASSISTANT_ALLOW_EVAL_HEADERS")
            .is_some_and(|v| v == "1" || v.eq_ignore_ascii_case("true"));
        if let Some(value) = get("ASSISTANT_REASONING_EFFORT") {
            let effort = value.to_ascii_lowercase();
            ensure!(
                REASONING_EFFORTS.contains(&effort.as_str()),
                "ASSISTANT_REASONING_EFFORT must be one of {}",
                REASONING_EFFORTS.join(", ")
            );
            config.reasoning_effort = effort;
        }
        if config.model_provider == ModelProvider::Scripted {
            ensure!(
                !get("RAILWAY_ENVIRONMENT_NAME")
                    .is_some_and(|v| v.eq_ignore_ascii_case("production")),
                "ASSISTANT_MODEL_PROVIDER=scripted is forbidden in production"
            );
            config.models = vec!["scripted".into()];
        }
        config.feedback_survey_id = get("ASSISTANT_FEEDBACK_SURVEY_ID");
        config.feedback_question_id = get("ASSISTANT_FEEDBACK_QUESTION_ID");
        config.feedback_comment_question_id = get("ASSISTANT_FEEDBACK_COMMENT_QUESTION_ID");
        Ok(config)
    }
    /// A remembered daily free-request limit never blocks a paid primary or eval override.
    pub fn free_quota_applies(&self, override_model: Option<&str>) -> bool {
        self.model_provider != ModelProvider::Zai
            && override_model.map_or_else(
                || !self.models.is_empty() && self.models.iter().all(|m| m.ends_with(":free")),
                |m| m.ends_with(":free"),
            )
    }
    pub fn from_env() -> anyhow::Result<Self> {
        Self::from_lookup(|name| std::env::var(name).ok())
    }
}
fn parse_models(value: &str, provider: ModelProvider) -> anyhow::Result<Vec<String>> {
    let models: Vec<String> = value
        .split(',')
        .map(str::trim)
        .filter(|id| !id.is_empty())
        .map(str::to_owned)
        .collect();
    ensure!(!models.is_empty(), "ASSISTANT_MODELS lists no model");
    for id in &models {
        ensure!(
            provider.valid_model_id(id),
            "ASSISTANT_MODELS contains an invalid model identifier for {}",
            provider.as_str()
        );
    }
    Ok(models)
}

/// Syntactic validation only: model availability and pricing belong to OpenRouter.
pub(super) fn valid_model_id(id: &str) -> bool {
    id.len() <= 200
        && id
            .split_once('/')
            .is_some_and(|(author, model)| !author.is_empty() && !model.is_empty())
        && id
            .bytes()
            .all(|c| c.is_ascii_alphanumeric() || b"/._:~-".contains(&c))
}

#[cfg(test)]
mod tests {
    use super::*;

    fn config(vars: &[(&str, &str)]) -> anyhow::Result<AssistantConfig> {
        AssistantConfig::from_lookup(|name| {
            vars.iter()
                .find(|(key, _)| *key == name)
                .map(|(_, value)| (*value).to_owned())
        })
    }

    #[test]
    fn defaults_apply_without_variables() {
        let parsed = config(&[]).unwrap();
        assert_eq!(parsed, AssistantConfig::default());
        assert_eq!(
            parsed.models,
            ["z-ai/glm-5.3-flash", "nvidia/nemotron-3.5-lightning:free"]
        );
        assert_eq!(parsed.daily_messages_per_store, 60);
        assert!(!parsed.allow_eval_headers);
        assert_eq!(parsed.reasoning_effort, "low");
        assert_eq!(parsed.model_provider, ModelProvider::OpenRouter);
        assert_eq!(parsed.max_model_calls, 6);
        assert_eq!(parsed.tool_timeout, Duration::from_secs(5));
        assert!(parsed.feedback_survey_id.is_none());
    }

    #[test]
    fn parses_every_variable() {
        let parsed = config(&[
            ("ASSISTANT_MODELS", " a/b:free , c/d:free ,, "),
            ("ASSISTANT_DAILY_MESSAGES_PER_STORE", "120"),
            ("ASSISTANT_ALLOW_EVAL_HEADERS", "true"),
            ("ASSISTANT_REASONING_EFFORT", "Medium"),
            ("ASSISTANT_MODEL_PROVIDER", "scripted"),
            ("ASSISTANT_FEEDBACK_SURVEY_ID", "survey-1"),
            ("ASSISTANT_FEEDBACK_QUESTION_ID", "q-rating"),
            ("ASSISTANT_FEEDBACK_COMMENT_QUESTION_ID", "q-comment"),
        ])
        .unwrap();
        assert_eq!(parsed.models, ["scripted"]);
        assert_eq!(parsed.daily_messages_per_store, 120);
        assert!(parsed.allow_eval_headers);
        assert_eq!(parsed.reasoning_effort, "medium");
        assert_eq!(parsed.model_provider, ModelProvider::Scripted);
        assert_eq!(parsed.feedback_survey_id.as_deref(), Some("survey-1"));
        assert_eq!(parsed.feedback_question_id.as_deref(), Some("q-rating"));
        assert_eq!(
            parsed.feedback_comment_question_id.as_deref(),
            Some("q-comment")
        );
    }

    #[test]
    fn blank_values_count_as_unset() {
        let parsed = config(&[
            ("ASSISTANT_MODELS", "  "),
            ("ASSISTANT_DAILY_MESSAGES_PER_STORE", ""),
            ("ASSISTANT_REASONING_EFFORT", " "),
            ("ASSISTANT_MODEL_PROVIDER", ""),
            ("ASSISTANT_FEEDBACK_SURVEY_ID", " "),
        ])
        .unwrap();
        assert_eq!(parsed, AssistantConfig::default());
    }

    #[test]
    fn zai_provider_selects_its_own_models_and_disables_free_quota() {
        let provider = ("ASSISTANT_MODEL_PROVIDER", " ZAI ");
        let parsed = config(&[provider]).unwrap();
        assert_eq!(parsed.model_provider.as_str(), "zai");
        assert_eq!(parsed.models, ["glm-5.3-flash"]);
        assert!(!parsed.free_quota_applies(None));
        assert!(!parsed.free_quota_applies(Some("a/b:free")));
        assert_eq!(
            config(&[provider, ("ASSISTANT_MODELS", "glm-5.3-flash, GLM_2")])
                .unwrap()
                .models,
            ["glm-5.3-flash", "GLM_2"]
        );
        let longest = "a".repeat(200);
        assert!(config(&[provider, ("ASSISTANT_MODELS", &longest)]).is_ok());
        let too_long = "a".repeat(201);
        for bad in [
            ",",
            "z-ai/glm-5.3-flash",
            "glm:free",
            "glm 5",
            "glm\t5",
            "glmé",
            &too_long,
        ] {
            assert!(
                config(&[provider, ("ASSISTANT_MODELS", bad)]).is_err(),
                "{bad:?}"
            );
        }
        let error = config(&[
            ("ASSISTANT_MODEL_PROVIDER", "invalid"),
            ("ASSISTANT_MODELS", ","),
        ])
        .unwrap_err();
        assert!(error.to_string().contains("ASSISTANT_MODEL_PROVIDER"));
    }

    #[test]
    fn paid_and_free_models_are_accepted_but_invalid_ids_are_rejected() {
        assert_eq!(
            config(&[("ASSISTANT_MODELS", "openai/gpt-4.1-mini,a/b:free")])
                .unwrap()
                .models,
            ["openai/gpt-4.1-mini", "a/b:free"]
        );
        for bad in [",", ":free", "a/", "/b", "a/b c", "a/b\nsecret", "a/b?x=1"] {
            assert!(config(&[("ASSISTANT_MODELS", bad)]).is_err(), "{bad}");
        }
    }

    #[test]
    fn free_quota_only_applies_to_free_chains_or_free_overrides() {
        let paid = AssistantConfig::default();
        assert!(!paid.free_quota_applies(None));
        assert!(paid.free_quota_applies(Some("x/model:free")));
        let free = config(&[("ASSISTANT_MODELS", "x/one:free,x/two:free")]).unwrap();
        assert!(free.free_quota_applies(None));
        assert!(!free.free_quota_applies(Some("x/paid")));
    }

    #[test]
    fn eval_headers_need_an_explicit_one_or_true() {
        for (value, expected) in [
            ("1", true),
            ("true", true),
            ("TRUE", true),
            ("0", false),
            ("false", false),
            ("yes", false),
            ("on", false),
            ("2", false),
        ] {
            let parsed = config(&[("ASSISTANT_ALLOW_EVAL_HEADERS", value)]).unwrap();
            assert_eq!(parsed.allow_eval_headers, expected, "{value}");
        }
    }

    #[test]
    fn invalid_numbers_effort_and_provider_are_rejected() {
        for (name, value) in [
            ("ASSISTANT_DAILY_MESSAGES_PER_STORE", "0"),
            ("ASSISTANT_DAILY_MESSAGES_PER_STORE", "-3"),
            ("ASSISTANT_DAILY_MESSAGES_PER_STORE", "many"),
            ("ASSISTANT_DAILY_MESSAGES_PER_STORE", "99999999999"),
            ("ASSISTANT_REASONING_EFFORT", "lwo"),
            ("ASSISTANT_MODEL_PROVIDER", "openai"),
        ] {
            let error = config(&[(name, value)]).unwrap_err().to_string();
            assert!(error.contains(name), "{name}={value}: {error}");
        }
    }
}

#[cfg(test)]
mod digest_tests {
    use super::AssistantConfig;

    #[test]
    fn digest_limit_defaults_and_requires_a_positive_integer() {
        assert_eq!(AssistantConfig::default().digest_model_max_per_day, 200);
        let parse = |v: &str| {
            AssistantConfig::from_lookup(|key| {
                (key == "DIGEST_MODEL_MAX_PER_DAY").then(|| v.to_owned())
            })
        };
        assert_eq!(parse("7").unwrap().digest_model_max_per_day, 7);
        for value in ["0", "-1", "oops", "4294967296"] {
            assert!(
                parse(value)
                    .unwrap_err()
                    .to_string()
                    .contains("DIGEST_MODEL_MAX_PER_DAY")
            );
        }
    }
}
