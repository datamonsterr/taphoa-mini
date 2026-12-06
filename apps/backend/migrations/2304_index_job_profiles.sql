-- Keep the original profile cohort separate from later catalog image edits.
ALTER TABLE index_jobs ADD COLUMN profile_image_ids UUID[] NOT NULL DEFAULT '{}';
