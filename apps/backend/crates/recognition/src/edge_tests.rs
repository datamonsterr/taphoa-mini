use super::*;

#[test]
fn letterbox_rounds_ties_even_and_unprojects_at_the_original_scale() {
    let image = image::RgbImage::from_pixel(80, 45, image::Rgb([255; 3]));
    let geometry = Letterbox::new(&image, 8);
    assert_eq!(geometry.resized, [8, 4]);
    assert_eq!(geometry.unproject([0., 2., 8., 6.]), [0., 0., 80., 40.]);
    let mut values = vec![0.; 3 * 64];
    crate::crop::normalize_letterbox(
        &geometry.resize(&image, image::imageops::FilterType::Triangle),
        &mut values,
        8,
        [0.; 3],
        [1.; 3],
        [114; 3],
    );
    assert_eq!(values[0], 114. / 255.);
    assert_eq!(values[16], 1.);
}

#[test]
fn decode_validates_shape_confidence_and_class_agnostic_nms() {
    let image = image::RgbImage::new(80, 40);
    let geometry = Letterbox::new(&image, 8);
    let rows = [
        [0., 2., 4., 6., 0.9, 0.],
        [0., 2., 4., 6., 0.8, 1.],
        [4., 2., 9., 6., 0.5, 0.],
        [4., 2., 9., 6., 0.49, 0.],
        [0., 0., 3., 1., 0.99, 0.],
        [f32::NAN, 2., 4., 6., 0.99, 0.],
        [0., 2., 1., 6., 0.99, 0.],
        [0.; 6],
    ];
    let data = rows.as_flattened();
    let params = Postprocess {
        layout: OutputLayout::XyxyScoreCls,
        conf: 0.5,
        nms_iou: 0.3,
        max_detections: 2,
        min_box_side: 12,
    };
    let boxes = decode(&[1, 8, 6], data, &params, geometry).unwrap();
    assert_eq!(boxes.len(), 2);
    assert_eq!(boxes[0].bbox, [0., 0., 40., 40.]);
    assert_eq!(boxes[1].bbox, [40., 0., 40., 40.]);
    assert!(decode(&[1, 6, 5], data, &params, geometry).is_err());
    let short = Postprocess {
        layout: OutputLayout::XyxyScore,
        max_detections: 1,
        ..params
    };
    assert_eq!(
        decode(
            &[1, 2, 5],
            &[0., 2., 4., 6., 0.7, 4., 2., 8., 6., 0.8],
            &short,
            geometry
        )
        .unwrap()[0]
            .bbox[0],
        40.
    );
}

#[test]
fn decode_rejects_out_of_range_scores() {
    let geometry = Letterbox::new(&RgbImage::new(8, 8), 8);
    let params = Postprocess {
        layout: OutputLayout::XyxyScore,
        conf: 0.5,
        nms_iou: 0.3,
        max_detections: 2,
        min_box_side: 0,
    };
    for score in [-0.01, 1.01, f32::NAN] {
        let error = decode(&[1, 1, 5], &[0., 0., 4., 4., score], &params, geometry).unwrap_err();
        assert!(error.to_string().contains("score"), "{error}");
    }
}

#[test]
fn verification_caches_digest_until_file_metadata_changes() {
    let path =
        std::env::temp_dir().join(format!("taphoa-edge-verification-{}", std::process::id()));
    let fixture = Path::new(env!("CARGO_MANIFEST_DIR")).join("tests/fixtures");
    let mut artifact = ModelCard::load(&fixture.join("edge-models.json"), &fixture)
        .unwrap()
        .detector
        .model;
    artifact.path = path.clone();
    std::fs::write(&path, b"good").unwrap();
    artifact.sha256 = artifact_sha256(&path).unwrap();
    artifact.verify().unwrap();
    let file = std::fs::OpenOptions::new().write(true).open(&path).unwrap();
    let modified = file.metadata().unwrap().modified().unwrap();
    std::fs::write(&path, b"bad!").unwrap();
    file.set_modified(modified).unwrap();
    let cached = artifact.verify();
    std::fs::write(&path, b"invalid").unwrap();
    let invalidated = artifact.verify();
    std::fs::remove_file(path).unwrap();
    assert!(cached.is_ok());
    assert!(invalidated.unwrap_err().to_string().contains("SHA-256"));
}
