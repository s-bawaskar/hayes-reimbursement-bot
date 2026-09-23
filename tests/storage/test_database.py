from datetime import datetime, timedelta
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


def test_create_profile_defaults_to_pending(tmp_path) -> None:
    store = ReceiptStore(tmp_path / "hayes.sqlite3")

    store.create_profile(
        "user-1", username="Sarkaar", ingame_name="Dmitri Sarkaar", cid="2501", status="pending"
    )

    profile = store.get_profile("user-1")
    assert profile is not None
    assert profile["username"] == "Sarkaar"
    assert profile["ingame_name"] == "Dmitri Sarkaar"
    assert profile["cid"] == "2501"
    assert profile["status"] == "pending"
    assert profile["role"] == ""
    store.close()


def test_create_profile_requires_ingame_name_and_cid(tmp_path) -> None:
    store = ReceiptStore(tmp_path / "hayes.sqlite3")

    try:
        store.create_profile(
            "user-1", username="Sarkaar", ingame_name="  ", cid="2501", status="pending"
        )
    except ValueError as error:
        assert "In-game name" in str(error)
    else:
        raise AssertionError("Expected a ValueError for a blank in-game name")

    try:
        store.create_profile(
            "user-1", username="Sarkaar", ingame_name="Dmitri Sarkaar", cid="  ", status="pending"
        )
    except ValueError as error:
        assert "CID" in str(error)
    else:
        raise AssertionError("Expected a ValueError for a blank CID")
    store.close()


def test_update_profile_username_keeps_it_current(tmp_path) -> None:
    store = ReceiptStore(tmp_path / "hayes.sqlite3")
    store.create_profile(
        "user-1", username="OldName", ingame_name="Dmitri Sarkaar", cid="2501", status="approved"
    )

    store.update_profile_username("user-1", "NewName")

    assert store.get_profile("user-1")["username"] == "NewName"
    store.close()


def test_set_profile_status_records_who_approved_it(tmp_path) -> None:
    store = ReceiptStore(tmp_path / "hayes.sqlite3")
    store.create_profile(
        "user-1", username="Sarkaar", ingame_name="Dmitri Sarkaar", cid="2501", status="pending"
    )

    store.set_profile_status("user-1", "approved", actor_id="root-1")

    profile = store.get_profile("user-1")
    assert profile["status"] == "approved"
    assert profile["approved_by"] == "root-1"
    assert profile["approved_at"] is not None
    store.close()


def test_set_profile_status_audits_the_change(tmp_path) -> None:
    store = ReceiptStore(tmp_path / "hayes.sqlite3")
    store.create_profile(
        "user-1", username="Sarkaar", ingame_name="Dmitri Sarkaar", cid="2501", status="pending"
    )

    store.set_profile_status("user-1", "approved", actor_id="root-1")

    audit = store._connection.execute(
        "SELECT event_type, actor_id, details_json FROM audit_events ORDER BY id DESC LIMIT 1"
    ).fetchone()
    assert audit["event_type"] == "profile_status_changed"
    assert audit["actor_id"] == "root-1"
    assert '"from_status": "pending"' in audit["details_json"]
    assert '"to_status": "approved"' in audit["details_json"]
    store.close()


def test_set_profile_status_does_not_audit_a_no_op_change(tmp_path) -> None:
    store = ReceiptStore(tmp_path / "hayes.sqlite3")
    store.create_profile(
        "user-1", username="Sarkaar", ingame_name="Dmitri Sarkaar", cid="2501", status="approved"
    )

    store.set_profile_status("user-1", "approved", actor_id="root-1")

    count = store._connection.execute(
        "SELECT COUNT(*) AS count FROM audit_events WHERE event_type = 'profile_status_changed'"
    ).fetchone()
    assert count["count"] == 0
    store.close()


def test_set_profile_status_rejects_an_unknown_status(tmp_path) -> None:
    store = ReceiptStore(tmp_path / "hayes.sqlite3")
    store.create_profile(
        "user-1", username="Sarkaar", ingame_name="Dmitri Sarkaar", cid="2501", status="pending"
    )

    try:
        store.set_profile_status("user-1", "vip", actor_id="root-1")
    except ValueError as error:
        assert "status" in str(error).lower()
    else:
        raise AssertionError("Expected a ValueError for an unknown status")
    store.close()


def test_set_profile_role_updates_the_role_label(tmp_path) -> None:
    store = ReceiptStore(tmp_path / "hayes.sqlite3")
    store.create_profile(
        "user-1", username="Sarkaar", ingame_name="Dmitri Sarkaar", cid="2501", status="approved"
    )

    store.set_profile_role("user-1", "Mechanic", actor_id="test-setup")

    assert store.get_profile("user-1")["role"] == "Mechanic"
    store.close()


def test_set_profile_role_rejects_a_role_outside_the_fixed_list(tmp_path) -> None:
    store = ReceiptStore(tmp_path / "hayes.sqlite3")
    store.create_profile(
        "user-1", username="Sarkaar", ingame_name="Dmitri Sarkaar", cid="2501", status="approved"
    )

    try:
        store.set_profile_role("user-1", "Assistant to the Manager", actor_id="test-setup")
    except ValueError as error:
        assert "role" in str(error).lower()
    else:
        raise AssertionError("Expected a ValueError for a role outside PROFILE_ROLES")
    store.close()


def test_set_profile_role_audits_the_change(tmp_path) -> None:
    store = ReceiptStore(tmp_path / "hayes.sqlite3")
    store.create_profile(
        "user-1", username="Sarkaar", ingame_name="Dmitri Sarkaar", cid="2501", status="approved"
    )

    store.set_profile_role("user-1", "Manager", actor_id="boss-1")

    audit = store._connection.execute(
        "SELECT event_type, actor_id, details_json FROM audit_events ORDER BY id DESC LIMIT 1"
    ).fetchone()
    assert audit["event_type"] == "profile_role_changed"
    assert audit["actor_id"] == "boss-1"
    assert '"from_role": ""' in audit["details_json"]
    assert '"to_role": "Manager"' in audit["details_json"]
    store.close()


def test_set_profile_role_does_not_audit_a_no_op_change(tmp_path) -> None:
    store = ReceiptStore(tmp_path / "hayes.sqlite3")
    store.create_profile(
        "user-1", username="Sarkaar", ingame_name="Dmitri Sarkaar", cid="2501", status="approved"
    )
    store.set_profile_role("user-1", "Manager", actor_id="boss-1")

    store.set_profile_role("user-1", "Manager", actor_id="boss-1")

    count = store._connection.execute(
        "SELECT COUNT(*) AS count FROM audit_events WHERE event_type = 'profile_role_changed'"
    ).fetchone()
    assert count["count"] == 1  # only the first, real change
    store.close()


def test_has_receipt_history_is_false_for_a_profile_with_no_receipts(tmp_path) -> None:
    store = ReceiptStore(tmp_path / "hayes.sqlite3")
    store.create_profile(
        "user-1", username="Sarkaar", ingame_name="Dmitri Sarkaar", cid="2501", status="approved"
    )

    assert store.has_receipt_history("user-1") is False
    store.close()


def test_has_receipt_history_is_true_once_they_have_submitted_something(tmp_path) -> None:
    store = ReceiptStore(tmp_path / "hayes.sqlite3")
    store.create_profile(
        "user-1", username="Sarkaar", ingame_name="Dmitri Sarkaar", cid="2501", status="approved"
    )
    period_id = store.create_period("2026-09-14", "2026-09-20")
    store.save_web_receipt(
        author_id="user-1",
        submitted_at="2026-09-16T12:00:00+05:30",
        content="Repairs: Door x1 -100%",
        period_id=period_id,
        parsed=parsed_receipt(RepairLine(RepairType.DOOR)),
    )

    assert store.has_receipt_history("user-1") is True
    store.close()


def test_delete_profile_removes_a_profile_with_no_history(tmp_path) -> None:
    store = ReceiptStore(tmp_path / "hayes.sqlite3")
    store.create_profile(
        "user-1", username="Sarkaar", ingame_name="Dmitri Sarkaar", cid="2501", status="approved"
    )

    store.delete_profile("user-1", actor_id="boss-1")

    assert store.get_profile("user-1") is None
    audit = store._connection.execute(
        "SELECT event_type, actor_id, details_json FROM audit_events ORDER BY id DESC LIMIT 1"
    ).fetchone()
    assert audit["event_type"] == "profile_deleted"
    assert audit["actor_id"] == "boss-1"
    assert '"ingame_name": "Dmitri Sarkaar"' in audit["details_json"]
    store.close()


def test_delete_profile_cascades_an_active_tow_truck_assignment(tmp_path) -> None:
    store = ReceiptStore(tmp_path / "hayes.sqlite3")
    store.create_profile(
        "user-1", username="Sarkaar", ingame_name="Dmitri Sarkaar", cid="2501", status="approved"
    )
    store.create_tow_truck(
        discord_id="user-1",
        deposit_cents=15000,
        paid=True,
        date_assigned="2026-09-15",
        truck_model="MLT Flatbed Tow Truck",
        truck_number="TOW-1",
        actor_id="boss-1",
    )

    store.delete_profile("user-1", actor_id="boss-1")

    assert store.get_profile("user-1") is None
    assert store.list_tow_trucks() == []
    store.close()


def test_delete_profile_cascades_unpaid_commission_dues(tmp_path) -> None:
    store = ReceiptStore(tmp_path / "hayes.sqlite3")
    store.create_profile(
        "user-1", username="Sarkaar", ingame_name="Dmitri Sarkaar", cid="2501", status="approved"
    )
    period_id = store.create_period("2026-09-14", "2026-09-20")
    store.ensure_commission_payments_for_period(period_id, amount_due_cents=1_500_000)

    store.delete_profile("user-1", actor_id="boss-1")

    assert store.get_profile("user-1") is None
    assert store.list_commission_payments(period_id) == []
    store.close()


def test_delete_profile_cascades_settled_commission_history_once_clear(tmp_path) -> None:
    """A commission due auto-generates for every approved profile just from
    viewing Commission Management, and it references profiles.discord_id
    with a foreign key -- once every due is actually paid (so deletion is no
    longer blocked), the now-settled history should cascade away cleanly
    rather than failing with a raw IntegrityError.
    """
    store = ReceiptStore(tmp_path / "hayes.sqlite3")
    store.create_profile(
        "user-1", username="Sarkaar", ingame_name="Dmitri Sarkaar", cid="2501", status="approved"
    )
    period_id = store.create_period("2026-09-14", "2026-09-20")
    store.ensure_commission_payments_for_period(period_id, amount_due_cents=1_500_000)
    due = store.list_commission_payments(period_id)[0]
    store.set_commission_paid(due["id"], True, actor_id="boss-1")

    store.delete_profile("user-1", actor_id="boss-1")

    assert store.get_profile("user-1") is None
    assert store.list_commission_payments(period_id) == []
    store.close()


def test_delete_profile_cascades_receipt_history(tmp_path) -> None:
    store = ReceiptStore(tmp_path / "hayes.sqlite3")
    store.create_profile(
        "user-1", username="Sarkaar", ingame_name="Dmitri Sarkaar", cid="2501", status="approved"
    )
    period_id = store.create_period("2026-09-14", "2026-09-20")
    store.save_web_receipt(
        author_id="user-1",
        submitted_at="2026-09-16T12:00:00+05:30",
        content="Repairs: Door x1 -100%",
        period_id=period_id,
        parsed=parsed_receipt(RepairLine(RepairType.DOOR)),
    )

    store.delete_profile("user-1", actor_id="boss-1")

    assert store.get_profile("user-1") is None
    # The receipt (and its receipt_versions) go with the profile -- deletion
    # wipes this person's whole history, not just their Staff Management row.
    assert store.get_receipt_by_id(1) is None
    assert (
        store._connection.execute(
            "SELECT COUNT(*) FROM receipt_versions WHERE receipt_id = 1"
        ).fetchone()[0]
        == 0
    )
    store.close()


def test_delete_profile_cascades_a_payout(tmp_path) -> None:
    store = ReceiptStore(tmp_path / "hayes.sqlite3")
    store.create_profile(
        "user-1", username="Sarkaar", ingame_name="Dmitri Sarkaar", cid="2501", status="approved"
    )
    period_id = store.create_period("2026-09-14", "2026-09-20")
    store.save_web_receipt(
        author_id="user-1",
        submitted_at="2026-09-16T12:00:00+05:30",
        content="Repairs: Door x1 -100%",
        period_id=period_id,
        parsed=parsed_receipt(RepairLine(RepairType.DOOR)),
    )
    store.record_payout("user-1", actor_id="boss-1")

    store.delete_profile("user-1", actor_id="boss-1")

    assert store.get_profile("user-1") is None
    assert store.list_payouts("user-1") == []
    store.close()


def test_delete_profile_audits_what_was_outstanding_when_deleted(tmp_path) -> None:
    store = ReceiptStore(tmp_path / "hayes.sqlite3")
    store.create_profile(
        "user-1", username="Sarkaar", ingame_name="Dmitri Sarkaar", cid="2501", status="approved"
    )
    period_id = store.create_period("2026-09-14", "2026-09-20")
    store.save_web_receipt(
        author_id="user-1",
        submitted_at="2026-09-16T12:00:00+05:30",
        content="Repairs: Door x1 -100%",
        period_id=period_id,
        parsed=parsed_receipt(RepairLine(RepairType.DOOR)),
    )
    store.ensure_commission_payments_for_period(period_id, amount_due_cents=1_500_000)
    store.create_tow_truck(
        discord_id="user-1",
        deposit_cents=15000,
        paid=True,
        date_assigned="2026-09-15",
        truck_model="MLT Flatbed Tow Truck",
        truck_number="TOW-1",
        actor_id="boss-1",
    )

    store.delete_profile("user-1", actor_id="boss-1")

    assert store.get_profile("user-1") is None
    assert store.list_tow_trucks() == []
    assert store.list_commission_payments(period_id) == []

    audit = store._connection.execute(
        "SELECT event_type, details_json FROM audit_events "
        "WHERE event_type = 'profile_deleted' ORDER BY id DESC LIMIT 1"
    ).fetchone()
    details = audit["details_json"]
    assert '"receipts_deleted": 1' in details
    assert '"receipt_versions_deleted": 1' in details
    assert '"had_active_tow_truck": true' in details
    assert '"had_unpaid_commission_dues": true' in details
    store.close()


def test_delete_profile_rejects_an_unknown_discord_id(tmp_path) -> None:
    store = ReceiptStore(tmp_path / "hayes.sqlite3")

    try:
        store.delete_profile("nobody", actor_id="boss-1")
    except ValueError as error:
        assert "not found" in str(error).lower()
    else:
        raise AssertionError("Expected a ValueError for an unknown discord_id")
    store.close()


def test_list_audit_events_returns_newest_first(tmp_path) -> None:
    store = ReceiptStore(tmp_path / "hayes.sqlite3")
    store.create_profile(
        "user-1", username="Sarkaar", ingame_name="Dmitri Sarkaar", cid="2501", status="pending"
    )
    store.set_profile_status("user-1", "approved", actor_id="root-1")
    store.set_profile_role("user-1", "Manager", actor_id="root-1")

    events = store.list_audit_events(limit=10)

    event_types = [event["event_type"] for event in events]
    assert event_types[0] == "profile_role_changed"  # most recent first
    assert "profile_status_changed" in event_types
    store.close()


def test_list_audit_events_respects_limit_and_offset(tmp_path) -> None:
    store = ReceiptStore(tmp_path / "hayes.sqlite3")
    store.create_profile(
        "user-1", username="Sarkaar", ingame_name="Dmitri Sarkaar", cid="2501", status="pending"
    )
    for role in ("Intern Mechanic", "Mechanic", "Lead Mechanic"):
        store.set_profile_role("user-1", role, actor_id="root-1")

    first_page = store.list_audit_events(limit=1, offset=0)
    second_page = store.list_audit_events(limit=1, offset=1)

    assert len(first_page) == 1
    assert len(second_page) == 1
    assert first_page[0]["id"] != second_page[0]["id"]
    store.close()


def test_count_audit_events_matches_the_number_recorded(tmp_path) -> None:
    store = ReceiptStore(tmp_path / "hayes.sqlite3")
    store.create_profile(
        "user-1", username="Sarkaar", ingame_name="Dmitri Sarkaar", cid="2501", status="pending"
    )
    store.set_profile_status("user-1", "approved", actor_id="root-1")

    assert store.count_audit_events() == 1
    store.close()


def test_set_profile_role_accepts_sarkaar_as_a_storable_value(tmp_path) -> None:
    """Sarkaar sits at the top of PROFILE_ROLES' hierarchy so a real profile row
    can display/store it, and the persistence layer only validates "is this a
    known role string" -- same as any other entry. It grants no actual
    authority by itself (that's solely Settings.sarkaar_discord_ids); who's
    allowed to *assign* it is a web/app.py hierarchy concern, exercised in
    tests/web/test_app.py, not this layer's job to enforce."""
    store = ReceiptStore(tmp_path / "hayes.sqlite3")
    store.create_profile(
        "user-1", username="Sarkaar", ingame_name="Dmitri Sarkaar", cid="2501", status="approved"
    )

    store.set_profile_role("user-1", "Sarkaar", actor_id="test-setup")

    assert store.get_profile("user-1")["role"] == "Sarkaar"
    store.close()


def test_list_profiles_filters_by_search_and_status(tmp_path) -> None:
    store = ReceiptStore(tmp_path / "hayes.sqlite3")
    store.create_profile(
        "user-1", username="Sarkaar", ingame_name="Dmitri Sarkaar", cid="2501", status="approved"
    )
    store.create_profile(
        "user-2", username="Robin", ingame_name="Robin Mutneja", cid="4345", status="pending"
    )

    assert {p["discord_id"] for p in store.list_profiles()} == {"user-1", "user-2"}
    assert [p["discord_id"] for p in store.list_profiles(status="pending")] == ["user-2"]
    assert [p["discord_id"] for p in store.list_profiles(search="Mutneja")] == ["user-2"]
    assert [p["discord_id"] for p in store.list_profiles(search="4345")] == ["user-2"]
    assert store.list_profiles(search="nonexistent") == []
    store.close()


def test_save_web_receipt_auto_approves_a_clean_eligible_receipt(tmp_path) -> None:
    store = ReceiptStore(tmp_path / "hayes.sqlite3")
    ticket_id = store.create_ticket(
        employee_name="Employee One", cid="100", created_by="user-1", guild_id="guild-1"
    )
    period_id = store.create_period("2026-09-14", "2026-09-20")

    receipt_id, status, contribution_cents = store.save_web_receipt(
        ticket_id=ticket_id,
        author_id="user-1",
        submitted_at="2026-09-16T12:00:00+05:30",
        content="Repairs: Door x1 -100%",
        period_id=period_id,
        parsed=parsed_receipt(RepairLine(RepairType.DOOR)),
    )

    assert status == "approved"
    assert contribution_cents > 0
    row = store.get_receipt_by_id(receipt_id)
    assert row is not None
    assert row["status"] == "approved"
    assert row["contribution_cents"] == contribution_cents
    assert row["ticket_id"] == ticket_id
    assert row["author_id"] == "user-1"
    assert row["message_id"].startswith("web:")
    assert row["channel_id"] == f"web:ticket:{ticket_id}"
    store.close()


def test_save_web_receipt_queues_a_review_required_result_at_zero(tmp_path) -> None:
    store = ReceiptStore(tmp_path / "hayes.sqlite3")
    ticket_id = store.create_ticket(
        employee_name="Employee One", cid="100", created_by="user-1", guild_id="guild-1"
    )
    period_id = store.create_period("2026-09-14", "2026-09-20")

    receipt_id, status, contribution_cents = store.save_web_receipt(
        ticket_id=ticket_id,
        author_id="user-1",
        submitted_at="2026-09-16T12:00:00+05:30",
        content="not a receipt at all",
        period_id=period_id,
        parsed=ParsedReceipt(None, (), "Reimbursement percentage is missing"),
    )

    assert status == "review_required"
    assert contribution_cents == 0
    row = store.get_receipt_by_id(receipt_id)
    assert row is not None
    assert row["status"] == "review_required"
    assert row["contribution_cents"] == 0
    store.close()


def test_save_web_receipt_rejects_an_unknown_ticket(tmp_path) -> None:
    store = ReceiptStore(tmp_path / "hayes.sqlite3")
    period_id = store.create_period("2026-09-14", "2026-09-20")

    try:
        store.save_web_receipt(
            ticket_id=9999,
            author_id="user-1",
            submitted_at="2026-09-16T12:00:00+05:30",
            content="Repairs: Door x1 -100%",
            period_id=period_id,
            parsed=parsed_receipt(RepairLine(RepairType.DOOR)),
        )
    except ValueError as error:
        assert "ticket" in str(error).lower()
    else:
        raise AssertionError("Expected a ValueError for an unknown ticket_id")
    store.close()


def test_web_receipts_do_not_collide_with_discord_message_id_receipts(tmp_path) -> None:
    store = ReceiptStore(tmp_path / "hayes.sqlite3")
    ticket_id = store.create_ticket(
        employee_name="Employee One", cid="100", created_by="user-1", guild_id="guild-1"
    )
    period_id = store.create_period("2026-09-14", "2026-09-20")

    discord_receipt_id = store.save_receipt(
        message_id="message-1",
        channel_id="channel-1",
        author_id="author-1",
        message_created_at="2026-09-14T12:00:00+05:30",
        content="Repairs: Door x1 -100%",
        period_id=period_id,
        parsed=parsed_receipt(RepairLine(RepairType.DOOR)),
    )
    web_receipt_id, web_status, _ = store.save_web_receipt(
        ticket_id=ticket_id,
        author_id="user-1",
        submitted_at="2026-09-16T12:00:00+05:30",
        content="Repairs: Door x1 -100%",
        period_id=period_id,
        parsed=parsed_receipt(RepairLine(RepairType.DOOR)),
    )

    assert discord_receipt_id != web_receipt_id
    assert store.get_receipt("message-1") is not None
    assert store.get_receipt("message-1")["status"] == "approval_pending"
    assert web_status == "approved"
    assert store.period_receipt_count(period_id) == 2
    store.close()


def test_list_receipts_by_submitter_returns_only_that_submitters_receipts(tmp_path) -> None:
    store = ReceiptStore(tmp_path / "hayes.sqlite3")
    ticket_id = store.create_ticket(
        employee_name="Employee One", cid="100", created_by="user-1", guild_id="guild-1"
    )
    period_id = store.create_period("2026-09-14", "2026-09-20")
    store.save_web_receipt(
        ticket_id=ticket_id,
        author_id="user-1",
        submitted_at="2026-09-16T12:00:00+05:30",
        content="Repairs: Door x1 -100%",
        period_id=period_id,
        parsed=parsed_receipt(RepairLine(RepairType.DOOR)),
    )
    store.save_web_receipt(
        ticket_id=ticket_id,
        author_id="user-2",
        submitted_at="2026-09-16T13:00:00+05:30",
        content="Repairs: Window x1 -100%",
        period_id=period_id,
        parsed=parsed_receipt(RepairLine(RepairType.WINDOW)),
    )

    user_1_receipts = store.list_receipts_by_submitter("user-1")

    assert len(user_1_receipts) == 1
    assert user_1_receipts[0]["author_id"] == "user-1"
    store.close()


def test_reject_receipt_can_reverse_an_already_approved_receipt(tmp_path) -> None:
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
    assert store.period_total_cents(period_id) == 6500

    store.reject_receipt("message-1", actor_id="admin-2", reason="Submitted by mistake")

    receipt = store.get_receipt("message-1")
    assert receipt["status"] == "rejected"
    assert receipt["contribution_cents"] == 0
    assert store.period_total_cents(period_id) == 0
    audit = store._connection.execute(
        "SELECT event_type, actor_id, details_json FROM audit_events "
        "WHERE receipt_id = ? ORDER BY id DESC",
        (receipt["id"],),
    ).fetchone()
    assert audit["event_type"] == "receipt_rejected"
    assert audit["actor_id"] == "admin-2"
    assert "Submitted by mistake" in audit["details_json"]
    store.close()


def test_get_rejection_returns_who_rejected_it_and_why(tmp_path) -> None:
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
    receipt_id = store.get_receipt("message-1")["id"]

    store.reject_receipt("message-1", actor_id="admin-2", reason="Submitted by mistake")

    rejection = store.get_rejection(receipt_id)
    assert rejection["actor_id"] == "admin-2"
    assert rejection["reason"] == "Submitted by mistake"
    store.close()


def test_get_rejection_returns_none_for_a_receipt_that_was_never_rejected(tmp_path) -> None:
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
    receipt_id = store.get_receipt("message-1")["id"]

    assert store.get_rejection(receipt_id) is None
    store.close()


def test_unpaid_total_cents_only_counts_approved_receipts_not_yet_paid_out(tmp_path) -> None:
    store = ReceiptStore(tmp_path / "hayes.sqlite3")
    period_id = store.create_period("2026-09-14", "2026-09-20")
    store.save_web_receipt(
        author_id="user-1",
        submitted_at="2026-09-16T12:00:00+05:30",
        content="Repairs: Door x1 -100%",
        period_id=period_id,
        parsed=parsed_receipt(RepairLine(RepairType.DOOR)),
    )
    store.save_web_receipt(
        author_id="user-1",
        submitted_at="2026-09-16T12:00:00+05:30",
        content="no percentage or repairs line here",
        period_id=period_id,
        parsed=parsed_receipt(),
    )

    assert store.unpaid_total_cents("user-1") == 6500
    store.close()


def test_record_payout_sweeps_unpaid_receipts_and_returns_a_payout_id(tmp_path) -> None:
    store = ReceiptStore(tmp_path / "hayes.sqlite3")
    period_id = store.create_period("2026-09-14", "2026-09-20")
    receipt_id, _status, contribution_cents = store.save_web_receipt(
        author_id="user-1",
        submitted_at="2026-09-16T12:00:00+05:30",
        content="Repairs: Door x1 -100%",
        period_id=period_id,
        parsed=parsed_receipt(RepairLine(RepairType.DOOR)),
    )

    payout_id = store.record_payout("user-1", actor_id="admin-1", note="Cash handoff")

    assert store.unpaid_total_cents("user-1") == 0
    receipt = store.get_receipt_by_id(receipt_id)
    assert receipt["payout_id"] == payout_id
    payouts = store.list_payouts("user-1")
    assert len(payouts) == 1
    assert payouts[0]["id"] == payout_id
    assert payouts[0]["total_cents"] == contribution_cents
    assert payouts[0]["paid_by"] == "admin-1"
    assert payouts[0]["note"] == "Cash handoff"
    audit = store._connection.execute(
        "SELECT event_type, actor_id, details_json FROM audit_events ORDER BY id DESC LIMIT 1"
    ).fetchone()
    assert audit["event_type"] == "payout_recorded"
    assert audit["actor_id"] == "admin-1"
    store.close()


def test_record_payout_raises_when_there_is_nothing_to_pay_out(tmp_path) -> None:
    store = ReceiptStore(tmp_path / "hayes.sqlite3")

    try:
        store.record_payout("user-1", actor_id="admin-1")
    except ValueError as error:
        assert "Nothing to pay out" in str(error)
    else:
        raise AssertionError("Expected a ValueError when there is nothing to pay out")
    store.close()


def test_record_payout_does_not_double_count_a_receipt_already_paid(tmp_path) -> None:
    store = ReceiptStore(tmp_path / "hayes.sqlite3")
    period_id = store.create_period("2026-09-14", "2026-09-20")
    store.save_web_receipt(
        author_id="user-1",
        submitted_at="2026-09-16T12:00:00+05:30",
        content="Repairs: Door x1 -100%",
        period_id=period_id,
        parsed=parsed_receipt(RepairLine(RepairType.DOOR)),
    )
    store.record_payout("user-1", actor_id="admin-1")

    store.save_web_receipt(
        author_id="user-1",
        submitted_at="2026-09-17T12:00:00+05:30",
        content="Repairs: Window x1 -100%",
        period_id=period_id,
        parsed=parsed_receipt(RepairLine(RepairType.WINDOW)),
    )

    second_payout_id = store.record_payout("user-1", actor_id="admin-1")

    payouts = store.list_payouts("user-1")
    assert len(payouts) == 2
    assert payouts[0]["id"] == second_payout_id  # newest first
    store.close()


def test_undo_payout_unmarks_its_receipts_and_removes_the_record(tmp_path) -> None:
    store = ReceiptStore(tmp_path / "hayes.sqlite3")
    period_id = store.create_period("2026-09-14", "2026-09-20")
    receipt_id, _status, _cents = store.save_web_receipt(
        author_id="user-1",
        submitted_at="2026-09-16T12:00:00+05:30",
        content="Repairs: Door x1 -100%",
        period_id=period_id,
        parsed=parsed_receipt(RepairLine(RepairType.DOOR)),
    )
    payout_id = store.record_payout("user-1", actor_id="admin-1", note="Cash handoff")
    assert store.unpaid_total_cents("user-1") == 0

    store.undo_payout(payout_id, actor_id="admin-2")

    assert store.get_receipt_by_id(receipt_id)["payout_id"] is None
    assert store.unpaid_total_cents("user-1") > 0
    assert store.list_payouts("user-1") == []
    audit = store._connection.execute(
        "SELECT event_type, actor_id, details_json FROM audit_events ORDER BY id DESC LIMIT 1"
    ).fetchone()
    assert audit["event_type"] == "payout_undone"
    assert audit["actor_id"] == "admin-2"
    assert f'"payout_id": {payout_id}' in audit["details_json"]
    store.close()


def test_undo_payout_rejects_an_unknown_payout_id(tmp_path) -> None:
    store = ReceiptStore(tmp_path / "hayes.sqlite3")

    try:
        store.undo_payout(9999, actor_id="admin-1")
    except ValueError as error:
        assert "not found" in str(error).lower()
    else:
        raise AssertionError("Expected a ValueError for an unknown payout id")
    store.close()


def test_undo_payout_rejects_an_older_payout_when_a_newer_one_exists(tmp_path) -> None:
    store = ReceiptStore(tmp_path / "hayes.sqlite3")
    period_id = store.create_period("2026-09-14", "2026-09-20")
    store.save_web_receipt(
        author_id="user-1",
        submitted_at="2026-09-16T12:00:00+05:30",
        content="Repairs: Door x1 -100%",
        period_id=period_id,
        parsed=parsed_receipt(RepairLine(RepairType.DOOR)),
    )
    first_payout_id = store.record_payout("user-1", actor_id="admin-1")
    store.save_web_receipt(
        author_id="user-1",
        submitted_at="2026-09-17T12:00:00+05:30",
        content="Repairs: Window x1 -100%",
        period_id=period_id,
        parsed=parsed_receipt(RepairLine(RepairType.WINDOW)),
    )
    store.record_payout("user-1", actor_id="admin-1")

    try:
        store.undo_payout(first_payout_id, actor_id="admin-1")
    except ValueError as error:
        assert "most recent" in str(error).lower()
    else:
        raise AssertionError("Expected a ValueError for undoing a non-latest payout")
    store.close()


def test_undo_payout_rejects_once_the_window_has_passed(tmp_path) -> None:
    store = ReceiptStore(tmp_path / "hayes.sqlite3")
    period_id = store.create_period("2026-09-14", "2026-09-20")
    store.save_web_receipt(
        author_id="user-1",
        submitted_at="2026-09-16T12:00:00+05:30",
        content="Repairs: Door x1 -100%",
        period_id=period_id,
        parsed=parsed_receipt(RepairLine(RepairType.DOOR)),
    )
    payout_id = store.record_payout("user-1", actor_id="admin-1")
    long_ago = (
        datetime.now().astimezone() - timedelta(hours=25)
    ).isoformat()
    store._connection.execute(
        "UPDATE payouts SET paid_at = ? WHERE id = ?", (long_ago, payout_id)
    )
    store._connection.commit()

    try:
        store.undo_payout(payout_id, actor_id="admin-1")
    except ValueError as error:
        assert "too old" in str(error).lower()
    else:
        raise AssertionError("Expected a ValueError for undoing a payout past the window")
    store.close()


def test_reject_receipt_rejects_an_already_rejected_receipt(tmp_path) -> None:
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
    store.reject_receipt("message-1", actor_id="admin-1", reason="First rejection")

    try:
        store.reject_receipt("message-1", actor_id="admin-1", reason="Second attempt")
    except ValueError as error:
        assert "approval-pending or approved" in str(error)
    else:
        raise AssertionError("Rejecting an already-rejected receipt must fail")
    store.close()


def test_list_all_receipts_includes_both_web_and_discord_sourced_receipts(tmp_path) -> None:
    store = ReceiptStore(tmp_path / "hayes.sqlite3")
    ticket_id = store.create_ticket(
        employee_name="Employee One", cid="100", created_by="user-1", guild_id="guild-1"
    )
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
    store.save_web_receipt(
        ticket_id=ticket_id,
        author_id="user-1",
        submitted_at="2026-09-16T12:00:00+05:30",
        content="Repairs: Window x1 -100%",
        period_id=period_id,
        parsed=parsed_receipt(RepairLine(RepairType.WINDOW)),
    )

    all_receipts = store.list_all_receipts()

    assert len(all_receipts) == 2
    assert {row["author_id"] for row in all_receipts} == {"author-1", "user-1"}
    store.close()


def test_reject_receipt_is_blocked_on_a_finalized_ticket_via_channel_id(tmp_path) -> None:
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
    store.finalize_ticket("channel-1", "admin-1", paid=True)

    try:
        store.reject_receipt("message-1", actor_id="admin-2", reason="Too late now")
    except ValueError as error:
        assert "open ticket" in str(error)
    else:
        raise AssertionError("Rejecting a receipt on a finalized ticket must fail")

    unchanged = store.get_receipt("message-1")
    assert unchanged["status"] == "approved"
    assert unchanged["contribution_cents"] > 0
    store.close()


def test_reject_receipt_is_blocked_on_a_finalized_ticket_via_ticket_id(tmp_path) -> None:
    store = ReceiptStore(tmp_path / "hayes.sqlite3")
    ticket_id = store.create_ticket(
        employee_name="Employee One", cid="100", created_by="user-1", guild_id="guild-1"
    )
    period_id = store.create_period("2026-09-14", "2026-09-20")
    receipt_id, status, _contribution_cents = store.save_web_receipt(
        ticket_id=ticket_id,
        author_id="user-1",
        submitted_at="2026-09-16T12:00:00+05:30",
        content="Repairs: Door x1 -100%",
        period_id=period_id,
        parsed=parsed_receipt(RepairLine(RepairType.DOOR)),
    )
    assert status == "approved"
    # Simulate the finalization row a legacy-migrated ticket would carry: it is
    # keyed by channel_id (its old Discord channel, irrelevant to this web
    # receipt) but backfilled with ticket_id -- the column reject_receipt must
    # resolve through for a ticket that has no real channel_id of its own.
    store._connection.execute(
        """
        INSERT INTO ticket_finalizations (channel_id, ticket_id, status)
        VALUES (?, ?, 'FINALIZED')
        """,
        (f"legacy-channel-for-ticket-{ticket_id}", ticket_id),
    )
    store._connection.commit()
    receipt = store.get_receipt_by_id(receipt_id)

    try:
        store.reject_receipt(receipt["message_id"], actor_id="admin-1", reason="Too late now")
    except ValueError as error:
        assert "open ticket" in str(error)
    else:
        raise AssertionError("Rejecting a receipt on a finalized ticket must fail")

    unchanged = store.get_receipt_by_id(receipt_id)
    assert unchanged["status"] == "approved"
    assert unchanged["contribution_cents"] > 0
    store.close()


def test_reject_receipt_still_works_on_a_still_open_ticket(tmp_path) -> None:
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

    store.reject_receipt("message-1", actor_id="admin-1", reason="Changed my mind")

    reversed_receipt = store.get_receipt("message-1")
    assert reversed_receipt["status"] == "rejected"
    assert reversed_receipt["contribution_cents"] == 0
    store.close()


def test_create_employee_record_defaults_to_active_and_uncleared_noc(tmp_path) -> None:
    store = ReceiptStore(tmp_path / "hayes.sqlite3")

    record_id = store.create_employee_record(
        character_name="Dmitri Sarkaar",
        character_id="2501",
        phone_number="177-2962",
        rockstar_license="aea0c8f9deba3032636ab71b546cd2bac8d5c433",
        discord_id="706477292737527829",
        date_joined="2026-09-01",
        actor_id="boss-1",
    )

    record = store.get_employee_record(record_id)
    assert record["character_name"] == "Dmitri Sarkaar"
    assert record["character_id"] == "2501"
    assert record["phone_number"] == "177-2962"
    assert record["rockstar_license"] == "aea0c8f9deba3032636ab71b546cd2bac8d5c433"
    assert record["discord_id"] == "706477292737527829"
    assert record["status"] == "Active"
    assert record["date_joined"] == "2026-09-01"
    assert record["date_left"] is None
    assert record["noc_status"] == "Pending"

    audit = store._connection.execute(
        "SELECT event_type, details_json FROM audit_events ORDER BY id DESC LIMIT 1"
    ).fetchone()
    assert audit["event_type"] == "employee_record_created"
    assert '"character_name": "Dmitri Sarkaar"' in audit["details_json"]
    store.close()


def test_create_employee_record_requires_name_and_cid(tmp_path) -> None:
    store = ReceiptStore(tmp_path / "hayes.sqlite3")

    try:
        store.create_employee_record(
            character_name="", character_id="2501", date_joined="2026-09-01", actor_id="boss-1"
        )
    except ValueError as error:
        assert "name" in str(error).lower()
    else:
        raise AssertionError("Expected a ValueError for a blank character name")

    try:
        store.create_employee_record(
            character_name="Dmitri Sarkaar",
            character_id="  ",
            date_joined="2026-09-01",
            actor_id="boss-1",
        )
    except ValueError as error:
        assert "character id" in str(error).lower()
    else:
        raise AssertionError("Expected a ValueError for a blank character ID")
    store.close()


def test_list_employee_records_sorts_active_first_then_by_name(tmp_path) -> None:
    store = ReceiptStore(tmp_path / "hayes.sqlite3")
    left_id = store.create_employee_record(
        character_name="Zed Departed", character_id="1", date_joined="2026-01-01", actor_id="b"
    )
    store.update_employee_record(
        left_id,
        status="Resigned",
        position="",
        reason="Moved on",
        date_joined="2026-01-01",
        date_left="2026-06-01",
        noc_status="Cleared",
        actor_id="boss-1",
    )
    store.create_employee_record(
        character_name="Bea Active", character_id="2", date_joined="2026-02-01", actor_id="b"
    )
    store.create_employee_record(
        character_name="Amy Active", character_id="3", date_joined="2026-03-01", actor_id="b"
    )

    rows = store.list_employee_records()

    assert [row["character_name"] for row in rows] == [
        "Amy Active",
        "Bea Active",
        "Zed Departed",
    ]
    store.close()


def test_list_employee_records_sorts_boss_then_sarkaar_and_manager_then_the_rest(
    tmp_path,
) -> None:
    """Employee Records has its own leadership order, distinct from Staff
    Management's `profile_role_rank` (where Sarkaar outranks Boss): Boss
    sorts first here, Sarkaar and Manager tie for second, and the rest keep
    their usual seniority (Veteran above Mechanic, etc.) below that.
    """
    store = ReceiptStore(tmp_path / "hayes.sqlite3")

    def add(name: str, position: str) -> None:
        record_id = store.create_employee_record(
            character_name=name, character_id=name, date_joined="2026-01-01", actor_id="b"
        )
        store.update_employee_record(
            record_id,
            status="Active",
            position=position,
            reason="",
            date_joined="2026-01-01",
            date_left="",
            noc_status="Pending",
            actor_id="boss-1",
        )

    add("Mechanic Zed", "Mechanic")
    add("Sarkaar Amy", "Sarkaar")
    add("Veteran Bea", "Veteran Mechanic")
    add("Boss Cy", "Boss")
    add("Manager Deb", "Manager")

    rows = store.list_employee_records()

    assert [row["character_name"] for row in rows] == [
        "Boss Cy",
        "Manager Deb",
        "Sarkaar Amy",
        "Veteran Bea",
        "Mechanic Zed",
    ]
    store.close()


def test_list_employee_records_sorts_active_resigned_left_fired_terminated(tmp_path) -> None:
    store = ReceiptStore(tmp_path / "hayes.sqlite3")

    def add(name: str, status: str) -> None:
        record_id = store.create_employee_record(
            character_name=name, character_id=name, date_joined="2026-01-01", actor_id="b"
        )
        store.update_employee_record(
            record_id,
            status=status,
            position="",
            reason="left" if status != "Active" else "",
            date_joined="2026-01-01",
            date_left="2026-06-01" if status != "Active" else "",
            noc_status="Pending",
            actor_id="boss-1",
        )

    add("Terminated Amy", "Terminated")
    add("Fired Bea", "Fired")
    add("Left Cy", "Left")
    add("Resigned Deb", "Resigned")
    add("Active Eve", "Active")

    rows = store.list_employee_records()

    assert [row["character_name"] for row in rows] == [
        "Active Eve",
        "Resigned Deb",
        "Left Cy",
        "Fired Bea",
        "Terminated Amy",
    ]
    store.close()


def test_list_employee_records_filters_by_search_and_status(tmp_path) -> None:
    store = ReceiptStore(tmp_path / "hayes.sqlite3")
    store.create_employee_record(
        character_name="Dmitri Sarkaar",
        character_id="2501",
        discord_id="706477292737527829",
        date_joined="2026-09-01",
        actor_id="boss-1",
    )
    fired_id = store.create_employee_record(
        character_name="Robin Mutneja", character_id="4345", date_joined="2026-01-01", actor_id="b"
    )
    store.update_employee_record(
        fired_id,
        status="Fired",
        position="Mechanic",
        reason="Repeated no-shows",
        date_joined="2026-01-01",
        date_left="2026-08-01",
        noc_status="Pending",
        actor_id="boss-1",
    )

    by_cid = store.list_employee_records(search="2501")
    assert [row["character_name"] for row in by_cid] == ["Dmitri Sarkaar"]

    by_status = store.list_employee_records(status="Fired")
    assert [row["character_name"] for row in by_status] == ["Robin Mutneja"]
    assert by_status[0]["reason"] == "Repeated no-shows"
    assert by_status[0]["position"] == "Mechanic"
    store.close()


def test_update_employee_record_rejects_an_unknown_position(tmp_path) -> None:
    store = ReceiptStore(tmp_path / "hayes.sqlite3")
    record_id = store.create_employee_record(
        character_name="Dmitri Sarkaar", character_id="2501", date_joined="2026-09-01", actor_id="b"
    )

    try:
        store.update_employee_record(
            record_id,
            status="Active",
            position="Supervisor",
            reason="",
            date_joined="2026-09-01",
            date_left="",
            noc_status="Pending",
            actor_id="boss-1",
        )
    except ValueError as error:
        assert "unknown position" in str(error).lower()
    else:
        raise AssertionError("Expected a ValueError for an unrecognized position")
    store.close()


def test_update_employee_record_rejects_an_unknown_status(tmp_path) -> None:
    store = ReceiptStore(tmp_path / "hayes.sqlite3")
    record_id = store.create_employee_record(
        character_name="Dmitri Sarkaar", character_id="2501", date_joined="2026-09-01", actor_id="b"
    )

    try:
        store.update_employee_record(
            record_id,
            status="Vacationing",
            position="",
            reason="",
            date_joined="2026-09-01",
            date_left="",
            noc_status="Pending",
            actor_id="boss-1",
        )
    except ValueError as error:
        assert "unknown status" in str(error).lower()
    else:
        raise AssertionError("Expected a ValueError for an unrecognized status")
    store.close()


def test_delete_employee_record_removes_it_and_audits(tmp_path) -> None:
    store = ReceiptStore(tmp_path / "hayes.sqlite3")
    record_id = store.create_employee_record(
        character_name="Dmitri Sarkaar", character_id="2501", date_joined="2026-09-01", actor_id="b"
    )

    store.delete_employee_record(record_id, actor_id="boss-1")

    assert store.get_employee_record(record_id) is None
    audit = store._connection.execute(
        "SELECT event_type FROM audit_events ORDER BY id DESC LIMIT 1"
    ).fetchone()
    assert audit["event_type"] == "employee_record_deleted"
    store.close()