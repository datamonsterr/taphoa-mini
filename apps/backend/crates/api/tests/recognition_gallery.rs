//! Compare the cached exact scorer against pgvector for both persisted dimensions.
mod common;

use common::world::World;
use pgvector::Vector;
use sqlx::PgPool;
use std::sync::Arc;
use taphoa_api::recognition::gallery_cache::{GalleryCache, search_gallery_sql_batch};
use uuid::Uuid;

async fn publish(
    pool: &PgPool,
    store_id: Uuid,
    model_key: &str,
    epoch: i64,
    product_id: Uuid,
    vectors: &[(&str, &[f32])],
) {
    let bundle_id: i64 = sqlx::query_scalar(
        "INSERT INTO recognition_sku_bundles (store_id, product_id, model_key, accept_threshold, suggest_only)
         VALUES ($1, $2, $3, 0.85, true) RETURNING id",
    )
    .bind(store_id).bind(product_id).bind(model_key).fetch_one(pool).await.unwrap();
    for (ordinal, (kind, vector)) in vectors.iter().enumerate() {
        sqlx::query(
            "INSERT INTO recognition_sku_vectors (store_id, bundle_id, ordinal, kind, source_group, embedding)
             VALUES ($1, $2, $3, $4, 0, $5)",
        )
        .bind(store_id).bind(bundle_id).bind(ordinal as i16).bind(kind)
        .bind(Vector::from(vector.to_vec())).execute(pool).await.unwrap();
    }
    sqlx::query(
        "INSERT INTO recognition_gallery_changes (store_id, model_key, epoch, product_id, bundle_id)
         VALUES ($1, $2, $3, $4, $5)",
    )
    .bind(store_id).bind(model_key).bind(epoch).bind(product_id).bind(bundle_id)
    .execute(pool).await.unwrap();
}

#[tokio::test]
#[ignore = "requires DATABASE_URL"]
async fn cached_and_sql_rankings_match_for_384_and_768_dimensions() {
    let world = World::new().await;
    let other = World::new().await;
    let mixed = world.product("mixed", 100, None).await;
    let real = world.product("real only", 100, None).await;
    let other_real = world.product("also real only", 100, None).await;
    let centroid = world.product("centroid only", 100, None).await;
    let removed = world.product("removed", 100, None).await;
    let archived = world.product("archived", 100, None).await;
    let foreign = other.product("foreign", 100, None).await;
    let pool = world.pool();
    sqlx::query("UPDATE products SET archived = true WHERE id = $1")
        .bind(archived)
        .execute(pool)
        .await
        .unwrap();
    let cache = GalleryCache::default();
    for dim in [384, 768] {
        let model = format!("gallery-test-{dim}");
        let x = {
            let mut x = vec![0.0; dim];
            x[0] = 1.0;
            x
        };
        let y = {
            let mut y = vec![0.0; dim];
            y[dim - 1] = 1.0;
            y
        };
        let mut non_unit = x.clone();
        non_unit[0] = 8.0;
        non_unit[1] = 6.0;

        assert!(
            cache
                .load_or_refresh(pool, world.store_id, &model)
                .await
                .unwrap()
                .is_none()
        );
        sqlx::query(
            "INSERT INTO recognition_store_state (store_id, model_key, epoch) VALUES ($1, $2, 2)",
        )
        .bind(world.store_id)
        .bind(&model)
        .execute(pool)
        .await
        .unwrap();
        publish(
            pool,
            world.store_id,
            &model,
            1,
            mixed,
            &[("real_medoid", &x)],
        )
        .await;
        publish(
            pool,
            world.store_id,
            &model,
            2,
            mixed,
            &[
                ("real_medoid", &non_unit),
                ("real_medoid", &y),
                ("centroid", &y),
                ("partial_medoid", &x),
            ],
        )
        .await;
        publish(
            pool,
            world.store_id,
            &model,
            3,
            mixed,
            &[("real_medoid", &x)],
        )
        .await;
        for product_id in [real, other_real] {
            publish(
                pool,
                world.store_id,
                &model,
                1,
                product_id,
                &[("real_medoid", &x)],
            )
            .await;
        }
        publish(
            pool,
            world.store_id,
            &model,
            1,
            centroid,
            &[("centroid", &y)],
        )
        .await;
        for product_id in [removed, archived] {
            publish(
                pool,
                world.store_id,
                &model,
                1,
                product_id,
                &[("real_medoid", &x)],
            )
            .await;
        }
        publish(
            pool,
            other.store_id,
            &model,
            1,
            foreign,
            &[("real_medoid", &x)],
        )
        .await;
        sqlx::query("INSERT INTO recognition_gallery_changes (store_id, model_key, epoch, product_id) VALUES ($1, $2, 2, $3)")
            .bind(world.store_id).bind(&model).bind(removed).execute(pool).await.unwrap();

        let gallery = cache
            .load_and_verify_epoch(pool, world.store_id, &model, 2)
            .await
            .unwrap();
        assert_eq!(
            (
                gallery.store_id,
                gallery.model_key.as_str(),
                gallery.epoch,
                gallery.dim
            ),
            (world.store_id, model.as_str(), 2, dim)
        );
        let cached = cache
            .load_or_refresh(pool, world.store_id, &model)
            .await
            .unwrap()
            .unwrap();
        assert!(Arc::ptr_eq(&gallery, &cached));
        assert!(
            cache
                .load_and_verify_epoch(pool, world.store_id, &model, 3)
                .await
                .is_err()
        );

        let queries = [x.as_slice(), y.as_slice()];
        for limit in [0, 2, 5] {
            let cached_hits = gallery.score_batch(&queries, &[false, false], limit, None);
            let sql_hits =
                search_gallery_sql_batch(pool, world.store_id, &model, 2, &queries, limit)
                    .await
                    .unwrap();
            assert_eq!(cached_hits.len(), 2);
            assert_eq!(cached_hits.len(), sql_hits.len());
            for (got, expected) in cached_hits.iter().zip(&sql_hits) {
                assert_eq!(got.len(), limit.min(4));
                assert_eq!(got.len(), expected.len());
                for (got, expected) in got.iter().zip(expected) {
                    assert_eq!(got.product_id, expected.product_id);
                    assert_eq!(got.bundle_id, expected.bundle_id);
                    assert_eq!(got.accept_threshold, expected.accept_threshold);
                    assert_eq!(got.suggest_only, expected.suggest_only);
                    assert!((got.similarity - expected.similarity).abs() < 1e-6);
                }
            }
        }
        let hits = gallery.score_batch(&queries, &[false, false], 5, None);
        assert_eq!(hits[0][0].product_id, real.min(other_real));
        assert_eq!(hits[0][1].product_id, real.max(other_real));
        assert_eq!(hits[0][2].product_id, mixed);
        assert!((hits[0][2].similarity - 0.64).abs() < 1e-6);
        sqlx::query(
            "UPDATE recognition_store_state SET epoch = 3 WHERE store_id = $1 AND model_key = $2",
        )
        .bind(world.store_id)
        .bind(&model)
        .execute(pool)
        .await
        .unwrap();
        let fresh = cache
            .load_and_verify_epoch(pool, world.store_id, &model, 3)
            .await
            .unwrap();
        assert_eq!(fresh.epoch, 3);
        assert!(!Arc::ptr_eq(&gallery, &fresh));
        let hits = fresh.score_batch(&queries, &[false, false], 5, None);
        assert_eq!(
            hits[0]
                .iter()
                .find(|hit| hit.product_id == mixed)
                .unwrap()
                .similarity,
            1.0
        );
    }
}
