use super::super::MAX_ROWS;
use super::super::ToolContext;
use super::super::ToolError;
use super::super::ToolKind;
use super::observe::{build_observe_output, confirm_live_card};
use crate::auth::Action;
use serde_json::json;
use std::collections::HashMap;
use uuid::Uuid;

use super::*;
use crate::{
    AppState,
    assistant::{Language, tools::Registry},
    auth::{Actor, Role},
};
use chrono::NaiveDate;

fn actor(role: Role, can_enroll: bool) -> Actor {
    Actor {
        member_id: Uuid::new_v4(),
        store_id: Uuid::new_v4(),
        clerk_user_id: "user_test".into(),
        clerk_session_id: "sess_test".into(),
        role,
        can_enroll,
    }
}

fn context(actor: Actor) -> ToolContext {
    ToolContext {
        state: AppState::default(),
        actor,
        today: NaiveDate::from_ymd_opt(2026, 12, 4).unwrap(),
        language: Language::Vi,
        thread_id: Uuid::new_v4(),
        message_id: Uuid::new_v4(),
        trace_id: None,
    }
}

fn det(
    detection_id: Uuid,
    proposal_id: Option<Uuid>,
    product_id: Option<Uuid>,
    name: Option<&str>,
    confidence: f64,
    match_class: &str,
    position: i16,
) -> ObservedDetection {
    ObservedDetection {
        detection_id,
        proposal_id,
        product_id,
        name: name.map(str::to_owned),
        price: product_id.map(|_| 10_000),
        confidence,
        match_class: match_class.into(),
        bbox: vec![0.1, 0.2, 0.3, 0.4],
        alternatives: Vec::new(),
        position,
    }
}

#[test]
fn observe_scan_schema_and_metadata_match_contract() {
    let tool = ObserveScan;
    assert_eq!(tool.name(), "observe_scan");
    assert_eq!(tool.kind(), ToolKind::Read);
    assert_eq!(tool.requires(), Some(Action::Sell));
    let schema = tool.parameters();
    assert_eq!(schema["type"], "object");
    assert_eq!(schema["additionalProperties"], false);
    assert_eq!(schema["required"], json!(["scan_id"]));
    assert_eq!(schema["properties"]["scan_id"]["format"], "uuid");
    assert_eq!(schema["properties"]["expected_count"]["type"], "integer");
    assert_eq!(schema["properties"]["expected_count"]["minimum"], 1);
    assert_eq!(schema["properties"]["expected_count"]["maximum"], MAX_ROWS);
}

#[test]
fn propose_cart_edit_schema_includes_select_top_n_and_expected_count() {
    let tool = ProposeCartEdit;
    assert_eq!(tool.kind(), ToolKind::Propose);
    assert_eq!(tool.requires(), Some(Action::Sell));
    let schema = tool.parameters();
    let ops = schema["properties"]["operation"]["enum"]
        .as_array()
        .unwrap();
    assert!(ops.contains(&json!("select_top_n")));
    assert_eq!(schema["properties"]["expected_count"]["minimum"], 1);
    assert_eq!(schema["properties"]["expected_count"]["maximum"], MAX_ROWS);
    let rules = schema["allOf"].as_array().unwrap();
    assert!(rules.iter().any(|rule| {
        rule["if"]["properties"]["operation"]["const"] == "select_top_n"
            && rule["then"]["required"] == json!(["expected_count"])
    }));
}

#[test]
fn rank_top_n_detections_orders_by_confidence_and_handles_bounds() {
    let p1 = Uuid::from_u128(1);
    let p2 = Uuid::from_u128(2);
    let p3 = Uuid::from_u128(3);
    let d_low = det(
        Uuid::from_u128(10),
        None,
        Some(p1),
        Some("A"),
        0.55,
        "matched",
        0,
    );
    let d_high = det(
        Uuid::from_u128(11),
        None,
        Some(p2),
        Some("B"),
        0.94,
        "matched",
        1,
    );
    let d_mid = det(
        Uuid::from_u128(12),
        None,
        Some(p3),
        Some("C"),
        0.78,
        "ambiguous",
        2,
    );
    let d_nan = det(
        Uuid::from_u128(13),
        None,
        None,
        None,
        f64::NAN,
        "unknown",
        3,
    );

    let input = vec![d_low.clone(), d_high.clone(), d_mid.clone(), d_nan.clone()];

    let (selected, excluded) = rank_top_n_detections(&input, 2);
    assert_eq!(selected.len(), 2);
    assert_eq!(excluded.len(), 2);
    assert_eq!(selected[0].detection_id, d_high.detection_id);
    assert_eq!(selected[1].detection_id, d_mid.detection_id);
    assert_eq!(excluded[0].detection_id, d_low.detection_id);
    assert_eq!(excluded[1].detection_id, d_nan.detection_id);
    assert_eq!(excluded[1].confidence, 0.0);

    let (zero_sel, zero_exc) = rank_top_n_detections(&input, 0);
    assert!(zero_sel.is_empty());
    assert_eq!(zero_exc.len(), 4);

    let (over_sel, over_exc) = rank_top_n_detections(&input, 10);
    assert_eq!(over_sel.len(), 4);
    assert!(over_exc.is_empty());

    let (empty_sel, empty_exc) = rank_top_n_detections(&[], 3);
    assert!(empty_sel.is_empty());
    assert!(empty_exc.is_empty());
}

#[test]
fn rank_top_n_detections_tie_breaking_is_deterministic() {
    let p1 = Uuid::from_u128(101);
    let p2 = Uuid::from_u128(102);
    let d_ambig_first = det(
        Uuid::from_u128(1),
        Some(Uuid::from_u128(10)),
        Some(p1),
        Some("Ambig"),
        0.85,
        "ambiguous",
        0,
    );
    let d_matched_later_pos = det(
        Uuid::from_u128(3),
        Some(Uuid::from_u128(12)),
        Some(p2),
        Some("Matched pos 2"),
        0.85,
        "matched",
        2,
    );
    let d_matched_earlier_pos = det(
        Uuid::from_u128(2),
        Some(Uuid::from_u128(11)),
        Some(p1),
        Some("Matched pos 1"),
        0.85,
        "matched",
        1,
    );
    let d_matched_same_pos_higher_id = det(
        Uuid::from_u128(9),
        Some(Uuid::from_u128(13)),
        Some(p2),
        Some("Matched pos 1 id 9"),
        0.85,
        "matched",
        1,
    );

    let (selected, excluded) = rank_top_n_detections(
        &[
            d_ambig_first.clone(),
            d_matched_later_pos.clone(),
            d_matched_same_pos_higher_id.clone(),
            d_matched_earlier_pos.clone(),
        ],
        2,
    );
    assert_eq!(selected[0].detection_id, d_matched_earlier_pos.detection_id);
    assert_eq!(
        selected[1].detection_id,
        d_matched_same_pos_higher_id.detection_id
    );
    assert_eq!(excluded[0].detection_id, d_matched_later_pos.detection_id);
    assert_eq!(excluded[1].detection_id, d_ambig_first.detection_id);
}

#[test]
fn map_observed_rows_and_build_observe_output_populate_fields_and_live_card() {
    let scan_id = Uuid::new_v4();
    let prod_a = Uuid::from_u128(201);
    let prod_b = Uuid::from_u128(202);
    let prod_alt = Uuid::from_u128(203);
    let catalog = HashMap::from([
        (prod_a, (Some("Coca-Cola 330ml".into()), 10_000)),
        (prod_b, (Some("Mì Hảo Hảo".into()), 5_000)),
        (prod_alt, (Some("Pepsi 330ml".into()), 10_000)),
    ]);

    let rows = vec![
        ObservedDetectionRow {
            detection_id: Uuid::from_u128(301),
            proposal_id: Some(Uuid::from_u128(401)),
            position: 0,
            bbox: vec![0.1, 0.1, 0.2, 0.3],
            score: 0.91,
            match_class: "ambiguous".into(),
            candidates: json!([
                {"product_id": prod_b, "similarity": 0.72},
                {"product_id": prod_alt, "similarity": 0.68}
            ]),
            candidate_features: None,
            product_id: Some(prod_b),
            product_name: Some("Mì Hảo Hảo".into()),
            product_price: Some(5_000),
        },
        ObservedDetectionRow {
            detection_id: Uuid::from_u128(302),
            proposal_id: Some(Uuid::from_u128(402)),
            position: 1,
            bbox: vec![0.4, 0.2, 0.2, 0.3],
            score: 0.88,
            match_class: "matched".into(),
            candidates: json!([]),
            candidate_features: Some(json!([
                {"product_id": prod_a, "visual_similarity": 0.96}
            ])),
            product_id: None,
            product_name: None,
            product_price: None,
        },
        ObservedDetectionRow {
            detection_id: Uuid::from_u128(303),
            proposal_id: None,
            position: 2,
            bbox: vec![0.7, 0.2, 0.2, 0.2],
            score: 0.40,
            match_class: "unknown".into(),
            candidates: json!([{"product_id": prod_alt, "similarity": 0.31}]),
            candidate_features: None,
            product_id: None,
            product_name: None,
            product_price: None,
        },
    ];

    let detections = map_observed_rows(rows, &catalog);
    let ask_out = build_observe_output(scan_id, detections.clone(), None);
    assert_eq!(ask_out.rows, 3);
    assert_eq!(ask_out.data["detection_count"], 3);
    let returned = ask_out.data["detections"].as_array().unwrap();
    // Ordered descending by confidence: 0.96 > 0.72 > 0.31
    assert_eq!(returned[0]["product_id"], json!(prod_a));
    assert_eq!(returned[0]["name"], "Coca-Cola 330ml");
    assert_eq!(returned[0]["price"], 10_000);
    assert_eq!(returned[0]["confidence"], 0.96);
    assert_eq!(returned[1]["product_id"], json!(prod_b));
    assert_eq!(
        returned[1]["alternatives"][0]["product_id"],
        json!(prod_alt)
    );
    assert_eq!(returned[1]["alternatives"][0]["name"], "Pepsi 330ml");
    assert!(returned[2]["product_id"].is_null());
    assert_eq!(returned[2]["match_class"], "unknown");
    assert_eq!(returned[2]["alternatives"].as_array().unwrap().len(), 1);

    let ask_card = &ask_out.data["live_card"];
    assert_eq!(ask_card["kind"], "ask_count");
    assert_eq!(ask_card["auto_dismiss"], true);
    assert!(!ask_card["prompt"].as_str().unwrap().is_empty());
    assert!(!ask_card["tts_reply"].as_str().unwrap().is_empty());
    let opts = ask_card["options"].as_array().unwrap();
    let values: Vec<&str> = opts.iter().map(|o| o["value"].as_str().unwrap()).collect();
    assert_eq!(values, ["1", "2", "3", "4", "5+"]);

    let top_out = build_observe_output(scan_id, detections, Some(2));
    assert_eq!(top_out.data["expected_count"], 2);
    assert_eq!(top_out.data["selected_count"], 2);
    assert_eq!(
        top_out.data["selected_detections"]
            .as_array()
            .unwrap()
            .len(),
        2
    );
    assert_eq!(
        top_out.data["excluded_detections"]
            .as_array()
            .unwrap()
            .len(),
        1
    );
    assert_eq!(top_out.data["live_card"]["kind"], "detected_list");
    assert_eq!(top_out.data["live_card"]["auto_dismiss"], true);
    let confirm_card = confirm_live_card("Giữ 2 món.");
    assert_eq!(confirm_card.kind, LiveCardKind::Confirm);
    assert!(confirm_card.auto_dismiss);
    assert_eq!(confirm_card.options[0].value, "confirm");
    assert_eq!(confirm_card.options[1].value, "cancel");
}

#[tokio::test]
async fn observe_scan_and_select_top_n_enforce_rbac_validation_and_store_scope() {
    assert!(OBSERVE_SCAN_SQL.contains("s.store_id = $1"));
    assert!(OBSERVE_SCAN_SQL.contains("d.store_id = s.store_id"));
    assert!(OBSERVE_SCAN_SQL.contains("o.store_id = s.store_id"));
    assert!(OBSERVE_SCAN_SQL.contains("p.store_id = s.store_id"));

    let registry = Registry::standard();
    for role in [Role::Seller, Role::Lead] {
        let specs = registry.specs_for(&actor(role, false));
        assert!(specs.iter().any(|s| s.name == "observe_scan"));
        assert!(specs.iter().any(|s| s.name == "propose_cart_edit"));
    }

    // Seller without can_enroll is denied enrollment, while observe_scan is allowed to proceed
    // past RBAC to argument validation.
    let seller_ctx = context(actor(Role::Seller, false));
    assert_eq!(
        registry
            .run(
                &seller_ctx,
                "enroll_from_voice_instruction",
                json!({"name": "Nước", "price": 5000})
            )
            .await
            .unwrap_err(),
        ToolError::Denied
    );
    for bad in [
        json!({}),
        json!({"scan_id": Uuid::new_v4(), "expected_count": 0}),
        json!({"scan_id": Uuid::new_v4(), "expected_count": MAX_ROWS + 1}),
        json!({"scan_id": Uuid::new_v4(), "extra": true}),
    ] {
        assert!(
            matches!(
                registry.run(&seller_ctx, "observe_scan", bad.clone()).await,
                Err(ToolError::InvalidArguments(_))
            ),
            "expected invalid arguments for {bad}"
        );
    }
    for bad_edit in [
        json!({"scan_id": Uuid::new_v4(), "operation": "select_top_n"}),
        json!({"scan_id": Uuid::new_v4(), "operation": "select_top_n", "expected_count": 0}),
        json!({"scan_id": Uuid::new_v4(), "operation": "select_top_n", "expected_count": MAX_ROWS + 1}),
    ] {
        assert!(
            matches!(
                registry
                    .run(&seller_ctx, "propose_cart_edit", bad_edit.clone())
                    .await,
                Err(ToolError::InvalidArguments(_))
            ),
            "expected invalid arguments for {bad_edit}"
        );
    }

    // Valid arguments reach DB pool (no pool in unit test AppState -> Failed, not Denied/InvalidArguments).
    assert!(matches!(
        registry
            .run(
                &seller_ctx,
                "observe_scan",
                json!({"scan_id": Uuid::new_v4(), "expected_count": 2})
            )
            .await,
        Err(ToolError::Failed(_))
    ));
}
