//! Scan pipeline: blocking segmentation/embedding work, candidate lookups,
//! persistence and response rendering. Handlers stay thin; nothing here may
//! block the async runtime or add per-detection database round trips.

mod catalog;
mod partial_views;
mod persistence;
mod pipeline;
mod response;
mod scoring;

pub(crate) use catalog::{
    ProductInfo, ScanCatalog, merge_gallery_hits, product_metadata, scan_catalog, scan_catalog_sql,
};
pub(crate) use partial_views::{refine_partial_views, resolve_legacy_matches};
pub(crate) use persistence::{
    PersistDetection, ScanDraft, database_failure, load_detections, load_scan, persist_scan,
};
pub(crate) use pipeline::{
    BlockedDetection, BlockingResult, ScanMode, ScanPurpose, StageError, block_pipeline,
    crop_geometry, no_document,
};
pub(crate) use response::{
    DetectionDisplay, ScanDisplay, ScanResponse, render_scan, storage_failure, timings_value,
};
pub(crate) use scoring::{
    CandidateDisplay, CandidateSnapshot, ProposalObservation, RatedDetection,
    arrange_display_order, candidate_displays, rate_detections,
};

// Preserve the service API for callers that name its result types or utility functions.
#[allow(unused_imports)]
pub(crate) use {
    persistence::{PersistedScan, ScanRow, StoredDetection, to_class},
    pipeline::encode_thumbnail,
    response::{DetectionJson, DetectionMaskJson},
};

/// Public segmenter id recorded on scans while phase one runs MobileSAM.
/// Remaining fraction of every crop edge grown before embedding (architecture 5.3).
pub(crate) const CROP_PADDING: f32 = 0.08;
pub(crate) const MAX_EXTRA_VIEWS_PER_SCAN: usize = 4;

#[cfg(test)]
mod tests;
