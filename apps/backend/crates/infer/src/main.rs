use anyhow::Context;
use std::{
    path::{Path, PathBuf},
    sync::Arc,
    time::Duration,
};
use taphoa_infer::{Models, RegisteredEmbedder, Service};
use taphoa_recognition::{
    DinoEmbedder, Embedder, ModelSpec, OnnxEmbedder, PointPrompt, PointSegmenter, SamOptions,
    SamSegmenter, Segmenter,
    edge::{ModelCard, artifact_sha256, ort_threads},
    ocr::{ReceiptOcr, VietOcr},
    provider::Provider,
};

#[tokio::main]
async fn main() -> anyhow::Result<()> {
    tracing_subscriber::fmt()
        .with_env_filter(tracing_subscriber::EnvFilter::from_default_env())
        .init();
    let token = std::env::var("INFERENCE_TOKEN")
        .map_err(|_| anyhow::anyhow!("INFERENCE_TOKEN is required (at least 32 characters)"))?;
    anyhow::ensure!(
        token.chars().count() >= 32,
        "INFERENCE_TOKEN must contain at least 32 characters"
    );
    let bind = std::env::var("INFERENCE_BIND").unwrap_or_else(|_| "127.0.0.1:8090".into());
    let limits = taphoa_infer::transport::Limits::from_env()?;
    let provider = Provider::from_env().map_err(anyhow::Error::msg)?;
    // Legacy and selected edge families are warmed before the listener binds.
    let models = tokio::task::spawn_blocking(load_and_warm).await??;
    let service = Service::new(models, &token, provider.name())?;
    let listener = tokio::net::TcpListener::bind(&bind).await?;
    tracing::info!(%bind,provider=provider.name(),"inference worker ready");
    let serving = taphoa_infer::transport::serve(
        listener,
        service.clone().router(),
        async {
            let mut term =
                tokio::signal::unix::signal(tokio::signal::unix::SignalKind::terminate())
                    .expect("SIGTERM handler");
            tokio::select! { _ = tokio::signal::ctrl_c() => {}, _ = term.recv() => {} }
        },
        limits,
    );
    let supervision = service.supervise();
    tokio::pin!(supervision);
    tokio::select! {
        result = &mut supervision => result,
        result = serving => {
            result?;
            service.stop_engine().await?;
            supervision.await
        }
    }
}
fn model_dir() -> PathBuf {
    PathBuf::from(std::env::var_os("MODEL_DIR").unwrap_or_else(|| "models".into()))
}

fn path(variable: &str, filename: &str) -> PathBuf {
    std::env::var_os(variable)
        .map(PathBuf::from)
        .unwrap_or_else(|| model_dir().join(filename))
}

fn family_exists(edge: bool, paths: &[&Path]) -> anyhow::Result<bool> {
    if !edge {
        return Ok(true);
    }
    for path in paths {
        if path.try_exists()? {
            return Ok(true);
        }
    }
    Ok(false)
}

fn load_and_warm() -> anyhow::Result<Models> {
    let card = std::env::var_os("EDGE_MODELS_CARD")
        .map(|path| {
            ModelCard::load(Path::new(&path), &model_dir()).context("load EDGE_MODELS_CARD")
        })
        .transpose()?;
    let edge = card.is_some();
    let enc = path("SAM_ENCODER_PATH", "mobile_sam_image_encoder.onnx");
    let dec = path("SAM_DECODER_PATH", "sam_mask_decoder_multi.onnx");
    let dino_path = path("DINO_MODEL_PATH", "dinov2_small.onnx");
    let siglip_path = path("SIGLIP2_MODEL_PATH", "siglip2.onnx");
    let sam_exists = family_exists(edge, &[&enc, &dec])?;
    let dino_exists = family_exists(edge, &[&dino_path])?;
    let segmenter = std::env::var("SEGMENTER")
        .unwrap_or_else(|_| if sam_exists { "sam" } else { "edge" }.into());
    let embedder = std::env::var("EMBEDDER")
        .unwrap_or_else(|_| if dino_exists { "dinov2" } else { "edge" }.into());
    anyhow::ensure!(
        matches!(segmenter.as_str(), "sam" | "edge"),
        "SEGMENTER must be sam or edge"
    );
    anyhow::ensure!(
        matches!(embedder.as_str(), "dinov2" | "siglip2" | "edge"),
        "EMBEDDER must be dinov2, siglip2 or edge"
    );
    anyhow::ensure!(
        (segmenter != "edge" && embedder != "edge") || edge,
        "edge models require EDGE_MODELS_CARD"
    );
    let idle = std::env::var("MODEL_IDLE_UNLOAD_SECS")
        .unwrap_or_else(|_| "900".into())
        .parse()
        .context("MODEL_IDLE_UNLOAD_SECS must be a nonnegative integer")?;

    let image = image::RgbImage::from_pixel(320, 240, image::Rgb([128, 128, 128]));
    let mut photo = Vec::new();
    image.write_to(
        &mut std::io::Cursor::new(&mut photo),
        image::ImageFormat::Png,
    )?;
    let mut models = Models::default();
    if sam_exists {
        let sam = Arc::new(SamSegmenter::load(&enc, &dec, SamOptions::from_env())?);
        if segmenter == "sam" {
            sam.segment(&photo)?;
            models.segmenter = Some(sam.clone());
        }
        let encoding = sam.encode(&photo)?;
        sam.decode_points(
            &encoding,
            &[PointPrompt {
                x: 160.,
                y: 120.,
                label: 1,
            }],
        )?;
        models.points = Some(sam);
    }
    if dino_exists && embedder != "edge" {
        let dino = Arc::new(DinoEmbedder::load(&dino_path, 4)?);
        register_embedder(
            &mut models,
            dino,
            &dino_path,
            "rgb-square-imagenet",
            &photo,
            embedder == "dinov2",
        )?;
    }
    if embedder == "siglip2" || (!edge && siglip_path.try_exists()?) {
        let siglip = Arc::new(OnnxEmbedder::load_with_spec(
            &siglip_path,
            4,
            ModelSpec::siglip2(),
        )?);
        register_embedder(
            &mut models,
            siglip,
            &siglip_path,
            "rgb-letterbox-mean-std-0.5",
            &photo,
            embedder == "siglip2",
        )?;
    }
    let ocr_det = path("OCR_DET_PATH", "ocr_det.onnx");
    let ocr_enc = path("OCR_ENCODER_PATH", "ocr_vietocr_encoder.onnx");
    let ocr_dec = path("OCR_DECODER_PATH", "ocr_vietocr_decoder.onnx");
    let ocr_vocab = path("OCR_VOCAB_PATH", "ocr_vietocr.json");
    if family_exists(edge, &[&ocr_det, &ocr_enc, &ocr_dec, &ocr_vocab])? {
        let ocr = Arc::new(VietOcr::load_paths(
            &ocr_det, &ocr_enc, &ocr_dec, &ocr_vocab, 4,
        )?);
        ocr.detector().detect(&photo)?;
        ocr.read_lines(&photo)?;
        ocr.warm_recognizer(&image)?;
        models.detector = Some(ocr.detector());
        models.ocr = Some(ocr);
    }
    if let Some(card) = card {
        models.register_edge(
            card,
            segmenter == "edge",
            embedder == "edge",
            Duration::from_secs(idle),
            ort_threads(std::env::var("EDGE_ORT_THREADS").ok().as_deref())?,
        )?;
        // Open the selected edge sessions now so "container awake" means "models ready".
        // They stay in the idle-unloading holders; a failure leaves them lazy.
        let started = std::time::Instant::now();
        let warmed = (|| -> anyhow::Result<()> {
            if segmenter == "edge" {
                let detector = models.segmenter.as_ref().context("edge detector")?;
                detector.segment(&photo)?;
            }
            if embedder == "edge" {
                let embedder = models.embedder.as_ref().context("edge embedder")?;
                embedder.embed(&photo)?;
            }
            Ok(())
        })();
        match warmed {
            Ok(()) => tracing::info!(
                warm_ms = started.elapsed().as_millis() as u64,
                "edge sessions warmed"
            ),
            Err(error) => tracing::warn!(%error, "edge warmup failed; sessions stay lazy"),
        }
    }
    Ok(models)
}

fn register_embedder(
    models: &mut Models,
    embedder: Arc<dyn Embedder>,
    path: &Path,
    preprocessing: &str,
    photo: &[u8],
    selected: bool,
) -> anyhow::Result<()> {
    let key = embedder.model().to_owned();
    let vector = embedder.embed(photo)?;
    anyhow::ensure!(
        vector.len() == embedder.dim() && vector.iter().all(|v| v.is_finite()),
        "invalid warmup embedding for {key}"
    );
    if selected {
        models.embedder = Some(embedder.clone());
    }
    models.embedders.insert(
        key,
        RegisteredEmbedder {
            embedder,
            checksum: artifact_sha256(path)?,
            preprocessing: preprocessing.into(),
        },
    );
    Ok(())
}
