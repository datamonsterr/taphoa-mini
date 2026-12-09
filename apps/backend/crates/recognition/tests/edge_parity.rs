use serde::Deserialize;
use std::path::{Path, PathBuf};
use taphoa_recognition::{
    Embedder, OnnxEmbedder, Segmenter, bbox_iou,
    edge::{ModelCard, XyxyDetector, artifact_sha256},
};

const MIN_COSINE: f64 = 0.999;
const MIN_IOU: f32 = 0.99;

#[derive(Deserialize)]
struct Parity {
    card_sha256: String,
    crops: Vec<Crop>,
    scenes: Vec<Scene>,
}

#[derive(Deserialize)]
struct Crop {
    image: PathBuf,
    embedding: Vec<f32>,
}

#[derive(Deserialize)]
struct Scene {
    image: PathBuf,
    boxes: Vec<[f32; 4]>,
}

#[test]
#[ignore = "requires EDGE_MODELS_CARD, Python parity fixture and ONNX Runtime"]
fn edge_matches_python_reference() {
    let Some(card_path) = std::env::var_os("EDGE_MODELS_CARD").map(PathBuf::from) else {
        eprintln!("SKIP edge parity: set EDGE_MODELS_CARD");
        return;
    };
    let fixture_path = std::env::var_os("EDGE_PARITY_FIXTURE").map_or_else(
        || Path::new(env!("CARGO_MANIFEST_DIR")).join("../../../../ml/edge/fixtures/parity.json"),
        PathBuf::from,
    );
    let fixture_root = fixture_path.parent().unwrap();
    let model_dir = std::env::var_os("MODEL_DIR")
        .map_or_else(|| card_path.parent().unwrap().to_owned(), PathBuf::from);
    let parity: Parity =
        serde_json::from_slice(&std::fs::read(&fixture_path).expect("read Python parity fixture"))
            .expect("parse Python parity fixture");
    assert_eq!(
        artifact_sha256(&card_path).unwrap(),
        parity.card_sha256,
        "parity fixture was generated for a different card"
    );
    assert!(!parity.crops.is_empty(), "parity fixture has no crops");
    assert!(
        parity.scenes.iter().any(|scene| !scene.boxes.is_empty()),
        "parity fixture has no detector boxes"
    );

    let card = ModelCard::load(&card_path, &model_dir).unwrap();
    let embedder = OnnxEmbedder::load_edge(&card.embedder, 4).unwrap();
    let crops: Vec<_> = parity
        .crops
        .iter()
        .map(|crop| {
            image::open(fixture_root.join(&crop.image))
                .unwrap()
                .to_rgb8()
        })
        .collect();
    let embeddings = embedder.embed_crops(&crops).unwrap();
    assert_eq!(embeddings.len(), parity.crops.len());
    let mut min_cosine = 1.0_f64;
    for (actual, reference) in embeddings.iter().zip(&parity.crops) {
        assert_eq!(actual.len(), card.embedder.output_dim);
        assert_eq!(actual.len(), reference.embedding.len());
        let similarity = cosine(actual, &reference.embedding);
        min_cosine = min_cosine.min(similarity);
        assert!(
            similarity >= MIN_COSINE,
            "embedding cosine {similarity:.6} < {MIN_COSINE} for {}",
            reference.image.display()
        );
    }
    eprintln!("{} embeddings: minimum cosine {min_cosine:.9}", crops.len());
    drop(embedder);

    let detector = XyxyDetector::load(&card.detector, 4).unwrap();
    let mut min_iou = 1.0_f32;
    let mut box_count = 0;
    for scene in parity.scenes {
        let bytes = std::fs::read(fixture_root.join(&scene.image)).unwrap();
        let actual = detector.segment(&bytes).unwrap();
        assert_eq!(
            actual.len(),
            scene.boxes.len(),
            "different box count for {}",
            scene.image.display()
        );
        let mut matched = vec![None; scene.boxes.len()];
        let edges: Vec<Vec<usize>> = actual
            .iter()
            .map(|segment| {
                scene
                    .boxes
                    .iter()
                    .enumerate()
                    .filter_map(|(index, &bbox)| {
                        (bbox_iou(segment.bbox, bbox) >= MIN_IOU).then_some(index)
                    })
                    .collect()
            })
            .collect();
        for index in 0..actual.len() {
            assert!(
                match_box(index, &edges, &mut matched, &mut vec![false; edges.len()]),
                "no 1:1 box match at IoU {MIN_IOU} for {}: Rust {actual:?}, Python {:?}",
                scene.image.display(),
                scene.boxes
            );
        }
        for (bbox, index) in scene.boxes.into_iter().zip(matched) {
            min_iou = min_iou.min(bbox_iou(actual[index.unwrap()].bbox, bbox));
            box_count += 1;
        }
    }
    eprintln!("{box_count} detector boxes: minimum IoU {min_iou:.9}");
}

fn cosine(actual: &[f32], expected: &[f32]) -> f64 {
    let (dot, actual_sq, expected_sq) = actual.iter().zip(expected).fold(
        (0.0, 0.0, 0.0),
        |(dot, actual_sq, expected_sq), (&a, &b)| {
            let (a, b) = (f64::from(a), f64::from(b));
            (dot + a * b, actual_sq + a * a, expected_sq + b * b)
        },
    );
    dot / (actual_sq * expected_sq).sqrt()
}

// Reassign an earlier box when necessary to find a complete one-to-one match.
fn match_box(
    actual: usize,
    edges: &[Vec<usize>],
    matched: &mut [Option<usize>],
    visited: &mut [bool],
) -> bool {
    for &reference in &edges[actual] {
        if std::mem::replace(&mut visited[reference], true) {
            continue;
        }
        if matched[reference].is_none_or(|previous| match_box(previous, edges, matched, visited)) {
            matched[reference] = Some(actual);
            return true;
        }
    }
    false
}
