//! Fit one unit prototype without changing the embedding space used by other SKUs.
use crate::{
    provider::Provider,
    wire::{FinetuneStoreRequest, FinetuneStoreResponse},
};
use ort::{session::Session, value::TensorRef};

#[derive(Debug, thiserror::Error)]
pub enum FinetuneError {
    #[error("{0}")]
    Invalid(&'static str),
    #[error("{0}")]
    Inference(String),
}

pub struct PrototypeFitter {
    provider: Provider,
    scorer: Option<Session>,
}

impl PrototypeFitter {
    pub fn new(provider: Provider) -> Self {
        Self {
            provider,
            scorer: None,
        }
    }

    pub fn fit(
        &mut self,
        mut request: FinetuneStoreRequest,
    ) -> Result<FinetuneStoreResponse, FinetuneError> {
        let dim = request.dim;
        if !(1..=crate::edge::MAX_EMBEDDING_DIM).contains(&dim)
            || !(3..=15).contains(&request.positives.len())
            || request.negatives.len() > 20
            || !(0.0..=1.0).contains(&request.min_threshold)
        {
            return Err(FinetuneError::Invalid(
                "invalid fitting dimensions, sample counts or threshold",
            ));
        }
        for vector in request.positives.iter_mut().chain(&mut request.negatives) {
            if vector.len() != dim || !normalize(vector) {
                return Err(FinetuneError::Invalid(
                    "expected finite, nonzero fitting embeddings",
                ));
            }
        }

        let mut center = sum(&request.positives, dim);
        if !normalize(&mut center) {
            center.clone_from(&request.positives[0]);
        }
        let mut negatives = sum(&request.negatives, dim);
        let mut candidates = vec![center.clone()];
        if normalize(&mut negatives) {
            for weight in [0.05, 0.10, 0.20, 0.35] {
                let mut adjusted: Vec<_> = center
                    .iter()
                    .zip(&negatives)
                    .map(|(positive, negative)| positive - weight * negative)
                    .collect();
                if normalize(&mut adjusted) {
                    candidates.push(adjusted);
                }
            }
        }

        let positive_count = request.positives.len();
        let mut samples = request.positives;
        samples.append(&mut request.negatives);
        let scores = self.score(&samples, &candidates, dim)?;
        let mut best = (0, f32::NEG_INFINITY, 0.0);
        let mut baseline_positive = 0.0;
        for index in 0..candidates.len() {
            let scores = scores
                .chunks_exact(candidates.len())
                .map(|row| row[index].clamp(-1.0, 1.0));
            let mut positive = scores.clone().take(positive_count).collect::<Vec<_>>();
            positive.sort_unstable_by(f32::total_cmp);
            let positive = positive[(positive_count - 1) / 5];
            if index == 0 {
                baseline_positive = positive;
            }
            let negative = scores.skip(positive_count).reduce(f32::max);
            let margin = negative.map_or(positive, |negative| positive - negative);
            // Favor separation while retaining the low-scoring true views of the SKU.
            if margin > best.1 && positive >= baseline_positive - 0.03 {
                let threshold = negative.map_or(positive - 0.08, |negative| {
                    ((positive + negative) * 0.5).max(negative + 0.02)
                });
                best = (index, margin, threshold);
            }
        }

        Ok(FinetuneStoreResponse {
            model_key: request.model_key,
            dim,
            prototype: candidates.swap_remove(best.0),
            accept_threshold: best.2.clamp(request.min_threshold, 1.0),
            provider: self.provider.name().into(),
        })
    }

    fn score(
        &mut self,
        samples: &[Vec<f32>],
        candidates: &[Vec<f32>],
        dim: usize,
    ) -> Result<Vec<f32>, FinetuneError> {
        if self.provider == Provider::Cpu {
            return Ok(samples
                .iter()
                .flat_map(|sample| {
                    candidates
                        .iter()
                        .map(|candidate| sample.iter().zip(candidate).map(|(a, b)| a * b).sum())
                })
                .collect());
        }
        if self.scorer.is_none() {
            self.scorer = Some(scorer(self.provider).map_err(FinetuneError::Inference)?);
        }
        score_onnx(
            self.scorer.as_mut().expect("initialized above"),
            samples,
            candidates,
            dim,
        )
        .map_err(FinetuneError::Inference)
    }
}

fn scorer(provider: Provider) -> Result<Session, String> {
    let environment = crate::ort_environment()?;
    let builder = provider.configure(Session::builder(&environment).map_err(|e| e.to_string())?)?;
    let mut builder = if provider == Provider::Cpu {
        builder
    } else {
        builder
            .with_disable_cpu_fallback()
            .map_err(|e| e.to_string())?
    };
    // ONNX opset 13 MatMul, with symbolic input shapes [n,d] and [d,k].
    builder
        .commit_from_memory(include_bytes!("finetune_scores.onnx"))
        .map_err(|e| e.to_string())
}

fn score_onnx(
    session: &mut Session,
    samples: &[Vec<f32>],
    candidates: &[Vec<f32>],
    dim: usize,
) -> Result<Vec<f32>, String> {
    let rows: Vec<_> = samples.iter().flatten().copied().collect();
    let cols: Vec<_> = (0..dim)
        .flat_map(|d| candidates.iter().map(move |candidate| candidate[d]))
        .collect();
    let output = session.run(ort::inputs![
        "samples" => TensorRef::from_array_view(([samples.len(), dim], rows.as_slice())).map_err(|e| e.to_string())?,
        "prototypes" => TensorRef::from_array_view(([dim, candidates.len()], cols.as_slice())).map_err(|e| e.to_string())?,
    ]).map_err(|e| e.to_string())?;
    let (_, scores) = output["scores"]
        .try_extract_tensor::<f32>()
        .map_err(|e| e.to_string())?;
    if scores.len() != samples.len() * candidates.len()
        || scores.iter().any(|score| !score.is_finite())
    {
        return Err("invalid prototype similarity scores".into());
    }
    Ok(scores.to_vec())
}

fn sum(vectors: &[Vec<f32>], dim: usize) -> Vec<f32> {
    let mut total = vec![0.0; dim];
    for vector in vectors {
        for (total, value) in total.iter_mut().zip(vector) {
            *total += *value;
        }
    }
    total
}

fn normalize(vector: &mut [f32]) -> bool {
    let norm = vector
        .iter()
        .map(|&value| f64::from(value).powi(2))
        .sum::<f64>()
        .sqrt();
    if !norm.is_finite() || norm == 0.0 {
        return false;
    }
    for value in vector {
        *value = (f64::from(*value) / norm) as f32;
    }
    true
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn separates_close_negatives_and_retains_true_views() {
        let mut positive = vec![0.0; 384];
        positive[0] = 1.0;
        let mut negative = vec![0.0; 384];
        negative[0] = 0.9;
        negative[1] = 0.19_f32.sqrt();
        let fit = PrototypeFitter::new(Provider::Cpu)
            .fit(FinetuneStoreRequest {
                model_key: "test".into(),
                dim: 384,
                positives: vec![positive; 15],
                negatives: vec![negative.clone()],
                min_threshold: 0.65,
            })
            .unwrap();
        let true_score = fit.prototype[0];
        let impostor_score: f32 = fit.prototype.iter().zip(negative).map(|(a, b)| a * b).sum();
        assert!(true_score >= 0.97 && true_score - impostor_score > 0.15);
        assert!(impostor_score < fit.accept_threshold && fit.accept_threshold < true_score);
    }

    #[test]
    #[ignore = "requires an ONNX Runtime dynamic library"]
    fn onnx_scorer_matches_the_cpu_dot_products() {
        if !std::env::var_os("ORT_DYLIB_PATH")
            .is_some_and(|path| std::path::Path::new(&path).is_file())
        {
            eprintln!("SKIP ONNX scorer: set ORT_DYLIB_PATH to an ONNX Runtime library file");
            return;
        }
        let provider = Provider::from_env().unwrap();
        let mut session = scorer(provider).unwrap();
        let scores = score_onnx(
            &mut session,
            &[vec![1.0, 0.0], vec![0.6, 0.8]],
            &[vec![0.0, 1.0]],
            2,
        )
        .unwrap();
        assert_eq!(scores, [0.0, 0.8]);
    }
}
