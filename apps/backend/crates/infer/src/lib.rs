//! Small inference-only service. No cloud credentials or persistence.
pub mod transport;

mod edge;
mod engine;
mod error;
mod http;
mod service;

pub use engine::{Models, RegisteredEmbedder};
pub use service::Service;

use std::time::Duration;

pub const DEADLINE: Duration = Duration::from_secs(10);
pub const QUEUE_SIZE: usize = 2;

// Keep the existing test module paths.
#[cfg(test)]
include!("tests.rs");
