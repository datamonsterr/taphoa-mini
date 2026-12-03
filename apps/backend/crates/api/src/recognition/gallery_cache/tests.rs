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
