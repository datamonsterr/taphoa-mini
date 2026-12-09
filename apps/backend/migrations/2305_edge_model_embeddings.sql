-- Preserve the indexed 384/768 paths; other dimensions use exact, model-scoped search.
ALTER TABLE product_embeddings ADD COLUMN embedding_other vector;
ALTER TABLE product_prototypes ADD COLUMN embedding_other vector;
ALTER TABLE detections ADD COLUMN embedding_other vector;

ALTER TABLE recognition_observations
    DROP CONSTRAINT recognition_observations_embedding_check,
    ADD CONSTRAINT recognition_observations_embedding_check
        CHECK (vector_dims(embedding) BETWEEN 1 AND 16000);
ALTER TABLE recognition_sku_vectors
    DROP CONSTRAINT recognition_sku_vectors_embedding_check,
    ADD CONSTRAINT recognition_sku_vectors_embedding_check
        CHECK (vector_dims(embedding) BETWEEN 1 AND 16000);
ALTER TABLE recognition_import_samples
    DROP CONSTRAINT recognition_import_samples_embedding_check,
    ADD CONSTRAINT recognition_import_samples_embedding_check
        CHECK (vector_dims(embedding) BETWEEN 1 AND 16000);

ALTER TABLE index_jobs ADD COLUMN target_model text;
CREATE UNIQUE INDEX index_jobs_active_model_backfill ON index_jobs (product_id, target_model)
    WHERE target_model IS NOT NULL AND status IN ('queued', 'running');

CREATE FUNCTION scan_search_products_other(query vector, p_store uuid, p_model text, p_fetch bigint, p_limit bigint)
RETURNS TABLE (product_id uuid, similarity real)
LANGUAGE sql STABLE PARALLEL SAFE AS $$
WITH refs AS MATERIALIZED (
    SELECT e.product_id, e.embedding_other
    FROM product_embeddings e JOIN products p ON p.id = e.product_id
    WHERE e.store_id = p_store AND e.model = p_model
      AND vector_dims(e.embedding_other) = vector_dims(query)
      AND p.store_id = p_store AND NOT p.archived
), prototypes AS MATERIALIZED (
    SELECT proto.product_id, proto.embedding_other
    FROM product_prototypes proto JOIN products p ON p.id = proto.product_id
    WHERE proto.store_id = p_store AND proto.model = p_model
      AND vector_dims(proto.embedding_other) = vector_dims(query)
      AND p.store_id = p_store AND NOT p.archived
), nearest AS (
    SELECT refs.product_id, refs.embedding_other <=> query AS distance
    FROM refs ORDER BY distance LIMIT p_fetch
), scores AS (
    SELECT nearest.product_id, 1 - nearest.distance AS value FROM nearest
    UNION ALL
    SELECT prototypes.product_id, 1 - (prototypes.embedding_other <=> query) FROM prototypes
)
SELECT scores.product_id, max(scores.value)::real
FROM scores
GROUP BY scores.product_id
ORDER BY max(scores.value) DESC, scores.product_id
LIMIT p_limit
$$;
