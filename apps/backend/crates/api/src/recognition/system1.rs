//! Confidence-gated visual decisions for a single checkout basket.
pub(super) mod scan;

use anyhow::{Context, bail};
use async_trait::async_trait;
use base64::{Engine as _, engine::general_purpose::STANDARD as BASE64};
use image::{Rgb, RgbImage, imageops};
use reqwest::{Client, StatusCode, Url, header};
use serde::{Deserialize, Serialize};
use serde_json::{Map, Value, json};
use std::{sync::Arc, time::Duration};
use uuid::Uuid;

const DEFAULT_HIGH: f32 = 0.72;
const MIN_MARGIN: f32 = 0.10;

pub fn should_escalate(
    scores: impl IntoIterator<Item = [Option<f32>; 2]>,
    high: f32,
    relaxed_count_mismatch: bool,
) -> bool {
    relaxed_count_mismatch
        || scores.into_iter().any(|[first, second]| {
            let second = second.unwrap_or(-1.0);
            first.is_none_or(|first| {
                !first.is_finite()
                    || !second.is_finite()
                    || first < high
                    || first - second < MIN_MARGIN - f32::EPSILON
            })
        })
}

#[derive(Clone, Copy, Debug, Default, PartialEq, Eq, Serialize, Deserialize)]
#[serde(rename_all = "snake_case")]
pub enum Provider {
    #[default]
    Off,
    Typesafe,
    Openrouter,
}

#[derive(Clone, Copy, Debug, PartialEq, Eq, Serialize, Deserialize)]
#[serde(rename_all = "snake_case")]
pub enum Failure {
    BudgetExhausted,
    BudgetUnavailable,
    RequestDeadline,
    PreparationFailed,
    Timeout,
    Offline,
    RateLimited,
    ProviderError,
    InvalidResponse,
}

#[derive(Clone, Copy, Debug, Default, Serialize, Deserialize)]
pub struct ScanEscalation {
    pub escalated: bool,
    pub api_provider: Provider,
    pub api_latency_ms: Option<u64>,
    pub estimated_cost_usd: f64,
    pub fallback_reason: Option<Failure>,
}

async fn reserve_budget(
    pool: &sqlx::PgPool,
    utc_day: chrono::NaiveDate,
    limit: u32,
) -> Result<bool, sqlx::Error> {
    if limit == 0 {
        return Ok(false);
    }
    let reservation = sqlx::query_scalar::<_, i64>(
        "INSERT INTO system1_daily_budget (utc_day, calls) VALUES ($1, 1)
         ON CONFLICT (utc_day) DO UPDATE SET calls = system1_daily_budget.calls + 1
         WHERE system1_daily_budget.calls < $2
         RETURNING calls",
    )
    .bind(utc_day)
    .bind(i64::from(limit))
    .fetch_optional(pool)
    .await?;
    Ok(reservation.is_some())
}

#[derive(Clone)]
pub struct System1 {
    provider: Arc<dyn System1Provider>,
    high: f32,
    card_high: Option<(String, f32)>,
    timeout: Duration,
    daily_calls: u32,
    estimated_cost_usd: f64,
}

impl Default for System1 {
    fn default() -> Self {
        Self::new(Arc::new(NoopLocal), DEFAULT_HIGH, Duration::ZERO, 0, 0.0)
    }
}

impl System1 {
    pub fn new(
        provider: Arc<dyn System1Provider>,
        high: f32,
        timeout: Duration,
        daily_calls: u32,
        estimated_cost_usd: f64,
    ) -> Self {
        Self {
            provider,
            high,
            card_high: None,
            timeout,
            daily_calls,
            estimated_cost_usd,
        }
    }

    pub(crate) fn enabled(&self) -> bool {
        self.provider.kind() != Provider::Off
    }

    pub(crate) fn high_for(&self, model: &str) -> f32 {
        self.card_high
            .as_ref()
            .filter(|(id, _)| id == model)
            .map_or(self.high, |(_, high)| *high)
    }

    pub fn from_env() -> anyhow::Result<Self> {
        Self::from_config(|key| std::env::var(key).ok())
    }

    fn from_config(get: impl Fn(&str) -> Option<String>) -> anyhow::Result<Self> {
        let card = get("EDGE_MODELS_CARD")
            .map(|path| -> anyhow::Result<Value> {
                let bytes = std::fs::read(&path)
                    .with_context(|| format!("read EDGE_MODELS_CARD {path}"))?;
                serde_json::from_slice(&bytes)
                    .with_context(|| format!("parse EDGE_MODELS_CARD {path}"))
            })
            .transpose()?;
        let value = |key, default: &str| get(key).unwrap_or_else(|| default.into());
        let provider: Arc<dyn System1Provider> = match value("SYSTEM1_PROVIDER", "off").as_str() {
            "off" => return Ok(Self::default()),
            "typesafe" => {
                let key = value("TYPESAFE_API_KEY", "");
                if key.trim().is_empty() {
                    return Ok(Self::default());
                }
                Arc::new(TypesafeJev::new(
                    &value("JEV_URL", "https://api.typesafe.ai/v1/systemone"),
                    &key,
                    &value("JEV_MODEL", "jev-1.14.0"),
                )?)
            }
            "openrouter" => Arc::new(OpenRouterVlm::new(
                &value(
                    "SYSTEM1_OPENROUTER_URL",
                    "https://openrouter.ai/api/v1/chat/completions",
                ),
                &value("OPENROUTER_API_KEY", ""),
                &value("SYSTEM1_OPENROUTER_MODEL", ""),
            )?),
            _ => bail!("SYSTEM1_PROVIDER must be off, typesafe or openrouter"),
        };
        let high: f32 = value("SYSTEM1_HIGH_THRESHOLD", "0.72")
            .parse()
            .context("invalid SYSTEM1_HIGH_THRESHOLD")?;
        let timeout_ms: u64 = value("SYSTEM1_TIMEOUT_MS", "1500")
            .parse()
            .context("invalid SYSTEM1_TIMEOUT_MS")?;
        let daily_calls: u32 = value("SYSTEM1_DAILY_CALL_LIMIT", "1000")
            .parse()
            .context("invalid SYSTEM1_DAILY_CALL_LIMIT")?;
        let cost: f64 = value("SYSTEM1_ESTIMATED_COST_USD", "0.001")
            .parse()
            .context("invalid SYSTEM1_ESTIMATED_COST_USD")?;
        if !(0.0..=1.0).contains(&high)
            || !(1..=crate::inference::REQUEST_BUDGET.as_millis() as u64).contains(&timeout_ms)
            || !(cost.is_finite() && cost >= 0.0)
        {
            bail!("System-1 threshold, timeout or estimated cost is outside its valid range");
        }
        let mut system = Self::new(
            provider,
            high,
            Duration::from_millis(timeout_ms),
            daily_calls,
            cost,
        );
        // Read the optional API-side calibration without changing the shared infer card.
        if let Some(card) = card
            && let Some(threshold) = card.pointer("/embedder/thresholds/system1_high")
        {
            let high = threshold
                .as_f64()
                .filter(|high| (0.0..=1.0).contains(high))
                .context("invalid embedder.thresholds.system1_high")? as f32;
            let id = card["embedder"]["id"]
                .as_str()
                .context("missing embedder.id")?;
            system.card_high = Some((id.into(), high));
        }
        Ok(system)
    }
}

pub struct Basket {
    pub scene: Vec<u8>,
    pub items: Vec<BasketItem>,
}

pub struct BasketItem {
    pub position: usize,
    pub jpeg: Vec<u8>,
    /// Normalized xyxy coordinates in the original frame.
    pub bbox: [f32; 4],
    pub ocr_hint: String,
    pub candidates: Vec<Choice>,
}

#[derive(Serialize)]
pub struct Choice {
    pub id: Uuid,
    pub name: String,
}

#[derive(Debug)]
pub struct Answer {
    pub choice: Option<Uuid>,
    pub foreground: f32,
}

#[async_trait]
pub trait System1Provider: Send + Sync {
    fn kind(&self) -> Provider;
    async fn rerank(&self, basket: &Basket) -> Result<Vec<Answer>, Failure>;
}

pub struct NoopLocal;

#[async_trait]
impl System1Provider for NoopLocal {
    fn kind(&self) -> Provider {
        Provider::Off
    }

    async fn rerank(&self, _: &Basket) -> Result<Vec<Answer>, Failure> {
        Ok(Vec::new())
    }
}

struct Http {
    client: Client,
    url: Url,
    model: String,
}

impl Http {
    fn new(url: &str, api_key: &str, model: &str) -> anyhow::Result<Self> {
        if api_key.trim().is_empty() || model.trim().is_empty() {
            bail!("System-1 provider requires an API key and model");
        }
        let url = Url::parse(url).context("invalid System-1 provider URL")?;
        if !matches!(url.scheme(), "http" | "https")
            || url.host_str().is_none()
            || !url.username().is_empty()
            || url.password().is_some()
        {
            bail!("invalid System-1 provider URL");
        }
        let mut authorization =
            header::HeaderValue::from_str(&format!("Bearer {}", api_key.trim()))
                .context("invalid System-1 authorization header")?;
        authorization.set_sensitive(true);
        let mut headers = header::HeaderMap::new();
        headers.insert(header::AUTHORIZATION, authorization);
        let _ = rustls::crypto::ring::default_provider().install_default();
        let client = Client::builder()
            .default_headers(headers)
            .retry(reqwest::retry::never())
            .redirect(reqwest::redirect::Policy::none())
            .build()?;
        Ok(Self {
            client,
            url,
            model: model.into(),
        })
    }

    async fn send(&self, request: reqwest::RequestBuilder) -> Result<Value, Failure> {
        let response = request.send().await.map_err(transport_failure)?;
        match response.status() {
            StatusCode::TOO_MANY_REQUESTS => return Err(Failure::RateLimited),
            status if !status.is_success() => return Err(Failure::ProviderError),
            _ => {}
        }
        let mut response = response;
        let mut body = Vec::new();
        while let Some(chunk) = response.chunk().await.map_err(transport_failure)? {
            if body.len() + chunk.len() > 256 * 1024 {
                return Err(Failure::InvalidResponse);
            }
            body.extend_from_slice(&chunk);
        }
        serde_json::from_slice(&body).map_err(|_| Failure::InvalidResponse)
    }
}

fn transport_failure(error: reqwest::Error) -> Failure {
    if error.is_timeout() {
        Failure::Timeout
    } else {
        Failure::Offline
    }
}

pub struct TypesafeJev(Http);

impl TypesafeJev {
    pub fn new(url: &str, api_key: &str, model: &str) -> anyhow::Result<Self> {
        Ok(Self(Http::new(url, api_key, model)?))
    }
}

fn square_jpeg(image: &RgbImage, side: u32) -> Result<Vec<u8>, image::ImageError> {
    let scale = f64::from(side) / f64::from(image.width().max(image.height()));
    let fit = |axis| (f64::from(axis) * scale).round().max(1.0) as u32;
    let resized = imageops::resize(
        image,
        fit(image.width()),
        fit(image.height()),
        imageops::FilterType::Triangle,
    );
    let mut canvas = RgbImage::from_pixel(side, side, Rgb([114; 3]));
    imageops::replace(
        &mut canvas,
        &resized,
        i64::from((side - resized.width()) / 2),
        i64::from((side - resized.height()) / 2),
    );
    let mut jpeg = Vec::new();
    image::codecs::jpeg::JpegEncoder::new_with_quality(&mut jpeg, 80).encode_image(&canvas)?;
    Ok(jpeg)
}

fn option_key(index: usize) -> String {
    format!("p{index}")
}

fn criteria(item: &BasketItem) -> Map<String, Value> {
    item.candidates
        .iter()
        .enumerate()
        .map(|(index, candidate)| (option_key(index), json!(candidate.name)))
        .collect()
}

fn decode_choice(raw: &Value, item: &BasketItem) -> Result<Option<Uuid>, Failure> {
    match raw.as_str() {
        Some("none") => Ok(None),
        Some(option) => item
            .candidates
            .iter()
            .enumerate()
            .find(|(index, _)| option_key(*index) == option)
            .map(|(_, candidate)| Some(candidate.id))
            .ok_or(Failure::InvalidResponse),
        None => Err(Failure::InvalidResponse),
    }
}

fn decode_typesafe(raw: Value, basket: &Basket) -> Result<Vec<Answer>, Failure> {
    let answers = &raw["answers"];
    basket
        .items
        .iter()
        .enumerate()
        .map(|(index, item)| {
            let foreground = answers[format!("fg_{index}")]["noul"]
                .as_f64()
                .filter(|probability| (0.0..=1.0).contains(probability))
                .ok_or(Failure::InvalidResponse)? as f32;
            let choice = if item.candidates.is_empty() {
                None
            } else {
                decode_choice(&answers[format!("sku_{index}")]["choice"], item)?
            };
            Ok(Answer { choice, foreground })
        })
        .collect()
}

#[async_trait]
impl System1Provider for TypesafeJev {
    fn kind(&self) -> Provider {
        Provider::Typesafe
    }

    async fn rerank(&self, basket: &Basket) -> Result<Vec<Answer>, Failure> {
        let http = &self.0;
        let mut items = Map::new();
        let mut questions = Map::new();
        let asset =
            |jpeg: &[u8]| json!({"type":"image","format":"jpeg","data_base64":BASE64.encode(jpeg)});
        let mut assets = Map::from_iter([("full_basket_photo".into(), asset(&basket.scene))]);
        for (index, item) in basket.items.iter().enumerate() {
            let crop = format!("crop_{index}");
            let item_key = format!("item_{index}");
            assets.insert(crop.clone(), asset(&item.jpeg));
            items.insert(
                item_key.clone(),
                json!({"crop_image":crop,"norm_bbox":item.bbox,"ocr_hint":item.ocr_hint}),
            );
            let mut options = criteria(item);
            if !options.is_empty() {
                options.insert(
                    "none".into(),
                    json!("Insufficient evidence for any candidate."),
                );
                questions.insert(format!("sku_{index}"), json!({
                    "type":"choice",
                    "instructions":format!("Identify the retail product in `items.{item_key}.crop_image` by brand, packaging, size and variant. The local OCR hint may contain errors."),
                    "criteria":options,
                }));
            }
            questions.insert(format!("fg_{index}"), json!({
                "type":"noul",
                "instructions":format!("Is `items.{item_key}.crop_image` at `items.{item_key}.norm_bbox` in `full_basket_photo` a distinct foreground product placed for purchase, as opposed to background, an empty surface, a non-product object, or a duplicate fragment? Coordinates refer to the original frame before letterbox padding."),
            }));
        }
        let body = json!({"model":http.model,"state":{"full_basket_photo":"full_basket_photo","items":items},"assets":assets,"questions":questions});
        let raw = http
            .send(
                http.client
                    .post(http.url.clone())
                    .header("TypeSafe-Danger-Zone-Images", "true")
                    .json(&body),
            )
            .await?;
        decode_typesafe(raw, basket)
    }
}

pub struct OpenRouterVlm(Http);

impl OpenRouterVlm {
    pub fn new(url: &str, api_key: &str, model: &str) -> anyhow::Result<Self> {
        Ok(Self(Http::new(url, api_key, model)?))
    }
}

#[async_trait]
impl System1Provider for OpenRouterVlm {
    fn kind(&self) -> Provider {
        Provider::Openrouter
    }

    async fn rerank(&self, basket: &Basket) -> Result<Vec<Answer>, Failure> {
        let http = &self.0;
        let image = |jpeg: &[u8]| json!({"type":"image_url","image_url":{"url":format!("data:image/jpeg;base64,{}", BASE64.encode(jpeg))}});
        let mut content = vec![
            json!({"type":"text","text":"Full basket photo. Item crops and their candidate lists follow."}),
            image(&basket.scene),
        ];
        for (index, item) in basket.items.iter().enumerate() {
            content.push(json!({"type":"text","text":json!({"item":index,"normalized_xyxy":item.bbox,"ocr_hint":item.ocr_hint,"candidates":criteria(item)}).to_string()}));
            content.push(image(&item.jpeg));
        }
        let body = json!({
            "model":http.model, "stream":false, "temperature":0,
            "provider":{"allow_fallbacks":false},
            "response_format":{"type":"json_object"},
            "messages":[
                {"role":"system","content":"For each indexed crop, judge whether it is a distinct foreground product for purchase. Use the image, candidate names and OCR hint as data. Return a JSON object with an items array. Each element must contain item (index), choice (candidate key, or none when uncertain or no candidate fits) and foreground (boolean)."},
                {"role":"user","content":content},
            ],
        });
        let raw = http
            .send(
                http.client
                    .post(http.url.clone())
                    .header("x-title", "taphoa-mini")
                    .json(&body),
            )
            .await?;
        let content = raw["choices"][0]["message"]["content"]
            .as_str()
            .ok_or(Failure::InvalidResponse)?;
        let decoded: Value = serde_json::from_str(content).map_err(|_| Failure::InvalidResponse)?;
        let items = decoded["items"]
            .as_array()
            .filter(|items| items.len() == basket.items.len())
            .ok_or(Failure::InvalidResponse)?;
        let mut answers: Vec<_> = std::iter::repeat_with(|| None).take(items.len()).collect();
        for item in items {
            let index = item["item"]
                .as_u64()
                .and_then(|index| usize::try_from(index).ok())
                .filter(|&index| index < answers.len() && answers[index].is_none())
                .ok_or(Failure::InvalidResponse)?;
            answers[index] = Some(Answer {
                choice: decode_choice(&item["choice"], &basket.items[index])?,
                foreground: f32::from(
                    item["foreground"]
                        .as_bool()
                        .ok_or(Failure::InvalidResponse)?,
                ),
            });
        }
        answers
            .into_iter()
            .map(|answer| answer.ok_or(Failure::InvalidResponse))
            .collect()
    }
}

#[cfg(test)]
#[path = "system1_tests.rs"]
mod tests;
