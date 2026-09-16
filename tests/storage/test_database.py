from decimal import Decimal

from hayes_bot.calculation import ParsedReceipt, RepairLine, RepairType, Severity
from hayes_bot.storage import ReceiptStore


def parsed_receipt(*lines: RepairLine) -> ParsedReceipt:
    return ParsedReceipt(Decimal("100"), tuple(lines))


def test_creates_period_and_saves_receipt(tmp_path) -> None:
    store = ReceiptStore(tmp_path / "hayes.sqlite3")
    period_id = store.create_period("2026-09-14", "2026-09-20")

    receipt_id = store.save_receipt(
        message_id="message-1",
        channel_id="channel-1",
        author_id="author-1",
        message_created_at="2026-09-14T12:00:00+05:30",
        content="Repairs: Door x1 -100%",
        period_id=period_id,
        parsed=parsed_receipt(RepairLine(RepairType.DOOR)),
    )

    row = store.get_receipt("message-1")
    assert row is not None
    assert row["id"] == receipt_id
    assert row["status"] == "approval_pending"
    assert row["contribution_cents"] == 0
    assert store.period_total_cents(period_id) == 0
    assert store.period_receipt_count(period_id) == 1
    store.close()


def test_processing_same_message_again_does_not_duplicate_total(tmp_path) -> None:
    store = ReceiptStore(tmp_path / "hayes.sqlite3")
    period_id = store.create_period("2026-09-14", "2026-09-20")
    data = {
        "message_id": "message-1",
        "channel_id": "channel-1",
        "author_id": "author-1",
        "message_created_at": "2026-09-14T12:00:00+05:30",
        "content": "Repairs: Door x1 -100%",
        "period_id": period_id,
        "parsed": parsed_receipt(RepairLine(RepairType.DOOR)),
    }

    first_id = store.save_receipt(**data)
    second_id = store.save_receipt(**data)

    assert second_id == first_id
    assert store.period_total_cents(period_id) == 0
    assert store.period_receipt_count(period_id) == 1
    version_count = store._connection.execute(
        "SELECT COUNT(*) FROM receipt_versions WHERE receipt_id = ?", (first_id,)
    ).fetchone()[0]
    assert version_count == 2
    store.close()


def test_edit_replaces_current_contribution_and_preserves_version(tmp_path) -> None:
    store = ReceiptStore(tmp_path / "hayes.sqlite3")
    period_id = store.create_period("2026-09-14", "2026-09-20")
    base = {
        "message_id": "message-1",
        "channel_id": "channel-1",
        "author_id": "author-1",
        "message_created_at": "2026-09-14T12:00:00+05:30",
        "period_id": period_id,
    }
    store.save_receipt(
        **base,
        content="Repairs: Door x1 -100%",
        parsed=parsed_receipt(RepairLine(RepairType.DOOR)),
    )
    store.save_receipt(
        **base,
        content="Repairs: Window x3 -100%",
        parsed=parsed_receipt(RepairLine(RepairType.WINDOW, quantity=3)),
    )

    assert store.period_total_cents(period_id) == 0
    row = store.get_receipt("message-1")
    assert row["status"] == "approval_pending"
    assert row["current_content"] == "Repairs: Window x3 -100%"
    version_count = store._connection.execute(
        "SELECT COUNT(*) FROM receipt_versions WHERE receipt_id = ?", (row["id"],)
    ).fetchone()[0]
    assert version_count == 2
    store.close()


def test_deleted_receipt_is_excluded_but_retained_for_audit(tmp_path) -> None:
    store = ReceiptStore(tmp_path / "hayes.sqlite3")
    period_id = store.create_period("2026-09-14", "2026-09-20")
    receipt_id = store.save_receipt(
        message_id="message-1",
        channel_id="channel-1",
        author_id="author-1",
        message_created_at="2026-09-14T12:00:00+05:30",
        content="Repairs: Motor Oil x1 -100%",
        period_id=period_id,
        parsed=parsed_receipt(RepairLine(RepairType.MOTOR_OIL)),
    )

    assert store.mark_deleted("message-1", actor_id="admin-1") is True
    row = store.get_receipt("message-1")
    assert row["id"] == receipt_id
    assert row["status"] == "DELETED"
    assert row["contribution_cents"] == 0
    assert row["current_content"] == "Repairs: Motor Oil x1 -100%"
    assert store.period_total_cents(period_id) == 0
    audit = store._connection.execute(
        "SELECT event_type, actor_id FROM audit_events WHERE receipt_id = ? ORDER BY id DESC",
        (receipt_id,),
    ).fetchone()
    assert tuple(audit) == ("receipt_deleted", "admin-1")
    store.close()


def test_ineligible_receipt_is_stored_with_zero_contribution(tmp_path) -> None:
    store = ReceiptStore(tmp_path / "hayes.sqlite3")
    period_id = store.create_period("2026-09-14", "2026-09-20")
    parsed = ParsedReceipt(
        Decimal("75"),
        (RepairLine(RepairType.ENGINE, severity=Severity.EXTREME),),
    )

    store.save_receipt(
        message_id="message-1",
        channel_id="channel-1",
        author_id="author-1",
        message_created_at="2026-09-14T12:00:00+05:30",
        content="Repairs: Engine(Ext) x1 -75%",
        period_id=period_id,
        parsed=parsed,
    )

    row = store.get_receipt("message-1")
    assert row["status"] == "ineligible_percentage"
    assert row["contribution_cents"] == 0
    assert store.period_total_cents(period_id) == 0
    store.close()


def test_finalization_records_actor_paid_flag_and_prevents_repeat_finalization(
    tmp_path,
) -> None:
    store = ReceiptStore(tmp_path / "hayes.sqlite3")
    period_id = store.create_period("2026-09-14", "2026-09-20")
    store.save_receipt(
        message_id="message-1",
        channel_id="channel-1",
        author_id="author-1",
        message_created_at="2026-09-14T12:00:00+05:30",
        content="Repairs: Door x1 -100%",
        period_id=period_id,
        parsed=parsed_receipt(RepairLine(RepairType.DOOR)),
    )

    store.approve_receipt("message-1", actor_id="admin-1")
    total = store.finalize_ticket("channel-1", "admin-1", paid=True)

    assert total == 6500
    finalization = store.get_ticket_finalization("channel-1")
    assert finalization["status"] == "FINALIZED"
    assert finalization["finalized_by"] == "admin-1"
    assert finalization["paid"] == 1
    assert finalization["total_cents"] == 6500
    assert store.ticket_total_cents("channel-1") == 6500
    try:
        store.finalize_ticket("channel-1", "admin-2", paid=True)
    except ValueError as error:
        assert "already been finalized" in str(error)
    else:
        raise AssertionError("A finalized ticket must not be finalized again")
    store.close()


def test_finalizing_one_ticket_does_not_affect_another_ticket(tmp_path) -> None:
    store = ReceiptStore(tmp_path / "hayes.sqlite3")
    period_id = store.create_period("2026-09-14", "2026-09-20")
    for channel_id in ("channel-1", "channel-2"):
        store.save_receipt(
            message_id=f"message-{channel_id}",
            channel_id=channel_id,
            author_id="author-1",
            message_created_at="2026-09-14T12:00:00+05:30",
            content="Repairs: Door x1 -100%",
            period_id=period_id,
            parsed=parsed_receipt(RepairLine(RepairType.DOOR)),
        )
        store.approve_receipt(f"message-{channel_id}", actor_id="admin-1")

    store.finalize_ticket("channel-1", "admin-1", paid=False)

    assert store.get_ticket_finalization("channel-1")["status"] == "FINALIZED"
    channel_2_finalization = store.get_ticket_finalization("channel-2")
    assert channel_2_finalization is None or channel_2_finalization["status"] == "OPEN"
    # channel-2 must still be finalizable even though channel-1 is closed.
    store.finalize_ticket("channel-2", "admin-1", paid=False)
    assert store.get_ticket_finalization("channel-2")["status"] == "FINALIZED"
    store.close()


def test_finalize_considers_receipts_across_multiple_periods(tmp_path) -> None:
    """A ticket may stay open across a Monday-Sunday boundary before being paid out."""
    store = ReceiptStore(tmp_path / "hayes.sqlite3")
    week_one = store.create_period("2026-09-07", "2026-09-13")
    week_two = store.create_period("2026-09-14", "2026-09-20")
    store.save_receipt(
        message_id="message-1",
        channel_id="channel-1",
        author_id="author-1",
        message_created_at="2026-09-10T12:00:00+05:30",
        content="Repairs: Door x1 -100%",
        period_id=week_one,
        parsed=parsed_receipt(RepairLine(RepairType.DOOR)),
    )
    store.save_receipt(
        message_id="message-2",
        channel_id="channel-1",
        author_id="author-1",
        message_created_at="2026-09-16T12:00:00+05:30",
        content="Repairs: Window x1 -100%",
        period_id=week_two,
        parsed=parsed_receipt(RepairLine(RepairType.WINDOW)),
    )
    store.approve_receipt("message-1", actor_id="admin-1")
    store.approve_receipt("message-2", actor_id="admin-1")

    total = store.finalize_ticket("channel-1", "admin-1", paid=True)

    assert total == 6500 + 4000
    store.close()


def test_unresolved_receipt_blocks_finalization(tmp_path) -> None:
    store = ReceiptStore(tmp_path / "hayes.sqlite3")
    period_id = store.create_period("2026-09-14", "2026-09-20")
    store.save_receipt(
        message_id="message-1",
        channel_id="channel-1",
        author_id="author-1",
        message_created_at="2026-09-14T12:00:00+05:30",
        content="Malformed receipt",
        period_id=period_id,
        parsed=ParsedReceipt(None, (), "Missing percentage"),
    )

    try:
        store.finalize_ticket("channel-1", "admin-1", paid=False)
    except ValueError as error:
        assert "review" in str(error)
    else:
        raise AssertionError("Review-required receipts must block finalization")
    finalization = store.get_ticket_finalization("channel-1")
    assert finalization["status"] == "OPEN"
    store.close()


def test_receipt_after_finalization_is_stored_for_review_at_zero(tmp_path) -> None:
    store = ReceiptStore(tmp_path / "hayes.sqlite3")
    period_id = store.create_period("2026-09-14", "2026-09-20")
    store.finalize_ticket("channel-1", "admin-1", paid=False)

    receipt_id = store.save_receipt(
        message_id="late-message",
        channel_id="channel-1",
        author_id="author-1",
        message_created_at="2026-09-20T12:00:00+05:30",
        content="Repairs: Door x1 -100%",
        period_id=period_id,
        parsed=parsed_receipt(RepairLine(RepairType.DOOR)),
    )

    row = store.get_receipt("late-message")
    assert row["id"] == receipt_id
    assert row["status"] == "POST_FINALIZATION_REVIEW"
    assert row["contribution_cents"] == 0
    assert store.ticket_total_cents("channel-1") == 0
    store.close()


def test_register_ticket_persists_employee_and_cid(tmp_path) -> None:
    store = ReceiptStore(tmp_path / "hayes.sqlite3")

    store.register_ticket(
        channel_id="ticket-1",
        guild_id="guild-1",
        employee_name=" Rizwan Ahmed Mirza ",
        cid=" 1874 ",
        registered_by="admin-1",
    )

    ticket = store.get_registered_ticket("ticket-1")
    assert ticket["employee_name"] == "Rizwan Ahmed Mirza"
    assert ticket["cid"] == "1874"
    assert store.registered_channel_ids() == {"ticket-1"}
    store.close()


def test_registering_same_ticket_updates_metadata_without_duplicate(tmp_path) -> None:
    store = ReceiptStore(tmp_path / "hayes.sqlite3")
    values = {
        "channel_id": "ticket-1",
        "guild_id": "guild-1",
        "employee_name": "First Name",
        "cid": "1",
        "registered_by": "admin-1",
    }
    store.register_ticket(**values)
    store.register_ticket(**{**values, "employee_name": "Updated Name", "cid": "2"})

    assert store.registered_channel_ids() == {"ticket-1"}
    assert store.get_registered_ticket("ticket-1")["employee_name"] == "Updated Name"
    assert store.get_registered_ticket("ticket-1")["cid"] == "2"
    count = store._connection.execute(
        "SELECT COUNT(*) FROM reimbursement_tickets"
    ).fetchone()[0]
    assert count == 1
    store.close()


def test_register_ticket_requires_employee_and_cid(tmp_path) -> None:
    store = ReceiptStore(tmp_path / "hayes.sqlite3")

    for field, value in [("employee_name", " "), ("cid", "")]:
        values = {
            "channel_id": "ticket-1",
            "guild_id": "guild-1",
            "employee_name": "Employee",
            "cid": "123",
            "registered_by": "admin-1",
        }
        values[field] = value
        try:
            store.register_ticket(**values)
        except ValueError as error:
            assert "required" in str(error)
        else:
            raise AssertionError(f"Blank {field} should be rejected")
    store.close()


def test_approval_adds_calculated_amount_to_total_and_audits_actor(tmp_path) -> None:
    store = ReceiptStore(tmp_path / "hayes.sqlite3")
    period_id = store.create_period("2026-09-14", "2026-09-20")
    store.save_receipt(
        message_id="message-1",
        channel_id="channel-1",
        author_id="author-1",
        message_created_at="2026-09-14T12:00:00+05:30",
        content="Repairs: Door x1 -100%",
        period_id=period_id,
        parsed=parsed_receipt(RepairLine(RepairType.DOOR)),
    )

    amount = store.approve_receipt("message-1", actor_id="admin-1")

    assert amount == 6500
    assert store.get_receipt("message-1")["status"] == "approved"
    assert store.period_total_cents(period_id) == 6500
    audit = store._connection.execute(
        "SELECT event_type, actor_id FROM audit_events WHERE receipt_id = ? ORDER BY id DESC",
        (store.get_receipt("message-1")["id"],),
    ).fetchone()
    assert tuple(audit) == ("receipt_approved", "admin-1")
    store.close()


def test_rejection_requires_reason_and_excludes_receipt(tmp_path) -> None:
    store = ReceiptStore(tmp_path / "hayes.sqlite3")
    period_id = store.create_period("2026-09-14", "2026-09-20")
    store.save_receipt(
        message_id="message-1",
        channel_id="channel-1",
        author_id="author-1",
        message_created_at="2026-09-14T12:00:00+05:30",
        content="Repairs: Door x1 -100%",
        period_id=period_id,
        parsed=parsed_receipt(RepairLine(RepairType.DOOR)),
    )

    try:
        store.reject_receipt("message-1", actor_id="admin-1", reason=" ")
    except ValueError as error:
        assert "reason" in str(error)
    else:
        raise AssertionError("Blank rejection reason must be rejected")
    store.reject_receipt("message-1", actor_id="admin-1", reason="Duplicate receipt")

    assert store.get_receipt("message-1")["status"] == "rejected"
    assert store.period_total_cents(period_id) == 0
    store.close()


def test_editing_approved_receipt_requires_approval_again(tmp_path) -> None:
    store = ReceiptStore(tmp_path / "hayes.sqlite3")
    period_id = store.create_period("2026-09-14", "2026-09-20")
    base = {
        "message_id": "message-1",
        "channel_id": "channel-1",
        "author_id": "author-1",
        "message_created_at": "2026-09-14T12:00:00+05:30",
        "period_id": period_id,
    }
    store.save_receipt(
        **base,
        content="Repairs: Door x1 -100%",
        parsed=parsed_receipt(RepairLine(RepairType.DOOR)),
    )
    store.approve_receipt("message-1", actor_id="admin-1")
    store.save_receipt(
        **base,
        content="Repairs: Window x3 -100%",
        parsed=parsed_receipt(RepairLine(RepairType.WINDOW, quantity=3)),
    )

    assert store.get_receipt("message-1")["status"] == "approval_pending"
    assert store.period_total_cents(period_id) == 0
    store.close()


def test_unresolved_receipts_include_ticket_metadata_and_message_link_inputs(tmp_path) -> None:
    store = ReceiptStore(tmp_path / "hayes.sqlite3")
    period_id = store.create_period("2026-09-14", "2026-09-20")
    store.register_ticket(
        channel_id="channel-1",
        guild_id="guild-1",
        employee_name="Rizwan Ahmed Mirza",
        cid="1874",
        registered_by="admin-1",
    )
    store.save_receipt(
        message_id="message-1",
        channel_id="channel-1",
        author_id="author-1",
        message_created_at="2026-09-16T12:00:00+05:30",
        content="Repairs: Door x1 -100%",
        period_id=period_id,
        parsed=parsed_receipt(RepairLine(RepairType.DOOR)),
    )

    rows = store.unresolved_receipts("guild-1")

    assert len(rows) == 1
    assert rows[0]["message_id"] == "message-1"
    assert rows[0]["employee_name"] == "Rizwan Ahmed Mirza"
    assert rows[0]["status"] == "approval_pending"
    assert store.unresolved_receipts("guild-2") == []
    assert store.unresolved_guild_ids() == {"guild-1"}
    store.close()


def test_reset_deletes_receipt_data_but_preserves_registered_tickets(tmp_path) -> None:
    store = ReceiptStore(tmp_path / "hayes.sqlite3")
    period_id = store.create_period("2026-09-14", "2026-09-20")
    store.register_ticket(
        channel_id="channel-1",
        guild_id="guild-1",
        employee_name="Rizwan Ahmed Mirza",
        cid="1874",
        registered_by="admin-1",
    )
    store.save_receipt(
        message_id="message-1",
        channel_id="channel-1",
        author_id="author-1",
        message_created_at="2026-09-16T12:00:00+05:30",
        content="Repairs: Door x1 -100%",
        period_id=period_id,
        parsed=parsed_receipt(RepairLine(RepairType.DOOR)),
    )

    store.reset_receipt_data("guild-1")

    assert store.get_receipt("message-1") is None
    assert store.unresolved_receipts("guild-1") == []
    assert store.get_period(period_id) is not None
    assert store.get_registered_ticket("channel-1") is not None
    store.close()


def test_reset_is_scoped_to_the_calling_guild(tmp_path) -> None:
    store = ReceiptStore(tmp_path / "hayes.sqlite3")
    period_id = store.create_period("2026-09-14", "2026-09-20")
    store.register_ticket(
        channel_id="channel-1", guild_id="guild-1", cid="1874", registered_by="admin-1"
    )
    store.register_ticket(
        channel_id="channel-2", guild_id="guild-2", cid="2001", registered_by="admin-2"
    )
    store.save_receipt(
        message_id="message-1",
        channel_id="channel-1",
        author_id="author-1",
        message_created_at="2026-09-16T12:00:00+05:30",
        content="Repairs: Door x1 -100%",
        period_id=period_id,
        parsed=parsed_receipt(RepairLine(RepairType.DOOR)),
    )
    store.save_receipt(
        message_id="message-2",
        channel_id="channel-2",
        author_id="author-2",
        message_created_at="2026-09-16T12:00:00+05:30",
        content="Repairs: Door x1 -100%",
        period_id=period_id,
        parsed=parsed_receipt(RepairLine(RepairType.DOOR)),
    )
    store.add_adjustment("channel-2", 1000, "Bonus", "admin-2")

    store.reset_receipt_data("guild-1")

    assert store.get_receipt("message-1") is None
    assert store.get_receipt("message-2") is not None
    assert store.ticket_adjustments("channel-2") != []
    store.close()


def test_guild_settings_round_trip_and_upsert(tmp_path) -> None:
    store = ReceiptStore(tmp_path / "hayes.sqlite3")

    assert store.get_guild_settings("guild-1") is None

    store.set_guild_settings(
        guild_id="guild-1",
        admin_role_id="role-1",
        reminder_user_id="user-1",
        configured_by="owner-1",
    )
    settings = store.get_guild_settings("guild-1")
    assert settings is not None
    assert settings["admin_role_id"] == "role-1"
    assert settings["reminder_user_id"] == "user-1"

    store.set_guild_settings(
        guild_id="guild-1",
        admin_role_id="role-2",
        reminder_user_id=None,
        configured_by="owner-1",
    )
    settings = store.get_guild_settings("guild-1")
    assert settings is not None
    assert settings["admin_role_id"] == "role-2"
    assert settings["reminder_user_id"] is None
    store.close()


def test_manual_adjustment_adds_to_ticket_total(tmp_path) -> None:
    store = ReceiptStore(tmp_path / "hayes.sqlite3")

    adjustment_id = store.add_adjustment("channel-1", 5000, "Bonus for extra work", "admin-1")

    assert adjustment_id > 0
    assert store.ticket_total_cents("channel-1") == 5000
    assert store.ticket_adjustments_total_cents("channel-1") == 5000
    adjustments = store.ticket_adjustments("channel-1")
    assert len(adjustments) == 1
    assert adjustments[0]["amount_cents"] == 5000
    assert adjustments[0]["reason"] == "Bonus for extra work"
    assert adjustments[0]["actor_id"] == "admin-1"
    store.close()


def test_manual_adjustment_can_subtract_via_negative_amount(tmp_path) -> None:
    store = ReceiptStore(tmp_path / "hayes.sqlite3")
    period_id = store.create_period("2026-09-14", "2026-09-20")
    store.save_receipt(
        message_id="message-1",
        channel_id="channel-1",
        author_id="author-1",
        message_created_at="2026-09-14T12:00:00+05:30",
        content="Repairs: Door x1 -100%",
        period_id=period_id,
        parsed=parsed_receipt(RepairLine(RepairType.DOOR)),
    )
    store.approve_receipt("message-1", actor_id="admin-1")

    store.add_adjustment("channel-1", -1000, "Correction for duplicate material", "admin-1")

    assert store.ticket_total_cents("channel-1") == 6500 - 1000
    store.close()


def test_manual_adjustment_requires_a_reason_and_nonzero_amount(tmp_path) -> None:
    store = ReceiptStore(tmp_path / "hayes.sqlite3")

    try:
        store.add_adjustment("channel-1", 1000, "  ", "admin-1")
    except ValueError as error:
        assert "reason" in str(error).lower()
    else:
        raise AssertionError("A blank reason should be rejected")

    try:
        store.add_adjustment("channel-1", 0, "No-op", "admin-1")
    except ValueError as error:
        assert "zero" in str(error).lower()
    else:
        raise AssertionError("A zero-amount adjustment should be rejected")
    store.close()


def test_manual_adjustment_blocked_on_finalized_ticket(tmp_path) -> None:
    store = ReceiptStore(tmp_path / "hayes.sqlite3")
    store.finalize_ticket("channel-1", "admin-1", paid=True)

    try:
        store.add_adjustment("channel-1", 1000, "Too late", "admin-1")
    except ValueError as error:
        assert "finalized" in str(error).lower()
    else:
        raise AssertionError("Adjustments must not be allowed on a finalized ticket")
    store.close()


def test_reset_clears_manual_adjustments(tmp_path) -> None:
    store = ReceiptStore(tmp_path / "hayes.sqlite3")
    store.register_ticket(
        channel_id="channel-1", guild_id="guild-1", cid="1874", registered_by="admin-1"
    )
    store.add_adjustment("channel-1", 1000, "Bonus", "admin-1")

    store.reset_receipt_data("guild-1")

    assert store.ticket_adjustments("channel-1") == []
    assert store.ticket_total_cents("channel-1") == 0
    store.close()