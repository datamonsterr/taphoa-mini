use std::path::{Path, PathBuf};
use taphoa_recognition::{
    Embedder, OnnxEmbedder, Segmenter,
    edge::{ModelCard, XyxyDetector},
};

fn fixture() -> PathBuf {
    Path::new(env!("CARGO_MANIFEST_DIR")).join("tests/fixtures")
}

#[test]
fn parses_card_and_rejects_substituted_artifact() {
    let dir = fixture();
    let card = ModelCard::load(&dir.join("edge-models.json"), &dir).unwrap();
    assert_eq!(card.detector.model.id, "fixture-detector@1");
    assert_eq!(card.detector.model.input_side, 8);
    assert_eq!(card.detector.model.fill(), [114; 3]);
    assert_eq!(card.embedder.model.fill(), [128; 3]);
    assert_eq!(card.embedder.output_dim, 1152);
    card.detector.model.verify().unwrap();
    card.embedder.model.verify().unwrap();
    let mut mismatched = card.embedder;
    mismatched.model.path = card.detector.model.path;
    assert!(
        mismatched
            .model
            .verify()
            .unwrap_err()
            .to_string()
            .contains("SHA-256 mismatch")
    );
}

#[test]
fn parser_rejects_invalid_shared_model_card_fields() {
    let dir = fixture();
    let valid: serde_json::Value =
        serde_json::from_slice(&std::fs::read(dir.join("edge-models.json")).unwrap()).unwrap();
    for (role, key, value) in [
        ("detector", "sha256", serde_json::json!("not-a-digest")),
        ("detector", "output_layout", serde_json::json!("raw_xywh")),
        ("detector", "conf", serde_json::json!(1.1)),
        ("detector", "max_detections", serde_json::json!(65)),
        ("embedder", "output_dim", serde_json::json!(16001)),
        ("embedder", "id", valid["detector"]["id"].clone()),
        ("embedder", "std", serde_json::json!([1, 1, 0])),
        ("embedder", "letterbox_fill", serde_json::json!([0, 256, 0])),
    ] {
        let mut card = valid.clone();
        card[role][key] = value;
        assert!(
            ModelCard::parse(&serde_json::to_vec(&card).unwrap(), &dir).is_err(),
            "accepted invalid {role}.{key}"
        );
    }
    let mut default_side = valid;
    default_side["detector"]
        .as_object_mut()
        .unwrap()
        .remove("input_side");
    let card = ModelCard::parse(&serde_json::to_vec(&default_side).unwrap(), &dir).unwrap();
    assert_eq!(card.detector.model.input_side, 640);
}

#[test]
#[ignore = "requires ONNX Runtime; set ORT_DYLIB_PATH"]
fn edge_onnx_detects_box_only_and_embeds_a_dynamic_batch() {
    if std::env::var_os("ORT_DYLIB_PATH").is_none() {
        eprintln!("SKIP edge ONNX fixtures: set ORT_DYLIB_PATH");
        return;
    }
    let dir = fixture();
    let card = ModelCard::load(&dir.join("edge-models.json"), &dir).unwrap();
    let detector = XyxyDetector::load(&card.detector, 1).unwrap();
    let embedder = OnnxEmbedder::load_edge(&card.embedder, 1).unwrap();
    let red = image::RgbImage::from_pixel(80, 40, image::Rgb([255, 0, 0]));
    let green = image::RgbImage::from_pixel(40, 80, image::Rgb([0, 255, 0]));
    let mut png = Vec::new();
    red.write_to(&mut std::io::Cursor::new(&mut png), image::ImageFormat::Png)
        .unwrap();
    let boxes = detector.segment_with_masks(&png, None).unwrap();
    assert_eq!(boxes.len(), 2);
    assert_eq!(boxes[0].0.bbox, [0., 0., 40., 40.]);
    assert_eq!(boxes[1].0.bbox, [40., 0., 40., 40.]);
    assert!(boxes.iter().all(|(_, mask)| mask.is_none()));

    let batch = embedder.embed_crops(&[red, green]).unwrap();
    assert_eq!(batch.len(), 2);
    assert_eq!(embedder.model(), "fixture-embedder@1");
    assert_eq!(batch[0].len(), 1152);
    for vector in &batch {
        assert!((vector.iter().map(|x| x * x).sum::<f32>() - 1.).abs() < 1e-4);
    }
    assert!(batch[0][0] > batch[0][1] && batch[1][1] > batch[1][0]);
}
