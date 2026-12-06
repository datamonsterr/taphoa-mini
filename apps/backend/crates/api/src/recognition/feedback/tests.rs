use super::*;

fn id(value: u128) -> Uuid {
    Uuid::from_u128(value)
}

fn event(value: u128, revision: i32, proposal: Option<u128>, op: FeedbackOp) -> FeedbackEvent {
    FeedbackEvent {
        event_id: id(value),
        store_id: id(100),
        scan_id: id(101),
        proposal_id: proposal.map(id),
        cart_id: Some(id(102)),
        cart_revision: revision,
        sale_id: None,
        actor_id: id(103),
        source: FeedbackSource::UiEdit,
        op,
        reason: None,
        from_product_id: None,
        to_product_id: None,
        bbox: None,
        weight: op.weight(),
        target_event_id: None,
        created_at: DateTime::<Utc>::UNIX_EPOCH,
        expires_at: DateTime::<Utc>::UNIX_EPOCH,
    }
}

fn label_ids(events: &[FeedbackEvent]) -> Vec<Uuid> {
    resolve_effective_feedback(events)
        .into_iter()
        .map(|label| label.event.event_id)
        .collect()
}

#[test]
fn canonical_weights_cover_every_operation() {
    use FeedbackOp::*;
    assert_eq!(
        [
            SwapSku,
            RemoveFp,
            AddMissed,
            Undo,
            CheckoutConfirm,
            CheckoutVoid
        ]
        .map(FeedbackOp::weight),
        [1.0, 1.0, 1.0, 0.0, 0.1, 0.0]
    );
}

#[test]
fn resolves_offline_edits_in_revision_time_and_id_order() {
    use FeedbackOp::*;
    let mut delayed = event(9, 1, Some(1), SwapSku);
    delayed.created_at += chrono::TimeDelta::seconds(3);
    let mut same_revision = event(4, 2, Some(1), SwapSku);
    same_revision.created_at += chrono::TimeDelta::seconds(1);
    let mut removed = event(5, 2, Some(1), RemoveFp);
    removed.created_at = same_revision.created_at;
    let earlier_time = event(10, 2, Some(1), SwapSku);
    let mut missed = event(6, 3, None, AddMissed);
    missed.bbox = Some(vec![0.1, 0.2, 0.3, 0.4]);
    let mut other_bbox = event(7, 3, None, AddMissed);
    other_bbox.bbox = Some(vec![0.2, 0.2, 0.3, 0.4]);
    let mut other_scan = event(8, 3, Some(1), SwapSku);
    other_scan.scan_id = id(200);
    let mut events = [
        missed,
        delayed,
        removed,
        same_revision,
        earlier_time,
        other_scan,
        other_bbox,
    ];

    assert_eq!(label_ids(&events), [id(5), id(6), id(7), id(8)]);
    events.reverse();
    assert_eq!(label_ids(&events), [id(5), id(6), id(7), id(8)]);
}

#[test]
fn targeted_and_implicit_undos_restore_the_previous_edit() {
    use FeedbackOp::*;
    let first = event(1, 1, Some(1), SwapSku);
    let middle = event(2, 2, Some(1), SwapSku);
    let last = event(3, 3, Some(1), RemoveFp);
    let mut targeted = event(4, 4, None, Undo);
    targeted.target_event_id = Some(middle.event_id);
    let mut mistargeted = event(5, 5, Some(2), Undo);
    mistargeted.target_event_id = Some(last.event_id);
    let implicit = event(6, 6, Some(1), Undo);
    let mut events = vec![targeted, last, middle, first, mistargeted];

    assert_eq!(label_ids(&events), [id(3)]);
    events.push(implicit);
    assert_eq!(label_ids(&events), [id(1)]);
    events.push(event(7, 7, Some(1), Undo));
    assert!(label_ids(&events).is_empty());
}

#[test]
fn carts_keep_independent_histories_for_the_same_proposal_and_bbox() {
    use FeedbackOp::*;
    let first = event(1, 1, Some(1), RemoveFp);
    let mut other = event(2, 2, Some(1), SwapSku);
    other.cart_id = Some(id(202));
    let mut targeted = event(3, 3, None, Undo);
    targeted.cart_id = other.cart_id;
    targeted.target_event_id = Some(first.event_id);

    let mut missed = event(4, 1, None, AddMissed);
    missed.bbox = Some(vec![0.1, 0.2, 0.3, 0.4]);
    let mut implicit = event(5, 2, None, Undo);
    implicit.cart_id = other.cart_id;
    implicit.bbox = missed.bbox.clone();

    assert_eq!(
        label_ids(&[first, other, targeted, missed, implicit]),
        [id(1), id(4), id(2)]
    );
}

#[test]
fn checkout_void_removes_weak_credit_and_preserves_explicit_feedback() {
    use FeedbackOp::*;
    let explicit = event(1, 1, Some(1), SwapSku);
    let mut first_sale = event(2, 2, Some(1), CheckoutConfirm);
    first_sale.sale_id = Some(id(200));
    let mut weak = event(3, 2, Some(2), CheckoutConfirm);
    weak.sale_id = first_sale.sale_id;
    let mut other_sale = event(4, 3, Some(2), CheckoutConfirm);
    other_sale.sale_id = Some(id(201));
    let mut void = event(5, 3, Some(2), CheckoutVoid);
    void.sale_id = other_sale.sale_id;
    let mut events = vec![void, other_sale, first_sale, explicit, weak];

    assert_eq!(label_ids(&events), [id(1), id(3)]);
    let mut void = event(6, 0, Some(1), CheckoutVoid);
    void.sale_id = Some(id(200));
    events.push(void);
    assert_eq!(label_ids(&events), [id(1)]);
}

#[test]
fn targeted_undo_can_reverse_a_specific_confirmation() {
    use FeedbackOp::*;
    let mut first = event(1, 0, Some(1), CheckoutConfirm);
    first.sale_id = Some(id(200));
    let mut second = event(2, 0, Some(1), CheckoutConfirm);
    second.sale_id = Some(id(201));
    let mut undo = event(3, 1, Some(1), Undo);
    undo.target_event_id = Some(second.event_id);
    let implicit = event(4, 2, Some(1), Undo);

    assert_eq!(label_ids(&[undo, second, first, implicit]), [id(1)]);
}

#[test]
fn bbox_undo_and_unlocalized_misses_keep_independent_targets() {
    use FeedbackOp::*;
    let mut missed = event(1, 1, None, AddMissed);
    missed.bbox = Some(vec![0.0, 0.1, 0.3, 0.4]);
    let mut undo = event(2, 2, None, Undo);
    undo.bbox = Some(vec![-0.0, 0.1, 0.3, 0.4]);
    let unlocated = event(3, 1, None, AddMissed);
    let other = event(4, 1, None, AddMissed);
    assert_eq!(label_ids(&[undo, missed, unlocated, other]), [id(3), id(4)]);
}
