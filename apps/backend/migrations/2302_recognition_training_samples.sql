CREATE TABLE recognition_import_samples (
    store_id UUID NOT NULL,
    bundle_id BIGINT NOT NULL,
    ordinal SMALLINT NOT NULL CHECK (ordinal BETWEEN 0 AND 14),
    cutout BYTEA NOT NULL,
    embedding vector NOT NULL CHECK (vector_dims(embedding) IN (384, 768)),
    PRIMARY KEY (store_id, bundle_id, ordinal),
    FOREIGN KEY (store_id, bundle_id) REFERENCES recognition_sku_bundles(store_id, id)
        ON DELETE CASCADE
);

ALTER TABLE recognition_sku_vectors DROP CONSTRAINT recognition_sku_vectors_kind_check;
ALTER TABLE recognition_sku_vectors ADD CONSTRAINT recognition_sku_vectors_kind_check
    CHECK (kind IN ('real_medoid', 'centroid', 'partial_medoid', 'margin_prototype'));
