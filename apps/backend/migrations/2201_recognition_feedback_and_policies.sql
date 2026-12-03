CREATE TABLE recognition_policies (
    store_id UUID NOT NULL REFERENCES stores(id) ON DELETE CASCADE,
    id BIGINT GENERATED ALWAYS AS IDENTITY,
    model_key TEXT NOT NULL,
    parent_policy_id BIGINT,
    feature_schema_version INT NOT NULL DEFAULT 1,
    weights JSONB NOT NULL DEFAULT '{}'::jsonb,
    gates JSONB NOT NULL DEFAULT '{}'::jsonb,
    bandit_config JSONB NOT NULL DEFAULT '{}'::jsonb,
    feedback_watermark TIMESTAMPTZ,
    eval_metrics JSONB NOT NULL DEFAULT '{}'::jsonb,
    created_at TIMESTAMPTZ NOT NULL DEFAULT now(),
    PRIMARY KEY (store_id, id),
    UNIQUE (store_id, model_key, id),
    FOREIGN KEY (store_id, model_key, parent_policy_id)
        REFERENCES recognition_policies(store_id, model_key, id)
);
CREATE INDEX recognition_policies_store_model_created
    ON recognition_policies (store_id, model_key, created_at DESC);

ALTER TABLE recognition_store_state
    ADD FOREIGN KEY (store_id, model_key, policy_id)
        REFERENCES recognition_policies(store_id, model_key, id);

CREATE TABLE recognition_observations (
    store_id UUID NOT NULL REFERENCES stores(id) ON DELETE CASCADE,
    proposal_id UUID NOT NULL,
    scan_id UUID NOT NULL,
    detection_id UUID,
    bbox REAL[] NOT NULL CHECK (array_ndims(bbox) = 1 AND COALESCE(array_length(bbox, 1), 0) = 4),
    model_key TEXT NOT NULL,
    gallery_epoch BIGINT NOT NULL DEFAULT 0,
    policy_id BIGINT,
    feature_version INT NOT NULL DEFAULT 1,
    candidate_features JSONB NOT NULL DEFAULT '[]'::jsonb,
    presentation TEXT NOT NULL CHECK (presentation IN ('accept', 'ask', 'unknown', 'suppressed')),
    propensity REAL CHECK (propensity IS NULL OR (propensity > 0.0 AND propensity <= 1.0)),
    rendered_at TIMESTAMPTZ,
    embedding vector CHECK (embedding IS NULL OR vector_dims(embedding) IN (384, 768)),
    created_at TIMESTAMPTZ NOT NULL DEFAULT now(),
    expires_at TIMESTAMPTZ NOT NULL DEFAULT now() + interval '30 days',
    PRIMARY KEY (store_id, proposal_id)
);
CREATE INDEX recognition_observations_scan ON recognition_observations (store_id, scan_id);
CREATE INDEX recognition_observations_detection
    ON recognition_observations (store_id, detection_id) WHERE detection_id IS NOT NULL;
CREATE INDEX recognition_observations_expiry ON recognition_observations (expires_at);

CREATE TABLE recognition_feedback_events (
    store_id UUID NOT NULL REFERENCES stores(id) ON DELETE CASCADE,
    event_id UUID NOT NULL,
    scan_id UUID NOT NULL,
    proposal_id UUID,
    cart_id UUID,
    cart_revision INT NOT NULL DEFAULT 0,
    sale_id UUID,
    actor_id UUID NOT NULL,
    source TEXT NOT NULL CHECK (source IN ('ui_edit', 'voice_glm', 'checkout', 'system')),
    op TEXT NOT NULL CHECK (op IN ('swap_sku', 'remove_fp', 'add_missed', 'undo', 'checkout_confirm', 'checkout_void')),
    reason TEXT,
    from_product_id UUID,
    to_product_id UUID,
    bbox REAL[] CHECK (bbox IS NULL OR (array_ndims(bbox) = 1 AND COALESCE(array_length(bbox, 1), 0) = 4)),
    weight REAL NOT NULL CHECK (weight >= 0.0 AND weight <= 1.0),
    target_event_id UUID,
    created_at TIMESTAMPTZ NOT NULL DEFAULT now(),
    expires_at TIMESTAMPTZ NOT NULL DEFAULT now() + interval '90 days',
    PRIMARY KEY (store_id, event_id)
);
CREATE INDEX recognition_feedback_events_scan_revision
    ON recognition_feedback_events (store_id, scan_id, cart_revision);
CREATE INDEX recognition_feedback_events_store_created
    ON recognition_feedback_events (store_id, created_at, event_id);
CREATE INDEX recognition_feedback_events_expiry ON recognition_feedback_events (expires_at);
CREATE UNIQUE INDEX recognition_feedback_events_checkout_dedupe
    ON recognition_feedback_events (store_id, sale_id, scan_id, op, COALESCE(proposal_id, '00000000-0000-0000-0000-000000000000'::uuid))
    WHERE sale_id IS NOT NULL AND op IN ('checkout_confirm', 'checkout_void');

-- Preserve the response snapshot when localized training data expires.
ALTER TABLE scans
    ADD COLUMN gallery_epoch BIGINT NOT NULL DEFAULT 0,
    ADD COLUMN policy_id BIGINT;
ALTER TABLE detections ADD COLUMN proposal_id UUID;
