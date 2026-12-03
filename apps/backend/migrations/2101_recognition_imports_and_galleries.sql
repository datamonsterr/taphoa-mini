ALTER TABLE products ADD CONSTRAINT products_store_id_id_key UNIQUE (store_id, id);

CREATE TABLE recognition_imports (
    store_id UUID NOT NULL REFERENCES stores(id) ON DELETE CASCADE,
    id UUID NOT NULL,
    actor_id UUID NOT NULL,
    product_id UUID,
    request_hash BYTEA NOT NULL,
    capture_ms INT NOT NULL CHECK (capture_ms BETWEEN 1 AND 15000),
    frame_count SMALLINT NOT NULL CHECK (frame_count BETWEEN 3 AND 8),
    state TEXT NOT NULL CHECK (state IN (
        'uploading', 'queued', 'running', 'published', 'ready', 'failed', 'cancelled', 'expired'
    )),
    run_after TIMESTAMPTZ NOT NULL DEFAULT now(),
    lease_until TIMESTAMPTZ,
    lease_generation BIGINT NOT NULL DEFAULT 0,
    attempts INT NOT NULL DEFAULT 0,
    published_model_key TEXT,
    published_epoch BIGINT,
    suggest_only BOOLEAN NOT NULL DEFAULT false,
    expires_at TIMESTAMPTZ NOT NULL,
    media_purged_at TIMESTAMPTZ,
    purge_attempts INT NOT NULL DEFAULT 0,
    purge_error TEXT,
    error_code TEXT,
    created_at TIMESTAMPTZ NOT NULL DEFAULT now(),
    updated_at TIMESTAMPTZ NOT NULL DEFAULT now(),
    PRIMARY KEY (store_id, id),
    FOREIGN KEY (store_id, product_id) REFERENCES products(store_id, id) ON DELETE SET NULL (product_id)
);
CREATE INDEX recognition_imports_due ON recognition_imports (run_after, id)
    WHERE state IN ('queued', 'running', 'published');
CREATE INDEX recognition_imports_outstanding_purges ON recognition_imports (expires_at, id)
    WHERE media_purged_at IS NULL;

CREATE TABLE recognition_import_frames (
    store_id UUID NOT NULL,
    import_id UUID NOT NULL,
    ordinal SMALLINT NOT NULL CHECK (ordinal BETWEEN 0 AND 7),
    object_key TEXT NOT NULL UNIQUE,
    sha256 TEXT NOT NULL,
    bytes INT NOT NULL CHECK (bytes BETWEEN 1 AND 1048576),
    capture_offset_ms INT NOT NULL CHECK (capture_offset_ms >= 0),
    bbox REAL[] NOT NULL CHECK (array_ndims(bbox) = 1 AND COALESCE(array_length(bbox, 1), 0) = 4),
    uploaded_at TIMESTAMPTZ,
    PRIMARY KEY (store_id, import_id, ordinal),
    FOREIGN KEY (store_id, import_id) REFERENCES recognition_imports(store_id, id) ON DELETE CASCADE
);

CREATE TABLE recognition_sku_bundles (
    store_id UUID NOT NULL REFERENCES stores(id) ON DELETE CASCADE,
    id BIGINT GENERATED ALWAYS AS IDENTITY,
    product_id UUID NOT NULL,
    model_key TEXT NOT NULL,
    source_import_id UUID,
    fit_recipe JSONB NOT NULL DEFAULT '{}'::jsonb,
    accept_threshold REAL NOT NULL,
    suggest_only BOOLEAN NOT NULL DEFAULT false,
    created_at TIMESTAMPTZ NOT NULL DEFAULT now(),
    PRIMARY KEY (store_id, id),
    FOREIGN KEY (store_id, product_id) REFERENCES products(store_id, id) ON DELETE CASCADE
);
CREATE INDEX recognition_sku_bundles_product_model_created
    ON recognition_sku_bundles (store_id, product_id, model_key, created_at DESC);

CREATE TABLE recognition_sku_vectors (
    store_id UUID NOT NULL,
    bundle_id BIGINT NOT NULL,
    ordinal SMALLINT NOT NULL CHECK (ordinal BETWEEN 0 AND 7),
    kind TEXT NOT NULL CHECK (kind IN ('real_medoid', 'centroid', 'partial_medoid')),
    source_group SMALLINT NOT NULL CHECK (source_group >= 0),
    embedding vector NOT NULL CHECK (vector_dims(embedding) IN (384, 768)),
    PRIMARY KEY (store_id, bundle_id, ordinal),
    FOREIGN KEY (store_id, bundle_id) REFERENCES recognition_sku_bundles(store_id, id) ON DELETE CASCADE
);

CREATE TABLE recognition_gallery_changes (
    store_id UUID NOT NULL REFERENCES stores(id) ON DELETE CASCADE,
    model_key TEXT NOT NULL,
    epoch BIGINT NOT NULL CHECK (epoch >= 1),
    product_id UUID NOT NULL,
    bundle_id BIGINT,
    created_at TIMESTAMPTZ NOT NULL DEFAULT now(),
    PRIMARY KEY (store_id, model_key, epoch, product_id),
    FOREIGN KEY (store_id, bundle_id) REFERENCES recognition_sku_bundles(store_id, id) ON DELETE SET NULL (bundle_id)
);
CREATE INDEX recognition_gallery_changes_product_epoch
    ON recognition_gallery_changes (store_id, model_key, product_id, epoch DESC);

CREATE TABLE recognition_store_state (
    store_id UUID NOT NULL REFERENCES stores(id) ON DELETE CASCADE,
    model_key TEXT NOT NULL,
    epoch BIGINT NOT NULL DEFAULT 0 CHECK (epoch >= 0),
    is_serving BOOLEAN NOT NULL DEFAULT false,
    policy_id BIGINT,
    updated_at TIMESTAMPTZ NOT NULL DEFAULT now(),
    PRIMARY KEY (store_id, model_key)
);
CREATE UNIQUE INDEX recognition_store_state_one_serving
    ON recognition_store_state (store_id) WHERE is_serving;
