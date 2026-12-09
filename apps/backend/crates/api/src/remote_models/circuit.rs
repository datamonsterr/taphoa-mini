use std::time::Instant;
use taphoa_recognition::wire::RemoteError;

// A trait call can issue several crop batches or an encoding retry. All of those
// sequential HTTP requests share one 10 s budget on the calling blocking thread.
thread_local! { pub(super) static CALL_DEADLINE: std::cell::Cell<Option<Instant>> = const { std::cell::Cell::new(None) }; }
pub(super) struct CallDeadline(pub(super) Option<Instant>);
impl Drop for CallDeadline {
    fn drop(&mut self) {
        CALL_DEADLINE.set(self.0);
    }
}

#[derive(Debug)]
pub(super) enum Circuit {
    Closed(u64),
    Open { generation: u64 },
}
impl Circuit {
    pub(super) fn generation(&self) -> u64 {
        match *self {
            Self::Closed(g) | Self::Open { generation: g } => g,
        }
    }
}
pub(super) struct Ticket {
    pub(super) generation: u64,
}
#[derive(Clone, Copy)]
pub(super) struct FailureReason {
    pub(super) reason: &'static str,
    pub(super) status: Option<u16>,
}
impl FailureReason {
    pub(super) fn new(reason: &'static str) -> Self {
        Self {
            reason,
            status: None,
        }
    }
    pub(super) fn transport(error: &reqwest::Error) -> Self {
        Self::new(if error.is_timeout() {
            "worker_timeout"
        } else if error.is_connect() {
            "worker_connect"
        } else {
            "worker_transport"
        })
    }
    pub(super) fn http(status: u16) -> Self {
        Self {
            reason: "worker_http_status",
            status: Some(status),
        }
    }
}
#[derive(Debug)]
pub(super) enum CallError {
    Unavailable(&'static str),
    Client(RemoteError),
    UnknownEncoding,
    HttpStatus(u16),
}
impl From<RemoteError> for CallError {
    fn from(e: RemoteError) -> Self {
        Self::Client(e)
    }
}
