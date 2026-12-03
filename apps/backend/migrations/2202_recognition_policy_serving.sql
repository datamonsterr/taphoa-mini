-- Keep proposal observation metadata separate from the existing candidate array.
ALTER TABLE recognition_observations
    ADD COLUMN presentation_metadata JSONB NOT NULL DEFAULT '{}'::jsonb;

-- One exchange per retrieval batch, including the 768-d voting path.
CREATE FUNCTION scan_search_products_768(
    query vector, p_store uuid, p_model text, p_fetch bigint, p_limit bigint, p_votes bigint
)
RETURNS TABLE (product_id uuid, similarity real)
LANGUAGE sql STABLE
SET hnsw.iterative_scan = 'relaxed_order'
SET hnsw.ef_search = 100
SET hnsw.max_scan_tuples = 20000
AS $$
WITH nearest AS MATERIALIZED (
    SELECT e.product_id, e.embedding_768 <=> query::vector AS distance
    FROM product_embeddings e
    WHERE e.store_id = p_store AND e.model = p_model AND e.embedding_768 IS NOT NULL
      AND EXISTS (SELECT 1 FROM products p
                  WHERE p.id = e.product_id AND p.store_id = p_store AND NOT p.archived)
    ORDER BY e.embedding_768 <=> query::vector
    LIMIT p_fetch
), ranked AS (
    SELECT product_id, distance,
           row_number() OVER (PARTITION BY product_id ORDER BY distance) AS rank
    FROM nearest
), votes AS MATERIALIZED (
    SELECT product_id, distance FROM ranked WHERE rank <= 3
    ORDER BY distance, product_id LIMIT p_votes
), scores AS (
    SELECT v.product_id,
           sum(1 - v.distance) / LEAST(3, GREATEST(1, (
               SELECT count(*)
               FROM product_embeddings pe
               WHERE pe.store_id = p_store AND pe.product_id = v.product_id
                 AND pe.model = p_model AND pe.embedding_768 IS NOT NULL
           ))) AS similarity
    FROM votes v GROUP BY v.product_id
    UNION ALL
    SELECT proto.product_id, 1 - (proto.embedding_768 <=> query::vector) AS similarity
    FROM product_prototypes proto
    JOIN products p ON p.id = proto.product_id
    WHERE proto.store_id = p_store AND proto.model = p_model AND proto.embedding_768 IS NOT NULL
      AND p.store_id = p_store AND NOT p.archived
      AND NOT EXISTS (SELECT 1 FROM votes v WHERE v.product_id = proto.product_id)
)
SELECT product_id, similarity::real AS similarity
FROM scores
ORDER BY similarity DESC, scores.product_id
LIMIT p_limit
$$;
