-- Edge-card embedders store 768-d vectors but were calibrated on max(reference, prototype)
-- cosine, not SigLIP2 top-three voting (scan_search_products_768, migration 2202). Same
-- scoring as scan_search_products over the embedding_768 column.
CREATE FUNCTION scan_search_products_768_max(query vector, p_store uuid, p_model text, p_fetch bigint, p_limit bigint)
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
), scores AS (
    SELECT n.product_id, 1 - n.distance AS similarity FROM nearest n
    UNION ALL
    SELECT proto.product_id, 1 - (proto.embedding_768 <=> query::vector) AS similarity
    FROM product_prototypes proto
    JOIN products p ON p.id = proto.product_id
    WHERE proto.store_id = p_store AND proto.model = p_model AND proto.embedding_768 IS NOT NULL
      AND p.store_id = p_store AND NOT p.archived
)
SELECT s.product_id, max(s.similarity)::real AS similarity
FROM scores s
GROUP BY s.product_id
ORDER BY similarity DESC, product_id
LIMIT p_limit
$$;
