use super::super::Language;
use super::super::model::{ChatMessage, ChatRole, ToolCall, Usage};
use super::super::tools::ToolKind;
use super::context::{mark_previous_turn, render_prompt};
use super::guard::trim_tool_results;
use super::guard::{data_is_empty, no_data_text, ungrounded_text};
use crate::auth::{Actor, Role};
use chrono::{NaiveDate, Utc};
use serde_json::{Value, json};
use std::time::Duration;
use uuid::Uuid;

use super::super::grounding::numbers;
use super::*;

fn contains_store_numbers(text: &str) -> bool {
    !numbers(text, true).is_empty()
}
fn actor() -> Actor {
    Actor {
        store_id: Uuid::new_v4(),
        member_id: Uuid::new_v4(),
        clerk_user_id: "user_test".into(),
        clerk_session_id: "sess_test".into(),
        role: Role::Lead,
        can_enroll: true,
    }
}
#[test]
fn prompts_render_date_role_language_context_and_version() {
    for (language, weekday, role) in [
        (Language::Vi, "Thứ Ba", "Chủ cửa hàng"),
        (Language::En, "Tuesday", "Store owner"),
    ] {
        let prompt = render_prompt(
            "Cửa hàng {role}",
            Role::Lead,
            NaiveDate::from_ymd_opt(2026, 2, 17).unwrap(),
            language,
            Some(&json!({"screen":"camera","receipt_id":Uuid::nil(),"image_id":Uuid::nil()})),
        );
        assert!(prompt.starts_with(&format!("<!-- prompt-version: {PROMPT_VERSION} -->")));
        assert!(prompt.contains(&format!("[đính kèm ảnh {}] (image_id)", Uuid::nil())));
        assert!(prompt.contains(&format!("[đính kèm hóa đơn {}] (receipt_id)", Uuid::nil())));
        let rules = if language == Language::Vi {
            [
                "Luôn gọi công cụ để lấy số liệu trước khi trả lời câu hỏi về cửa hàng; không trả lời số liệu từ trí nhớ.",
                "Tuần bắt đầu từ thứ Hai.",
                "Nếu công cụ báo không có quyền, nói lịch sự rằng vai trò của bạn không xem được dữ liệu đó.",
            ]
        } else {
            [
                "Always call tools to retrieve figures before answering questions about the store; never answer figures from memory.",
                "Weeks start on Monday.",
                "If a tool reports permission denied, politely explain that your role cannot view those data.",
            ]
        };
        for rule in rules {
            assert!(prompt.contains(rule), "{rule}: {prompt}");
        }

        for text in [
            "2026-02-17",
            weekday,
            role,
            "camera",
            language.as_str(),
            "receipt_id",
            "Cửa hàng {role}",
            "propose_*",
        ] {
            assert!(prompt.contains(text), "{text}: {prompt}");
        }
    }
}
#[test]
fn routing_guidance_and_relative_dates_are_explicit() {
    for language in [Language::Vi, Language::En] {
        let prompt = render_prompt(
            "Cửa hàng",
            Role::Lead,
            NaiveDate::from_ymd_opt(2026, 10, 20).unwrap(),
            language,
            None,
        );
        for tool in [
            "get_recognition_health",
            "observe_scan",
            "propose_cart_edit",
            "get_member_activity",
            "get_sales_summary",
            "get_restock_plan",
        ] {
            assert!(prompt.contains(tool), "{tool}");
        }
        assert!(prompt.contains("yesterday): 2026-10-19"));
        assert!(prompt.contains(if language == Language::Vi {
            "Không trả lời nội dung ngoài phạm vi"
        } else {
            "Do not answer the unrelated question"
        }));
    }
}
fn tool_record(kind: ToolKind, ok: bool, data: &Value) -> ToolRecord {
    ToolRecord {
        span_id: String::new(),
        name: "t".into(),
        call_id: "c".into(),
        kind: Some(kind),
        args: Value::Null,
        ok,
        denied: false,
        rows: 0,
        empty: ok && data_is_empty(data),
        latency: Duration::ZERO,
        summary_vi: String::new(),
    }
}
#[test]
fn data_without_rows_or_nonzero_figures_is_empty() {
    assert!(data_is_empty(&json!({"items":[]})));
    assert!(data_is_empty(
        &json!({"from":"2026-10-26","totals":{"revenue_dong":0,"sale_count":0},"groups":[]})
    ));
    assert!(!data_is_empty(
        &json!({"items":[{"name":"Mì","price_dong":7000}]})
    ));
    assert!(!data_is_empty(&json!({"totals":{"revenue_dong":15000}})));
}
#[test]
fn a_dropped_answer_after_empty_reads_says_there_is_no_data() {
    let mut r = record_with("Giá món X?", vec![]);
    r.tools = vec![tool_record(ToolKind::Read, true, &json!({"items":[]}))];
    assert_eq!(guard_text(&r, Language::Vi), no_data_text(Language::Vi));
    assert_eq!(guard_text(&r, Language::En), no_data_text(Language::En));
    assert!(!no_data_text(Language::Vi).contains("thử hỏi lại"));
}
#[test]
fn a_dropped_answer_keeps_the_retry_text_for_real_failures_and_real_data() {
    let none = record_with("Doanh thu?", vec![]);
    assert_eq!(
        guard_text(&none, Language::Vi),
        ungrounded_text(Language::Vi)
    );
    let mut failed = record_with("Doanh thu?", vec![]);
    failed.tools = vec![tool_record(ToolKind::Read, false, &Value::Null)];
    assert_eq!(
        guard_text(&failed, Language::Vi),
        ungrounded_text(Language::Vi)
    );
    let mut found = record_with("Doanh thu?", vec![]);
    found.tools = vec![
        tool_record(ToolKind::Read, true, &json!({"items":[]})),
        tool_record(
            ToolKind::Read,
            true,
            &json!({"totals":{"revenue_dong":15000}}),
        ),
    ];
    assert_eq!(
        guard_text(&found, Language::Vi),
        ungrounded_text(Language::Vi)
    );
    let mut propose = record_with("Đổi giá", vec![]);
    propose.tools = vec![tool_record(ToolKind::Propose, true, &json!({}))];
    assert_eq!(
        guard_text(&propose, Language::Vi),
        ungrounded_text(Language::Vi)
    );
}
#[test]
fn invented_read_arguments_do_not_validate_the_reply() {
    let r = record_with(
        "Doanh thu?",
        vec![ChatMessage::assistant(
            None,
            vec![ToolCall {
                id: "c1".into(),
                name: "get_sales_summary".into(),
                arguments: r#"{"revenue_dong":99999}"#.into(),
            }],
        )],
    );
    assert!(has_ungrounded_number(&r, "99.999 ₫"));
}
#[test]
fn numbers_normalize_money_formats() {
    for text in [
        "150.000 ₫",
        "150000",
        "150k",
        "150 nghìn",
        "150,000 đồng",
        "0,15 triệu",
        "0.15tr",
        "150 ngàn",
    ] {
        assert_eq!(numbers(text, false), [150_000], "{text}");
    }
    assert_eq!(numbers("1,5 triệu và 2 tr", true), [1_500_000, 2_000_000]);
    assert_eq!(numbers("Ngày 26/10/2026 bán 7 đơn", true), [7]);
    assert!(numbers("Ngày 26/10/2026", false).is_empty());
    assert_eq!(numbers("1.234.000 ₫", true), [1_234_000]);
}
fn record_with(input: &str, transcript: Vec<ChatMessage>) -> TurnRecord {
    TurnRecord {
        span_id: None,
        input: input.into(),
        context: None,
        latency: Duration::ZERO,
        actor: actor(),
        today: NaiveDate::from_ymd_opt(2026, 10, 26).unwrap(),
        language: Language::Vi,
        prompt_version: PROMPT_VERSION,
        thread_id: Uuid::new_v4(),
        message_id: Uuid::new_v4(),
        trace_id: String::new(),
        eval: None,
        attempts: vec![],
        tools: vec![],
        content: String::new(),
        transcript,
        tool_calls: vec![],
        cards: vec![],
        model: None,
        usage: Usage::default(),
        error: None,
        grounding_retry: false,
    }
}
#[test]
fn grounding_is_per_number() {
    let propose = vec![
        ChatMessage::assistant(
            None,
            vec![ToolCall {
                id: "c1".into(),
                name: "propose_expense".into(),
                arguments: r#"{"amount":150000,"note":"tiền điện"}"#.into(),
            }],
        ),
        ChatMessage::tool("c1", r#"{"data":{"status":"proposed"},"summary_vi":"ok"}"#),
    ];
    let r = record_with("Hãy đề xuất chi phí tiền điện 150000 đồng", propose);
    assert!(!has_ungrounded_number(&r, "Đã đề xuất 150.000 ₫"));
    assert!(has_ungrounded_number(&r, "Đã đề xuất 200.000 ₫"));
    let none = record_with("Hôm nay cửa hàng bán được bao nhiêu tiền?", vec![]);
    assert!(has_ungrounded_number(&none, "Hôm nay bán 0 ₫ (0 đơn)"));
    assert!(!has_ungrounded_number(&none, "Xin chào, 26/10/2026"));
    let read = record_with(
        "doanh thu?",
        vec![ChatMessage::tool(
            "c1",
            r#"{"data":{"total":1234000,"orders":"7"},"summary_vi":"x"}"#,
        )],
    );
    assert!(!has_ungrounded_number(
        &read,
        "Doanh thu 1.234.000 ₫ từ 7 đơn"
    ));
    let user = record_with("Tôi có 42 chai nước", vec![]);
    assert!(!has_ungrounded_number(&user, "Bạn có 42 chai nước"));
}
#[test]
fn text_form_tool_calls_become_tool_calls() {
    let known = |n: &str| n == "get_sales_summary";
    let calls = parse_text_tool_calls(
        r#"[[{"name":"get_sales_summary","parameters":{}}]]"#,
        &known,
        0,
    )
    .unwrap();
    assert_eq!(calls.len(), 1);
    assert_eq!(calls[0].id, "text_call_1");
    assert_eq!(calls[0].name, "get_sales_summary");
    assert_eq!(calls[0].arguments, "{}");
    let calls = parse_text_tool_calls(
        r#" {"name":"get_sales_summary","arguments":{"day":"today"}} "#,
        &known,
        2,
    )
    .unwrap();
    assert_eq!(calls[0].id, "text_call_3");
    assert_eq!(calls[0].arguments, r#"{"day":"today"}"#);
    for no in [
        "",
        "Xin chào",
        r#"[{"name":"unknown","parameters":{}}]"#,
        r#"[{"name":"get_sales_summary"}]"#,
        r#"[{"name":"get_sales_summary","parameters":{}}, 3]"#,
        "[1, 2",
    ] {
        assert!(parse_text_tool_calls(no, &known, 0).is_none(), "{no}");
    }
}
#[test]
fn store_numbers_are_detected_and_plain_text_is_not() {
    for yes in [
        "Hôm nay bán 0 ₫ (0 đơn)",
        "Bạn có 3 chai nước",
        "Doanh thu 1.234.000 ₫",
        "Còn 12 sản phẩm",
        "5 VND",
        "Tồn kho 42",
        "2 lon bia",
        "Ngày 26/10/2026 bán 7 đơn",
        "5 đồng",
        "Có 4 gói",
        "Sold 0 ₫",
    ] {
        assert!(contains_store_numbers(yes), "{yes}");
    }
    for no in [
        "",
        "Xin chào! Mình giúp được gì cho cửa hàng?",
        "Ngày 26/10/2026",
        "Từ 1-9-2026 đến 30/10/2026",
        "Làm theo 3 bước sau",
        "Chọn 1 để xem, 2 để sửa",
        "Hello, how can I help?",
    ] {
        assert!(!contains_store_numbers(no), "{no}");
    }
}
#[test]
fn previous_turn_tool_results_are_labelled_and_other_messages_untouched() {
    assert_eq!(
        mark_previous_turn(ChatMessage::tool("c", r#"{"total":0}"#)),
        ChatMessage::tool("c", r#"{"from_previous_turn":true,"data":{"total":0}}"#)
    );
    let raw = ChatMessage::tool("c", "not json");
    let wrapped: Value =
        serde_json::from_str(mark_previous_turn(raw).content.as_deref().unwrap()).unwrap();
    assert_eq!(
        wrapped,
        json!({"from_previous_turn":true,"data":"not json"})
    );
    let user = ChatMessage::user("hi");
    assert_eq!(mark_previous_turn(user.clone()), user);
}
#[test]
fn trimming_omits_oldest_tool_results_and_preserves_roles_and_ids() {
    let mut messages = vec![
        ChatMessage::system("rules"),
        ChatMessage::tool("old", "x".repeat(20000)),
        ChatMessage::tool("new", "y".repeat(10000)),
        ChatMessage::user("question"),
    ];
    trim_tool_results(&mut messages, false);
    assert_eq!(messages[1], ChatMessage::tool("old", r#"{"omitted":true}"#));
    assert_eq!(messages[2].content.as_ref().unwrap().len(), 10000);
    assert_eq!(messages[0], ChatMessage::system("rules"));
    trim_tool_results(&mut messages, true);
    assert_eq!(messages[2], ChatMessage::tool("new", r#"{"omitted":true}"#));
}
#[test]
fn context_keeps_twenty_rows_replays_transcript_and_places_action_note_last() {
    let mut history: Vec<_> = (0..22)
        .map(|i| HistoryMessage {
            role: "user".into(),
            content: format!("question {i}"),
            attachments: json!([]),
            transcript: json!([]),
            created_at: Utc::now(),
        })
        .collect();
    history[3] = HistoryMessage {
        role: "assistant".into(),
        content: "reply".into(),
        attachments: json!([]),
        transcript: json!([
            ChatMessage::assistant(
                None,
                vec![ToolCall {
                    id: "c".into(),
                    name: "a".into(),
                    arguments: "{}".into()
                }]
            ),
            ChatMessage::tool("c", r#"{"value":1}"#),
            ChatMessage::assistant(Some("reply".into()), vec![])
        ]),
        created_at: Utc::now(),
    };
    let messages = build_context(
        "Store",
        &actor(),
        NaiveDate::from_ymd_opt(2026, 2, 17).unwrap(),
        Language::Vi,
        None,
        history,
        vec![
            ("Chi thử".into(), "done".into()),
            ("Mời".into(), "rejected".into()),
        ],
    );
    assert_eq!(messages[1], ChatMessage::user("question 2"));
    assert!(
        !messages
            .iter()
            .any(|m| m.content.as_deref() == Some("question 1"))
    );
    assert_eq!(
        messages
            .iter()
            .filter(|m| m.content.as_deref() == Some("reply"))
            .count(),
        1
    );
    assert!(
        messages.iter().any(
            |m| m.role == ChatRole::Tool && m.content.as_deref() == Some(r#"{"omitted":true}"#)
        )
    );
    let last = messages.last().unwrap();
    assert_eq!(last.role, ChatRole::System);
    assert!(
        last.content
            .as_ref()
            .unwrap()
            .contains("Chi thử đã được xác nhận")
    );
    assert!(last.content.as_ref().unwrap().contains("Mời bị từ chối"));
}
