use super::*;

#[test]
fn letterbox_fill_and_round_trip_match_the_resized_pixels() {
    let image = image::RgbImage::from_pixel(80, 41, image::Rgb([255; 3]));
    let geometry = Letterbox::new(&image, 8);
    assert_eq!(geometry.unproject([0., 2., 8., 6.]), [0., 0., 80., 41.]);
    let mut values = vec![0.; 3 * 64];
    crate::crop::normalize_letterbox(
        &image,
        &mut values,
        8,
        [0.; 3],
        [1.; 3],
        [114; 3],
        image::imageops::FilterType::Triangle,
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
    ];
    let data = rows.as_flattened();
    let params = Postprocess {
        layout: OutputLayout::XyxyScoreCls,
        conf: 0.5,
        nms_iou: 0.3,
        max_detections: 2,
    };
    let boxes = decode(&[1, 6, 6], data, &params, geometry).unwrap();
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
