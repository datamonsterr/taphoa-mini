use crate::storage::ObjectStore;
use chrono::{DateTime, Utc};
use sqlx::PgPool;
use uuid::Uuid;

/// Delete every staged object and verify its absence before dropping its frame row.
pub async fn purge_import_media(
    pool: &PgPool,
    temp_storage: &dyn ObjectStore,
    store_id: Uuid,
    import_id: Uuid,
) -> anyhow::Result<()> {
    let mut tx = pool.begin().await?;
    let pending: Option<Uuid> = sqlx::query_scalar(
        "SELECT id FROM recognition_imports WHERE store_id=$1 AND id=$2
         AND media_purged_at IS NULL
         AND (state <> 'running' OR lease_until IS NULL OR lease_until <= clock_timestamp())
         FOR UPDATE",
    )
    .bind(store_id)
    .bind(import_id)
    .fetch_optional(&mut *tx)
    .await?;
    if pending.is_none() {
        tx.rollback().await?;
        return Ok(());
    }
    let keys: Vec<String> = sqlx::query_scalar(
        "SELECT object_key FROM recognition_import_frames WHERE store_id=$1 AND import_id=$2 ORDER BY ordinal",
    ).bind(store_id).bind(import_id).fetch_all(&mut *tx).await?;
    let mut failure = None;
    for key in keys {
        let deleted = temp_storage.delete(&key).await;
        let absent = temp_storage.exists(&key).await;
        let code = match (deleted, absent) {
            (Err(_), _) => "delete_failed",
            (Ok(()), Err(_)) => "verification_failed",
            (Ok(()), Ok(true)) => "object_still_exists",
            (Ok(()), Ok(false)) => continue,
        };
        failure.get_or_insert(code);
    }
    if let Some(code) = failure {
        sqlx::query(
            "UPDATE recognition_imports SET purge_attempts=purge_attempts+1,purge_error=$3,
                 updated_at=now() WHERE store_id=$1 AND id=$2",
        )
        .bind(store_id)
        .bind(import_id)
        .bind(code)
        .execute(&mut *tx)
        .await?;
        tx.commit().await?;
        anyhow::bail!("recognition media purge failed ({code})");
    }
    sqlx::query("DELETE FROM recognition_import_frames WHERE store_id=$1 AND import_id=$2")
        .bind(store_id)
        .bind(import_id)
        .execute(&mut *tx)
        .await?;
    sqlx::query(
        "UPDATE recognition_imports SET media_purged_at=now(),purge_error=NULL,updated_at=now()
         WHERE store_id=$1 AND id=$2",
    )
    .bind(store_id)
    .bind(import_id)
    .execute(&mut *tx)
    .await?;
    tx.commit().await?;
    Ok(())
}

pub async fn sweep_purges(
    pool: &PgPool,
    temp_storage: &dyn ObjectStore,
    now: DateTime<Utc>,
) -> anyhow::Result<()> {
    sqlx::query(
        "UPDATE recognition_imports SET state='expired',updated_at=now()
         WHERE state IN ('uploading','queued') AND expires_at <= $1",
    )
    .bind(now)
    .execute(pool)
    .await?;
    let pending: Vec<(Uuid, Uuid)> = sqlx::query_as(
        "SELECT store_id,id FROM recognition_imports WHERE media_purged_at IS NULL
         AND (state IN ('ready','failed','cancelled','expired') OR expires_at <= $1)
         AND (state <> 'running' OR lease_until IS NULL OR lease_until <= $1)
         ORDER BY expires_at,id",
    )
    .bind(now)
    .fetch_all(pool)
    .await?;
    let mut failure = None;
    for (store_id, import_id) in pending {
        if let Err(error) = purge_import_media(pool, temp_storage, store_id, import_id).await {
            failure.get_or_insert(error);
        }
    }
    failure.map_or(Ok(()), Err)
}
