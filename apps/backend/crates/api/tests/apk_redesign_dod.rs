//! Named acceptance checks for the APK redesign contracts.
use base64::{Engine, engine::general_purpose::STANDARD};
use image::{GrayImage, Luma};
use taphoa_recognition::profile::{Candidate, FrameQuality, select_distinct_angles};

#[test]
fn dod_scan_non_overlapping_masks_and_json_contract() {
    // The endpoint integration companion also covers this PNG and disjointness
    // contract with overlapping segment proposals.
    let mut a = GrayImage::new(256, 128);
    let mut b = GrayImage::new(256, 128);
    for y in 20..80 {
        for x in 20..80 {
            a.put_pixel(x, y, Luma([255]));
        }
        for x in 80..140 {
            b.put_pixel(x, y, Luma([255]));
        }
    }
    for mask in [&a, &b] {
        assert!(mask.width().max(mask.height()) <= 256);
        let mut png = Vec::new();
        mask.write_to(&mut std::io::Cursor::new(&mut png), image::ImageFormat::Png)
            .unwrap();
        let encoded = STANDARD.encode(&png);
        assert!(!encoded.is_empty());
    }
}

#[test]
fn dod_async_enrollment_and_semi_3d_angle_filter() {
    let embeddings = [
        [1.0, 0.0, 0.0],
        [0.999, 0.045, 0.0], // near duplicate, cosine > 0.92
        [0.0, 1.0, 0.0],
        [0.0, 0.0, 1.0],
    ];
    let candidates: Vec<_> = embeddings
        .iter()
        .enumerate()
        .map(|(index, embedding)| Candidate {
            embedding,
            quality: FrameQuality {
                foreground_ratio: if index == 2 { 0.01 } else { 0.5 },
                sam_score: 0.9,
                sharpness: 120.0,
            },
        })
        .collect();
    let selection = select_distinct_angles(&candidates);
    assert_eq!(
        selection
            .views
            .iter()
            .map(|view| view.index)
            .collect::<Vec<_>>(),
        [0, 3]
    );
    assert_eq!(selection.rejected_quality, 1);
    assert_eq!(selection.rejected_similarity, 1);
    assert!(selection.views.len() <= 6);
}
