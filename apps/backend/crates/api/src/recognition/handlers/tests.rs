#[cfg(test)]
mod optional_tests {
    use super::scan::required_with_optional;
    use crate::ApiResult;

    #[tokio::test]
    async fn failed_or_slow_ocr_does_not_delay_ready_scan_models() {
        let result = required_with_optional(async { Ok(42) }, async {
            Err::<Option<()>, _>(crate::busy())
        })
        .await
        .unwrap();
        assert_eq!(result, (42, None));
        let result = tokio::time::timeout(
            std::time::Duration::from_millis(50),
            required_with_optional(
                async { Ok(42) },
                std::future::pending::<ApiResult<Option<()>>>(),
            ),
        )
        .await
        .unwrap()
        .unwrap();
        assert_eq!(result, (42, None));
    }
}

#[cfg(test)]
mod document_budget_tests {
    use super::{
        DOCUMENT_COLD_BUDGET, DOCUMENT_WARM_BUDGET,
        scan::{DocumentTask, document_budget, settle_document},
    };
    use crate::AppState;
    use taphoa_recognition::ocr::DocumentSignal;

    fn slow_task(delay_ms: u64) -> Option<DocumentTask> {
        Some(tokio::task::spawn_blocking(move || {
            std::thread::sleep(std::time::Duration::from_millis(delay_ms));
            Ok(DocumentSignal {
                detected: true,
                score: 0.9,
                text_lines: 12,
                line_boxes: vec![],
            })
        }))
    }

    #[test]
    fn cold_detector_gets_a_larger_bounded_budget() {
        assert_eq!(document_budget(false), DOCUMENT_WARM_BUDGET);
        assert_eq!(document_budget(true), DOCUMENT_COLD_BUDGET);
        assert!(DOCUMENT_COLD_BUDGET > DOCUMENT_WARM_BUDGET);
        assert!(DOCUMENT_COLD_BUDGET <= std::time::Duration::from_secs(3));
    }

    #[tokio::test]
    async fn warm_budget_drops_a_slow_signal_but_cold_budget_waits() {
        let warm = settle_document(slow_task(200), document_budget(false)).await;
        assert!(!warm.detected);
        let cold = settle_document(slow_task(200), document_budget(true)).await;
        assert!(cold.detected);
        let fast = settle_document(slow_task(0), document_budget(false)).await;
        assert!(fast.detected);
    }

    #[tokio::test]
    async fn cold_state_reflects_local_ocr_holder_load() {
        let mut state = AppState::default();
        assert!(!state.document_detector_cold());
        state.models.ocr = Some(crate::model_holder::ModelHolder::new(
            "ocr",
            std::time::Duration::ZERO,
            || anyhow::bail!("not loadable in this test"),
        ));
        assert!(state.document_detector_cold());
    }
}
