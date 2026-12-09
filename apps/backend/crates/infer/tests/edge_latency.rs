//! Local CPU diagnostic for the edge-v1 pair. Set `EDGE_MODELS_CARD`, `MODEL_DIR`
//! (if weights are outside the card directory), `ORT_DYLIB_PATH`, and
//! `EDGE_LATENCY_SCENE` (Gallery v2 `multiclass/images/test/vn_test_0015.jpg`).
//! From `apps/backend`, run:
//! `cargo test --locked --release -p taphoa-infer --test edge_latency -- --ignored --nocapture`

use std::{env, fs, path::PathBuf, time::Instant};

use anyhow::{Context, Result, ensure};
use taphoa_recognition::{
    Embedder, OnnxEmbedder, Segmenter,
    crop::{crop_with_padding, decode_limited},
    edge::{ModelCard, XyxyDetector, ort_threads},
    ort_spinning,
    provider::Provider,
};

#[test]
#[ignore = "release-only latency diagnostic requiring edge-v1 ONNX models and a Gallery v2 image"]
fn edge_cpu_basket_latency() -> Result<()> {
    const CROPS: usize = 5;
    const WARMUPS: usize = 3;
    const RUNS: usize = 10;

    // Workspace integration jobs also select ignored tests.
    let Some(scene) = env::var_os("EDGE_LATENCY_SCENE").map(PathBuf::from) else {
        eprintln!("SKIP edge latency: set EDGE_LATENCY_SCENE");
        return Ok(());
    };
    ensure!(!cfg!(debug_assertions), "run the diagnostic with --release");
    ensure!(
        Provider::from_env().map_err(anyhow::Error::msg)? == Provider::Cpu,
        "set INFERENCE_PROVIDER=cpu"
    );
    let runtime = env::var_os("ORT_DYLIB_PATH").context("set ORT_DYLIB_PATH")?;
    let card_path = PathBuf::from(env::var_os("EDGE_MODELS_CARD").context("set EDGE_MODELS_CARD")?);
    let model_dir = env::var_os("MODEL_DIR")
        .map_or_else(|| card_path.parent().unwrap().to_owned(), PathBuf::from);
    let bytes = fs::read(&scene).with_context(|| format!("read {}", scene.display()))?;
    let image = decode_limited(&bytes)
        .map_err(anyhow::Error::msg)?
        .into_rgb8();
    let threads = ort_threads(env::var("EDGE_ORT_THREADS").ok().as_deref())?;
    let card = ModelCard::load(&card_path, &model_dir)?;
    let detector = XyxyDetector::load(&card.detector, threads)?;
    let embedder = OnnxEmbedder::load_edge(&card.embedder, threads)?;
    eprintln!(
        "scene={} detector_sha256={} embedder_sha256={} ort={runtime:?} threads={threads} spinning={} crops={CROPS} warmups={WARMUPS} runs={RUNS}",
        scene.display(),
        card.detector.model.sha256,
        card.embedder.model.sha256,
        ort_spinning()
    );

    let basket = || -> Result<[f64; 3]> {
        let started = Instant::now();
        let segments = detector.segment(&bytes)?;
        let detected = Instant::now();
        ensure!(
            segments.len() == CROPS,
            "expected five detector boxes, got {}",
            segments.len()
        );
        let crops = segments
            .iter()
            .map(|segment| crop_with_padding(&image, segment.bbox, 0.0).context("empty crop"))
            .collect::<Result<Vec<_>>>()?;
        let embeddings = embedder.embed_crops(&crops)?;
        let finished = Instant::now();
        assert_eq!(embeddings.len(), CROPS);
        Ok([
            (detected - started).as_secs_f64() * 1000.,
            (finished - detected).as_secs_f64() * 1000.,
            (finished - started).as_secs_f64() * 1000.,
        ])
    };
    for _ in 0..WARMUPS {
        basket()?;
    }
    let mut samples = [[0.0; 3]; RUNS];
    for sample in &mut samples {
        *sample = basket()?;
    }
    for (index, name) in ["segment", "crop_and_embed", "basket"]
        .into_iter()
        .enumerate()
    {
        let mut times = samples.map(|sample| sample[index]);
        times.sort_by(f64::total_cmp);
        let median = (times[RUNS / 2 - 1] + times[RUNS / 2]) / 2.;
        let p95_index = (RUNS - 1) as f64 * 0.95;
        let p95 = times[p95_index.floor() as usize] * (1.0 - p95_index.fract())
            + times[p95_index.ceil() as usize] * p95_index.fract();
        eprintln!(
            "{name}_ms min={:.1} p50={median:.1} p95={p95:.1} max={:.1}",
            times[0],
            times[RUNS - 1]
        );
    }
    Ok(())
}
