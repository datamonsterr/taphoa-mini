use super::super::gallery_cache::CachedBundle;
use super::prototypes::Kind;
use image::{GrayImage, RgbImage};
use taphoa_recognition::crop;
use uuid::Uuid;

use super::*;

fn frame(primary: &[f32], partials: &[&[f32]]) -> FrameViews {
    FrameViews {
        primary: primary.to_vec(),
        partials: partials.iter().map(|vector| vector.to_vec()).collect(),
    }
}

fn close(actual: f32, expected: f32) {
    assert!((actual - expected).abs() < 1e-6, "{actual} != {expected}");
}

#[test]
fn duplicate_frames_share_one_vote_and_prototypes_have_distinct_groups() {
    let a = frame(&[1.0, 0.0, 0.0], &[&[0.0, 0.0, 1.0], &[0.0, 0.0, 1.0]]);
    let mut frames = (0..5)
        .map(|_| frame(&a.primary, &[&a.partials[0], &a.partials[1]]))
        .collect::<Vec<_>>();
    frames.push(frame(&[0.0, 1.0, 0.0], &[&[0.0, 0.0, -1.0]]));
    let fit = select_prototypes(frames).unwrap();
    assert_eq!(fit.groups, 2);
    assert_eq!(fit.vectors.len(), 5);
    assert_eq!(fit.vectors[0].kind, Kind::RealMedoid);
    assert_eq!(fit.vectors[1].kind, Kind::RealMedoid);
    assert_ne!(fit.vectors[0].source_group, fit.vectors[1].source_group);
    let centroid = &fit.vectors[2];
    assert_eq!(centroid.kind, Kind::Centroid);
    close(centroid.vector[0], std::f32::consts::FRAC_1_SQRT_2);
    close(centroid.vector[1], std::f32::consts::FRAC_1_SQRT_2);
    close(centroid.vector[2], 0.0);
    assert!(
        fit.vectors[3..]
            .iter()
            .all(|p| p.kind == Kind::PartialMedoid)
    );
    assert_ne!(fit.vectors[3].vector, fit.vectors[4].vector);
    assert!(fit.vectors.iter().all(|p| p.source_group >= 0));
}

#[test]
fn cosine_boundary_clusters_near_duplicates_and_caps_real_medoids() {
    let frames = vec![
        frame(&[1.0, 0.0], &[]),
        frame(&[0.9501, 0.31195], &[]),
        frame(&[0.9501, -0.31195], &[]),
    ];
    let fitting = select_prototypes(frames).unwrap();
    assert_eq!(fitting.groups, 1);
    assert_eq!(fitting.vectors.len(), 2);
    assert_eq!(fitting.vectors[0].kind, Kind::RealMedoid);
    assert_eq!(fitting.vectors[0].vector, [1.0, 0.0]);
    let separate = select_prototypes(vec![
        frame(&[1.0, 0.0], &[]),
        frame(&[0.9499, 0.31255], &[]),
    ])
    .unwrap();
    assert_eq!(separate.groups, 2);

    let frames = (0..15)
        .map(|i| {
            let mut vector = vec![0.0; 15];
            vector[i] = 1.0;
            let partial = vector.iter().map(|v| -v).collect::<Vec<_>>();
            frame(&vector, &[&partial])
        })
        .collect();
    let fit = select_prototypes(frames).unwrap();
    assert_eq!(fit.groups, 15);
    assert_eq!(fit.vectors.len(), 7);
    let kinds = fit.vectors.iter().map(|p| &p.kind).collect::<Vec<_>>();
    assert_eq!(kinds.iter().filter(|&&p| *p == Kind::RealMedoid).count(), 4);
    assert_eq!(kinds.iter().filter(|&&p| *p == Kind::Centroid).count(), 1);
    assert_eq!(
        kinds.iter().filter(|&&p| *p == Kind::PartialMedoid).count(),
        2
    );
}

#[test]
fn crops_mask_all_views_and_skip_degenerate_boxes() {
    let photo = RgbImage::from_fn(100, 80, |x, y| image::Rgb([x as u8, y as u8, 0]));
    let mask = GrayImage::from_fn(100, 80, |x, y| {
        image::Luma([if (25..75).contains(&x) && (20..60).contains(&y) {
            255
        } else {
            0
        }])
    });
    let views = view_crops(&photo, &mask, [25.0, 20.0, 50.0, 40.0]);
    assert_eq!(views.len(), 3);
    assert_eq!(views[0].dimensions(), (58, 48));
    assert_eq!(*views[0].get_pixel(0, 0), crop::CUTOUT_BACKGROUND);
    assert_eq!(*views[0].get_pixel(4, 4), image::Rgb([25, 20, 0]));
    assert!(views[1..].iter().all(|v| v.width() < views[0].width()));
    assert_ne!(views[1].get_pixel(0, 0), views[2].get_pixel(0, 0));
    for bbox in [
        [0.0, 0.0, 0.0, 50.0],
        [0.0, 0.0, 1.0, 50.0],
        [f32::NAN, 0.0, 50.0, 50.0],
    ] {
        assert!(view_crops(&photo, &mask, bbox).is_empty());
    }
}

#[test]
fn real_medoids_cover_isolated_groups_before_redundant_views() {
    let fit = select_prototypes(vec![
        frame(&[1.0, 0.0, 0.0, 0.0, 0.0], &[]),
        frame(&[0.94, 0.34117445, 0.0, 0.0, 0.0], &[]),
        frame(&[0.0, 0.0, 1.0, 0.0, 0.0], &[]),
        frame(&[0.0, 0.0, 0.0, 1.0, 0.0], &[]),
        frame(&[0.0, 0.0, 0.0, 0.0, 1.0], &[]),
    ])
    .unwrap();
    assert_eq!(fit.groups, 5);
    let kept = fit
        .vectors
        .iter()
        .filter(|p| p.kind == Kind::RealMedoid)
        .map(|p| p.source_group)
        .collect::<Vec<_>>();
    assert_eq!(kept, [0, 2, 3, 4]);
}

fn sku(id: u128, real: &[&[f32]], centroid: Option<&[f32]>) -> CachedBundle {
    CachedBundle {
        product_id: Uuid::from_u128(id),
        bundle_id: id as i64,
        accept_threshold: 0.8,
        suggest_only: false,
        real_medoids: real.iter().map(|v| v.to_vec()).collect(),
        centroid: centroid.map(<[f32]>::to_vec),
        partial_medoids: vec![],
        margin_prototype: None,
    }
}

#[test]
fn calibration_uses_hard_negatives_and_exact_shrinkage_and_cap() {
    let fitted = select_prototypes(vec![
        frame(&[1.0, 0.0, 0.0], &[]),
        frame(&[0.0, 1.0, 0.0], &[]),
    ])
    .unwrap();
    let impostor = [1.0, 0.0, 0.0];
    let negatives = [sku(1, &[&impostor, &impostor], Some(&impostor))];
    let c = calibrate(&fitted, &negatives, Uuid::nil(), 0.80);
    assert_eq!(c.probe_count, 1);
    close(c.impostor_p95.unwrap(), 0.941_421_4);
    close(c.accept_threshold, 0.8146747);
    close(
        calibrate(&fitted, &negatives, Uuid::nil(), 0.50).accept_threshold,
        0.53,
    );
    close(
        calibrate(&fitted, &negatives, Uuid::nil(), 0.99).accept_threshold,
        0.99,
    );

    let probe = [0.35355338, 0.35355338, 0.8660254];
    let opposite = -std::f32::consts::FRAC_1_SQRT_2;
    let far = sku(11, &[&impostor], Some(&[opposite, opposite, 0.0]));
    let mut ranked = vec![far, sku(10, &[&impostor], Some(&impostor))];
    for id in 1..=5 {
        ranked.push(sku(id, &[&probe], Some(&probe)));
    }
    ranked.push(sku(1, &[&probe], Some(&probe)));
    let c = calibrate(&fitted, &ranked, Uuid::from_u128(10), 0.8);
    assert_eq!(c.probe_count, 5);
    close(c.impostor_p95.unwrap(), 0.3828427);
    close(c.accept_threshold, 0.8);
}

#[test]
fn old_sku_replay_gates_ties_and_thin_support() {
    let x = [1.0, 0.0, 0.0];
    let y = [0.0, 1.0, 0.0];
    let z = [0.0, 0.0, 1.0];
    let well_supported = select_prototypes(vec![frame(&x, &[]), frame(&y, &[])]).unwrap();
    assert!(
        !calibrate(
            &well_supported,
            &[sku(1, &[&z], Some(&z))],
            Uuid::nil(),
            0.8
        )
        .suggest_only
    );
    let stolen = sku(1, &[&x], Some(&y));
    assert!(calibrate(&well_supported, &[stolen], Uuid::nil(), 0.8).suggest_only);
    let thin = select_prototypes(vec![frame(&x, &[]), frame(&x, &[])]).unwrap();
    assert!(calibrate(&thin, &[], Uuid::nil(), 0.8).suggest_only);

    let centroid = [
        std::f32::consts::FRAC_1_SQRT_2,
        std::f32::consts::FRAC_1_SQRT_2,
        0.0,
    ];
    let tied = sku(2, &[&x, &y], Some(&centroid));
    assert!(calibrate(&well_supported, &[tied], Uuid::nil(), 0.8).suggest_only);
}

#[test]
fn calibration_caps_independent_probes_at_four() {
    let x = [1.0, 0.0, 0.0];
    let y = [0.0, 1.0, 0.0];
    let z = [0.0, 0.0, 1.0];
    let fitted = select_prototypes(vec![frame(&x, &[]), frame(&y, &[])]).unwrap();
    let old = sku(1, &[&z, &y, &x, &[-1.0, 0.0, 0.0]], Some(&[0.0, -1.0, 0.0]));
    assert_eq!(calibrate(&fitted, &[old], Uuid::nil(), 0.8).probe_count, 4);
}
#[test]
fn impostor_percentile_uses_all_twenty_independent_probes() {
    let axis = |i: usize| {
        let mut vector = vec![0.0; 22];
        vector[i] = 1.0;
        vector
    };
    let fitted = select_prototypes(vec![frame(&axis(0), &[]), frame(&axis(1), &[])]).unwrap();
    let negatives = (0..5)
        .map(|i| {
            let probes = (i * 4 + 2..i * 4 + 6)
                .map(|j| {
                    if j == 21 {
                        axis(0)
                    } else if j == 20 {
                        let mut probe = axis(1);
                        probe[1] = 0.9;
                        probe[20] = 0.4358899;
                        probe
                    } else {
                        axis(j)
                    }
                })
                .collect::<Vec<_>>();
            sku(
                i as u128 + 1,
                &probes.iter().map(Vec::as_slice).collect::<Vec<_>>(),
                None,
            )
        })
        .collect::<Vec<_>>();
    let c = calibrate(&fitted, &negatives, Uuid::nil(), 0.8);
    assert_eq!(c.probe_count, 20);
    close(c.impostor_p95.unwrap(), 0.8472792);
}
