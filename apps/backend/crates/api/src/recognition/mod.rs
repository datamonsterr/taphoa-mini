//! Recognition scans (E2): `POST /v1/recognition/scans` and
//! `GET /v1/recognition/scans/{scanId}`; `/v1/segment` lives in `lib.rs`.
pub mod bandit;
pub mod classify;
pub mod encoding_cache;
pub mod feedback;
pub mod fitter;
pub mod gallery_cache;
pub mod handlers;
pub mod imports;
pub mod pgvector;
pub mod reranker;
pub mod segment_points;
pub(crate) mod service;
pub mod system1;
pub mod warm;

pub use encoding_cache::EncodingCache;
pub(crate) use handlers::router;
pub use segment_points::segment_points;
