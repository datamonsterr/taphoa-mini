use std::{
    sync::{Arc, Mutex},
    time::{Duration, Instant},
};
use taphoa_recognition::{
    EmbedError, Embedder, OnnxEmbedder, Segment, SegmentError, Segmenter,
    edge::{DetectorSpec, EmbedderSpec, XyxyDetector},
    work::WorkControl,
};

struct Lazy<T> {
    state: Arc<Mutex<Option<(T, Instant)>>>,
}

impl<T: Send + 'static> Lazy<T> {
    fn new(idle: Duration) -> Self {
        let state = Arc::new(Mutex::new(None::<(T, Instant)>));
        if !idle.is_zero() {
            let weak = Arc::downgrade(&state);
            tokio::spawn(async move {
                loop {
                    tokio::time::sleep(idle.min(Duration::from_secs(30))).await;
                    let Some(state) = weak.upgrade() else { break };
                    let unload = tokio::task::spawn_blocking(move || {
                        if let Ok(mut state) = state.try_lock()
                            && state
                                .as_ref()
                                .is_some_and(|(_, used)| used.elapsed() >= idle)
                        {
                            *state = None;
                        }
                    });
                    if unload.await.is_err() {
                        break;
                    }
                }
            });
        }
        Self { state }
    }

    fn with<R, E>(
        &self,
        model_id: &str,
        load: impl FnOnce() -> Result<T, E>,
        run: impl FnOnce(&T) -> Result<R, E>,
    ) -> Result<R, E> {
        let mut state = self.state.lock().unwrap();
        if state.is_none() {
            let started = Instant::now();
            *state = Some((load()?, Instant::now()));
            tracing::debug!(
                model = model_id,
                load_ms = started.elapsed().as_millis() as u64,
                "edge ONNX session loaded"
            );
        }
        let (model, last_used) = state.as_mut().expect("model present after successful load");
        let result = run(model);
        *last_used = Instant::now();
        result
    }
}

pub(crate) struct LazyDetector(DetectorSpec, Lazy<XyxyDetector>, usize);
impl LazyDetector {
    pub(crate) fn new(spec: DetectorSpec, idle: Duration, threads: usize) -> Self {
        Self(spec, Lazy::new(idle), threads)
    }
}
impl Segmenter for LazyDetector {
    fn model(&self) -> &str {
        &self.0.model.id
    }

    fn supports_box_proposals(&self) -> bool {
        true
    }

    fn segment(&self, image: &[u8]) -> Result<Vec<Segment>, SegmentError> {
        self.1.with(
            self.model(),
            || XyxyDetector::load(&self.0, self.2),
            |model| model.segment(image),
        )
    }

    fn segment_with_control(
        &self,
        image: &[u8],
        control: &WorkControl,
    ) -> Result<Vec<Segment>, SegmentError> {
        control.check()?;
        self.1.with(
            self.model(),
            || XyxyDetector::load(&self.0, self.2),
            |model| model.segment_with_control(image, control),
        )
    }
}

pub(crate) struct LazyEmbedder(EmbedderSpec, Lazy<OnnxEmbedder>, usize);
impl LazyEmbedder {
    pub(crate) fn new(spec: EmbedderSpec, idle: Duration, threads: usize) -> Self {
        Self(spec, Lazy::new(idle), threads)
    }
}
impl Embedder for LazyEmbedder {
    fn model(&self) -> &str {
        &self.0.model.id
    }

    fn dim(&self) -> usize {
        self.0.output_dim
    }

    fn embed(&self, image: &[u8]) -> Result<Vec<f32>, EmbedError> {
        self.1.with(
            self.model(),
            || OnnxEmbedder::load_edge(&self.0, self.2),
            |model| model.embed(image),
        )
    }

    fn embed_with_control(
        &self,
        image: &[u8],
        control: &WorkControl,
    ) -> Result<Vec<f32>, EmbedError> {
        control.check()?;
        self.1.with(
            self.model(),
            || OnnxEmbedder::load_edge(&self.0, self.2),
            |model| model.embed_with_control(image, control),
        )
    }

    fn embed_crops_with_control(
        &self,
        crops: &[image::RgbImage],
        control: &WorkControl,
    ) -> Result<Vec<Vec<f32>>, EmbedError> {
        control.check()?;
        self.1.with(
            self.model(),
            || OnnxEmbedder::load_edge(&self.0, self.2),
            |model| model.embed_crops_with_control(crops, control),
        )
    }
}
