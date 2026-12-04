ALTER TABLE recognition_imports
    DROP CONSTRAINT recognition_imports_capture_ms_check,
    DROP CONSTRAINT recognition_imports_frame_count_check,
    ADD CONSTRAINT recognition_imports_capture_ms_check CHECK (capture_ms BETWEEN 1 AND 20000),
    ADD CONSTRAINT recognition_imports_frame_count_check CHECK (frame_count BETWEEN 3 AND 15);

ALTER TABLE recognition_import_frames
    DROP CONSTRAINT recognition_import_frames_ordinal_check,
    ADD CONSTRAINT recognition_import_frames_ordinal_check CHECK (ordinal BETWEEN 0 AND 14);
