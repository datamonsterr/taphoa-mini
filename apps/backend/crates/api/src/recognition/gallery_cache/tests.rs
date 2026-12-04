use super::*;

fn gallery(store_id: Uuid, model_key: &str, epoch: i64, byte_size: usize) -> Arc<StoreGallery> {
    Arc::new(StoreGallery {
        store_id,
        model_key: model_key.into(),
        epoch,
        dim: 2,
        bundles: Vec::new(),
        byte_size,
    })
}

#[test]
fn evicts_least_recently_used_within_the_byte_budget() {
    let cache = GalleryCache::new(10);
    let first = Uuid::new_v4();
    let second = Uuid::new_v4();
    cache.insert(gallery(first, "old", 1, 4));
    cache.insert(gallery(second, "old", 1, 4));
    assert!(cache.get(first, "old", 1).is_some());
    cache.insert(gallery(first, "new", 1, 4));
    assert!(cache.get(second, "old", 1).is_none());
    assert!(cache.get(first, "old", 1).is_some());
    assert!(cache.get(first, "new", 1).is_some());
    cache.insert(gallery(first, "new", 2, 11));
    assert!(cache.get(first, "new", 2).is_none());
    assert!(cache.get(first, "new", 1).is_some());
    cache.insert(gallery(first, "new", 2, 10));
    assert!(cache.get(first, "old", 1).is_none());
    assert!(cache.get(first, "new", 1).is_none());
    assert!(cache.get(first, "new", 2).is_some());
}

#[test]
fn scores_best_real_and_centroid_with_a_bounded_conditional_partial_boost() {
    let mut gallery = gallery(Uuid::new_v4(), "model", 1, 100);
    let a = Uuid::from_u128(1);
    let b = Uuid::from_u128(2);
    let c = Uuid::from_u128(3);
    let d = Uuid::from_u128(4);
    let mixed = |product_id, bundle_id| CachedBundle {
        product_id,
        bundle_id,
        accept_threshold: 0.85,
        suggest_only: false,
        real_medoids: vec![vec![0.0, 1.0], vec![0.8, 0.6]],
        centroid: Some(vec![0.6, 0.8]),
        partial_medoids: vec![vec![1.0, 0.0]],
        margin_prototype: None,
    };
    let bundles = &mut Arc::get_mut(&mut gallery).unwrap().bundles;
    bundles.push(mixed(b, 2));
    bundles.push(mixed(a, 1));
    bundles.push(CachedBundle {
        product_id: c,
        bundle_id: 3,
        real_medoids: vec![vec![0.44, (1.0_f32 - 0.44_f32.powi(2)).sqrt()]],
        centroid: None,
        ..mixed(c, 3)
    });
    bundles.push(CachedBundle {
        product_id: d,
        bundle_id: 4,
        real_medoids: Vec::new(),
        centroid: Some(vec![0.6, 0.8]),
        suggest_only: true,
        ..mixed(d, 4)
    });
    let q = &[1.0, 0.0];
    let hits = gallery.score_batch(&[q, q], &[false, true], 4, None);
    let close = |actual: f32, expected: f32| assert!((actual - expected).abs() < 1e-6);
    assert_eq!(
        hits[0].iter().map(|hit| hit.product_id).collect::<Vec<_>>(),
        [a, b, d, c]
    );
    assert_eq!(hits[0][0].bundle_id, 1);
    close(hits[0][0].accept_threshold, 0.85);
    close(hits[0][0].similarity, 0.76);
    close(hits[1][0].similarity, 0.79);
    assert!(hits[1][0].similarity - hits[0][0].similarity <= 0.030001);
    close(hits[1][2].similarity, 0.6);
    assert!(hits[1][2].suggest_only);
    close(hits[1][3].similarity, 0.44);
    let active = HashSet::from([b, d]);
    let included = gallery.score_batch(&[q], &[true], 1, Some(&active));
    assert_eq!(
        included[0]
            .iter()
            .map(|hit| hit.product_id)
            .collect::<Vec<_>>(),
        [b]
    );
}

fn unit_vec(x: f32) -> Vec<f32> {
    vec![x, (1.0_f32 - x * x).sqrt()]
}

fn bundle_with(
    product_id: Uuid,
    bundle_id: i64,
    real_medoids: Vec<Vec<f32>>,
    centroid: Option<Vec<f32>>,
    partial_medoids: Vec<Vec<f32>>,
) -> CachedBundle {
    CachedBundle {
        product_id,
        bundle_id,
        accept_threshold: 0.85,
        suggest_only: false,
        real_medoids,
        centroid,
        partial_medoids,
        margin_prototype: None,
    }
}

#[test]
fn margin_prototype_can_raise_its_sku_score_without_changing_others() {
    let a = Uuid::from_u128(1);
    let b = Uuid::from_u128(2);
    let mut gallery = gallery(Uuid::new_v4(), "model", 1, 100);
    let bundles = &mut Arc::get_mut(&mut gallery).unwrap().bundles;
    bundles.push(bundle_with(a, 1, vec![unit_vec(0.7)], None, vec![]));
    bundles[0].margin_prototype = Some(unit_vec(0.9));
    bundles.push(bundle_with(b, 2, vec![unit_vec(0.8)], None, vec![]));
    let hits = gallery.score_batch(&[&[1.0, 0.0]], &[false], 2, None);
    assert_eq!(hits[0][0].product_id, a);
    assert_eq!(hits[0][0].similarity, 0.9);
    assert_eq!(hits[0][1].product_id, b);
    assert_eq!(hits[0][1].similarity, 0.8);
}

#[test]
fn score_batch_uses_model_default_floor_and_rejects_unsafe_0_45_floor() {
    let q = &[1.0, 0.0];
    let p_050 = Uuid::from_u128(10);
    let p_060 = Uuid::from_u128(11);
    let p_076 = Uuid::from_u128(12);
    let p_080 = Uuid::from_u128(13);

    let make_gallery = |model_key: &str| {
        let mut g = gallery(Uuid::new_v4(), model_key, 1, 100);
        let bundles = &mut Arc::get_mut(&mut g).unwrap().bundles;
        bundles.push(bundle_with(
            p_050,
            1,
            vec![unit_vec(0.50)],
            None,
            vec![vec![1.0, 0.0]],
        ));
        bundles.push(bundle_with(
            p_060,
            2,
            vec![unit_vec(0.60)],
            None,
            vec![vec![1.0, 0.0]],
        ));
        bundles.push(bundle_with(
            p_076,
            3,
            vec![unit_vec(0.76)],
            None,
            vec![vec![1.0, 0.0]],
        ));
        bundles.push(bundle_with(
            p_080,
            4,
            vec![unit_vec(0.80)],
            None,
            vec![vec![1.0, 0.0]],
        ));
        g
    };

    let close = |actual: f32, expected: f32| {
        assert!(
            (actual - expected).abs() < 1e-5,
            "expected {expected}, got {actual}"
        );
    };

    for model_key in [
        "dinov2",
        "dinov2-vits14-onnx@1/112",
        "mock-sha256-384",
        "unknown-test",
    ] {
        let hits = make_gallery(model_key).score_batch(&[q], &[true], 4, None);
        let by_id = |id| {
            hits[0]
                .iter()
                .find(|h| h.product_id == id)
                .unwrap()
                .similarity
        };
        close(by_id(p_050), 0.50);
        close(by_id(p_060), 0.63);
        close(by_id(p_076), 0.79);
        close(by_id(p_080), 0.83);
    }

    for model_key in ["siglip2", "siglip2-b16-224-onnx@1/lb224"] {
        let hits = make_gallery(model_key).score_batch(&[q], &[true], 4, None);
        let by_id = |id| {
            hits[0]
                .iter()
                .find(|h| h.product_id == id)
                .unwrap()
                .similarity
        };
        close(by_id(p_050), 0.50);
        close(by_id(p_060), 0.60);
        close(by_id(p_076), 0.76);
        close(by_id(p_080), 0.83);
    }
}

#[test]
fn score_batch_gates_on_weighted_base_and_real_medoid_not_centroid_only() {
    let q = &[1.0, 0.0];
    let centroid_only = Uuid::from_u128(20);
    let base_below_floor = Uuid::from_u128(21);
    let real_below_floor = Uuid::from_u128(22);
    let both_above_floor = Uuid::from_u128(23);

    let mut g = gallery(Uuid::new_v4(), "dinov2-vits14-onnx@1/112", 1, 100);
    let bundles = &mut Arc::get_mut(&mut g).unwrap().bundles;
    // Centroid-only >= floor must not get partial boost without a real medoid.
    bundles.push(bundle_with(
        centroid_only,
        1,
        Vec::new(),
        Some(unit_vec(0.90)),
        vec![vec![1.0, 0.0]],
    ));
    // Real medoid >= 0.60 (0.65), but centroid (0.20) pulls weighted base to 0.56 < 0.60.
    bundles.push(bundle_with(
        base_below_floor,
        2,
        vec![unit_vec(0.65)],
        Some(unit_vec(0.20)),
        vec![vec![1.0, 0.0]],
    ));
    // Weighted base >= 0.60 (0.8 * 0.55 + 0.2 * 0.95 = 0.63), but best real medoid 0.55 < 0.60.
    bundles.push(bundle_with(
        real_below_floor,
        3,
        vec![unit_vec(0.55)],
        Some(unit_vec(0.95)),
        vec![vec![1.0, 0.0]],
    ));
    // Both real medoid (0.65) and weighted base (0.8 * 0.65 + 0.2 * 0.50 = 0.62) >= 0.60.
    bundles.push(bundle_with(
        both_above_floor,
        4,
        vec![unit_vec(0.65)],
        Some(unit_vec(0.50)),
        vec![vec![1.0, 0.0]],
    ));

    let hits = g.score_batch(&[q], &[true], 4, None);
    let by_id = |id| {
        hits[0]
            .iter()
            .find(|h| h.product_id == id)
            .unwrap()
            .similarity
    };
    let close = |actual: f32, expected: f32| {
        assert!(
            (actual - expected).abs() < 1e-5,
            "expected {expected}, got {actual}"
        );
    };
    close(by_id(centroid_only), 0.90);
    close(by_id(base_below_floor), 0.56);
    close(by_id(real_below_floor), 0.63);
    close(by_id(both_above_floor), 0.65);
}

#[test]
fn partial_view_boost_is_bounded_conditional_and_rejects_non_finite_inputs() {
    assert_eq!(MAX_PARTIAL_VIEW_BOOST, 0.03);

    let close = |actual: f32, expected: f32| {
        assert!(
            (actual - expected).abs() < 1e-6,
            "expected {expected}, got {actual}"
        );
    };

    // Eligible and at/above floor: clamps delta into [0.0, MAX_PARTIAL_VIEW_BOOST].
    close(partial_view_boost(0.60, 0.95, 0.60, true), 0.03);
    close(partial_view_boost(0.70, 0.715, 0.60, true), 0.015);
    close(partial_view_boost(0.70, 0.70, 0.60, true), 0.0);
    close(partial_view_boost(0.70, 0.62, 0.60, true), 0.0);

    // Not eligible or below match_floor: zero boost.
    close(partial_view_boost(0.85, 0.95, 0.60, false), 0.0);
    close(partial_view_boost(0.5999, 0.95, 0.60, true), 0.0);

    // Non-finite inputs must never boost.
    for bad in [f32::NAN, f32::INFINITY, f32::NEG_INFINITY] {
        close(partial_view_boost(bad, 0.95, 0.60, true), 0.0);
        close(partial_view_boost(0.80, bad, 0.60, true), 0.0);
        close(partial_view_boost(0.80, 0.95, bad, true), 0.0);
    }
}

#[test]
fn score_batch_with_floor_applies_custom_floor_and_rejects_non_finite_floor() {
    let q = &[1.0, 0.0];
    let id = Uuid::from_u128(30);
    let mut g = gallery(Uuid::new_v4(), "dinov2", 1, 100);
    Arc::get_mut(&mut g).unwrap().bundles.push(bundle_with(
        id,
        1,
        vec![unit_vec(0.72)],
        None,
        vec![vec![1.0, 0.0]],
    ));
    let close = |actual: f32, expected: f32| {
        assert!(
            (actual - expected).abs() < 1e-5,
            "expected {expected}, got {actual}"
        );
    };
    close(
        g.score_batch_with_floor(&[q], &[true], 1, None, 0.70)[0][0].similarity,
        0.75,
    );
    close(
        g.score_batch_with_floor(&[q], &[true], 1, None, 0.75)[0][0].similarity,
        0.72,
    );
    for bad in [f32::NAN, f32::INFINITY, f32::NEG_INFINITY] {
        close(
            g.score_batch_with_floor(&[q], &[true], 1, None, bad)[0][0].similarity,
            0.72,
        );
    }
}
