use anyhow::Context;
use sha2::{Digest, Sha256};
use std::{
    collections::HashMap,
    fmt::Write,
    fs::File,
    io::{BufRead, BufReader},
    path::{Path, PathBuf},
    sync::Arc,
};
use taphoa_infer::{Models, RegisteredEmbedder, Service};
use taphoa_recognition::{
    DinoEmbedder, Embedder, ModelSpec, OnnxEmbedder, PointPrompt, PointSegmenter, SamOptions,
    SamSegmenter, Segmenter,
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
    // No socket/readiness until sessions and all inference paths have been warmed.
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
fn path(variable: &str, filename: &str) -> PathBuf {
    std::env::var_os(variable)
        .map(PathBuf::from)
        .unwrap_or_else(|| {
            PathBuf::from(std::env::var_os("MODEL_DIR").unwrap_or_else(|| "models".into()))
                .join(filename)
        })
}
fn load_and_warm() -> anyhow::Result<Models> {
    let sam = Arc::new(SamSegmenter::load(
        &path("SAM_ENCODER_PATH", "mobile_sam_image_encoder.onnx"),
        &path("SAM_DECODER_PATH", "sam_mask_decoder_multi.onnx"),
        SamOptions::from_env(),
    )?);
    let dino_path = path("DINO_MODEL_PATH", "dinov2_small.onnx");
    let dino = Arc::new(DinoEmbedder::load(&dino_path, 4)?);
    let ocr = Arc::new(VietOcr::load_paths(
        &path("OCR_DET_PATH", "ocr_det.onnx"),
        &path("OCR_ENCODER_PATH", "ocr_vietocr_encoder.onnx"),
        &path("OCR_DECODER_PATH", "ocr_vietocr_decoder.onnx"),
        &path("OCR_VOCAB_PATH", "ocr_vietocr.json"),
        4,
    )?);
    // Uniform small photo exercises encoder, decoder, embedding and detector.
    let image = image::RgbImage::from_pixel(320, 240, image::Rgb([128, 128, 128]));
    let mut photo = Vec::new();
    image.write_to(
        &mut std::io::Cursor::new(&mut photo),
        image::ImageFormat::Png,
    )?;
    sam.segment(&photo)?;
    let encoding = sam.encode(&photo)?;
    sam.decode_points(
        &encoding,
        &[PointPrompt {
            x: 160.,
            y: 120.,
            label: 1,
        }],
    )?;
    let mut embedders = HashMap::new();
    let (key, registered) =
        register_embedder(dino.clone(), &dino_path, "rgb-square-imagenet", &photo)?;
    embedders.insert(key, registered);
    let siglip_path = path("SIGLIP2_MODEL_PATH", "siglip2.onnx");
    if siglip_path.try_exists()? {
        let siglip = Arc::new(OnnxEmbedder::load_with_spec(
            &siglip_path,
            4,
            ModelSpec::siglip2(),
        )?);
        let (key, registered) =
            register_embedder(siglip, &siglip_path, "rgb-letterbox-mean-std-0.5", &photo)?;
        embedders.insert(key, registered);
    }
    ocr.detector().detect(&photo)?;
    ocr.read_lines(&photo)?;
    // A blank detector can yield no lines. Explicitly exercise the recognizer too.
    ocr.warm_recognizer(&image)?;
    Ok(Models {
        segmenter: sam.clone(),
        points: sam,
        embedder: dino,
        embedders,
        detector: ocr.detector(),
        ocr,
    })
}

fn register_embedder(
    embedder: Arc<dyn Embedder>,
    path: &Path,
    preprocessing: &str,
    photo: &[u8],
) -> anyhow::Result<(String, RegisteredEmbedder)> {
    let key = embedder.model().to_owned();
    let vector = embedder.embed(photo)?;
    anyhow::ensure!(
        vector.len() == embedder.dim() && vector.iter().all(|v| v.is_finite()),
        "invalid warmup embedding for {key}"
    );
    let file =
        File::open(path).with_context(|| format!("open model artifact {}", path.display()))?;
    let mut reader = BufReader::new(file);
    let mut hash = Sha256::new();
    loop {
        let bytes = reader.fill_buf()?;
        if bytes.is_empty() {
            break;
        }
        hash.update(bytes);
        let len = bytes.len();
        reader.consume(len);
    }
    let mut checksum = String::with_capacity(64);
    for byte in hash.finalize() {
        write!(checksum, "{byte:02x}").expect("write to String");
    }
    Ok((
        key,
        RegisteredEmbedder {
            embedder,
            checksum,
            preprocessing: preprocessing.into(),
        },
    ))
}
