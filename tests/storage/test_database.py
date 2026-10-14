from datetime import datetime, timedelta
from decimal import Decimal

import pytest

from hayes_bot.calculation import ParsedReceipt, RepairLine, RepairType
from hayes_bot.storage import ReceiptStore


def parsed_receipt(*lines: RepairLine) -> ParsedReceipt:
    return ParsedReceipt(Decimal("100"), tuple(lines))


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
    period_id = store.create_period("2026-09-14", "2026-09-20")

    receipt_id, status, contribution_cents = store.save_web_receipt(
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
    assert row["ticket_id"] is None
    assert row["author_id"] == "user-1"
    assert row["message_id"].startswith("web:")
    assert row["channel_id"] == "web:user-1"
    store.close()


def test_save_web_receipt_queues_a_review_required_result_at_zero(tmp_path) -> None:
    store = ReceiptStore(tmp_path / "hayes.sqlite3")
    period_id = store.create_period("2026-09-14", "2026-09-20")

    receipt_id, status, contribution_cents = store.save_web_receipt(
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


def test_list_receipts_by_submitter_returns_only_that_submitters_receipts(tmp_path) -> None:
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

def test_ensure_commission_payments_exempts_leadership_and_is_idempotent(tmp_path) -> None:
    store = ReceiptStore(tmp_path / "hayes.sqlite3")
    store.create_profile(
        "user-1", username="mech", ingame_name="Mechanic One", cid="1", status="approved"
    )
    store.create_profile(
        "boss-1", username="boss", ingame_name="Boss One", cid="2", status="approved"
    )
    store.create_profile(
        "pending-1", username="new", ingame_name="Pending One", cid="3", status="pending"
    )
    store.set_profile_role("boss-1", "Boss", actor_id="root")
    period_id = store.create_period("2026-09-14", "2026-09-20")

    store.ensure_commission_payments_for_period(period_id, amount_due_cents=1_500_000)
    store.ensure_commission_payments_for_period(period_id, amount_due_cents=999)

    rows = {row["discord_id"]: row for row in store.list_commission_payments(period_id)}
    assert set(rows) == {"user-1", "boss-1"}
    assert (rows["user-1"]["amount_due_cents"], rows["user-1"]["paid"]) == (1_500_000, 0)
    assert rows["user-1"]["paid_at"] is None and rows["user-1"]["marked_by"] is None
    assert (rows["boss-1"]["amount_due_cents"], rows["boss-1"]["paid"]) == (0, 1)
    assert rows["boss-1"]["paid_at"] is not None and rows["boss-1"]["marked_by"] == "system"
    store.close()


def test_pending_commission_for_week_skips_leadership_root_and_other_weeks(tmp_path) -> None:
    store = ReceiptStore(tmp_path / "hayes.sqlite3")
    for discord_id, cid in (("mech-1", "1"), ("mech-2", "2"), ("promoted-1", "3"), ("root-1", "4")):
        store.create_profile(
            discord_id, username=discord_id, ingame_name=discord_id, cid=cid, status="approved"
        )
    last_week = store.create_period("2026-09-14", "2026-09-20")
    this_week = store.create_period("2026-09-21", "2026-09-27")
    store.ensure_commission_payments_for_period(last_week, amount_due_cents=1_500_000)
    store.ensure_commission_payments_for_period(this_week, amount_due_cents=1_500_000)
    # Promoted after their dues were created -- still shouldn't count.
    store.set_profile_role("promoted-1", "Manager", actor_id="root-1")
    paid = next(
        row for row in store.list_commission_payments(this_week) if row["discord_id"] == "mech-2"
    )
    store.set_commission_paid(paid["id"], True, actor_id="root-1")

    assert store.unpaid_commission_for_week(
        "2026-09-21", exclude_discord_ids={"root-1"}
    ) == (1, 1_500_000)
    assert store.unpaid_commission_for_week(
        "2026-09-14", exclude_discord_ids={"root-1"}
    ) == (2, 3_000_000)
    assert store.unpaid_commission_for_week("2026-09-07") == (0, 0)
    store.close()


def _commission_week(tmp_path):
    store = ReceiptStore(tmp_path / "hayes.sqlite3")
    for discord_id, cid in (("mech-1", "1"), ("mech-2", "2")):
        store.create_profile(
            discord_id, username=discord_id, ingame_name=discord_id, cid=cid, status="approved"
        )
    period_id = store.create_period("2026-09-21", "2026-09-27")
    store.ensure_commission_payments_for_period(period_id, amount_due_cents=1_500_000)
    dues = {row["discord_id"]: row for row in store.list_commission_payments(period_id)}
    return store, period_id, dues


def test_unpaid_commission_skips_disabled_accounts(tmp_path) -> None:
    store, _, _ = _commission_week(tmp_path)
    store.set_profile_status("mech-2", "disabled", actor_id="root-1")

    assert store.unpaid_commission_for_week("2026-09-21") == (1, 1_500_000)
    store.close()


def test_waived_commission_is_settled_but_not_paid(tmp_path) -> None:
    store, period_id, dues = _commission_week(tmp_path)

    store.waive_commission(dues["mech-1"]["id"], "LOA", actor_id="root-1")

    due = store.get_commission_payment(dues["mech-1"]["id"])
    assert (due["waived"], due["paid"], due["waive_reason"]) == (1, 0, "LOA")
    assert store.unpaid_commission_for_week("2026-09-21") == (1, 1_500_000)
    assert not store.has_unpaid_commission_dues("mech-1")
    next_week = store.create_period("2026-09-28", "2026-10-04")
    assert store.commission_status_for("mech-1", next_week)["overdue_weeks"] == 0
    events = [e["event_type"] for e in store.list_audit_events(limit=50)]
    assert "commission_waived" in events
    store.close()


def test_unwaive_makes_the_commission_owed_again(tmp_path) -> None:
    store, _, dues = _commission_week(tmp_path)
    store.waive_commission(dues["mech-1"]["id"], "Other", "Joined Saturday", actor_id="root-1")

    store.unwaive_commission(dues["mech-1"]["id"], actor_id="root-1")

    due = store.get_commission_payment(dues["mech-1"]["id"])
    assert (due["waived"], due["waive_reason"], due["waive_note"]) == (0, None, None)
    assert store.unpaid_commission_for_week("2026-09-21") == (2, 3_000_000)
    store.close()


@pytest.mark.parametrize(
    ("reason", "note", "message"),
    [
        ("Holiday", "", "Pick a reason"),
        ("Other", "  ", "Add a note"),
        ("LOA", "x" * 201, "under 200"),
    ],
)
def test_waive_rejects_bad_reasons(tmp_path, reason, note, message) -> None:
    store, _, dues = _commission_week(tmp_path)

    with pytest.raises(ValueError, match=message):
        store.waive_commission(dues["mech-1"]["id"], reason, note, actor_id="root-1")
    store.close()


def test_waive_refuses_a_paid_or_already_waived_due(tmp_path) -> None:
    store, _, dues = _commission_week(tmp_path)
    store.set_commission_paid(dues["mech-1"]["id"], True, actor_id="root-1")
    store.waive_commission(dues["mech-2"]["id"], "LOA", actor_id="root-1")

    with pytest.raises(ValueError, match="already paid"):
        store.waive_commission(dues["mech-1"]["id"], "LOA", actor_id="root-1")
    with pytest.raises(ValueError, match="already waived"):
        store.waive_commission(dues["mech-2"]["id"], "LOA", actor_id="root-1")
    store.close()


def test_payout_totals_since_compares_instants_not_offset_strings(tmp_path) -> None:
    store = ReceiptStore(tmp_path / "hayes.sqlite3")
    for author_id, paid_at in (
        # 00:30 IST Monday, stored with a UTC offset -- inside the week.
        ("inside", "2026-09-20T19:00:00+00:00"),
        # 23:30 IST Sunday -- the previous week.
        ("outside", "2026-09-20T18:00:00+00:00"),
    ):
        store._connection.execute(
            "INSERT INTO payouts (author_id, total_cents, paid_by, paid_at) VALUES (?, 100, ?, ?)",
            (author_id, "admin-1", paid_at),
        )
    store._connection.commit()

    rows = store.payout_totals_by_author(since="2026-09-21T00:00:00+05:30")

    assert [row["author_id"] for row in rows] == ["inside"]
    assert len(store.payout_totals_by_author()) == 2
    store.close()


def submit(store: ReceiptStore, author_id: str = "user-1", repair: RepairType = RepairType.DOOR):
    """Save an auto-approved web receipt; returns its receipts row."""
    period_id = store.create_period("2026-09-14", "2026-09-20")
    receipt_id, _status, _cents = store.save_web_receipt(
        author_id=author_id,
        submitted_at="2026-09-16T12:00:00+05:30",
        content=f"Repairs: {repair.value} x1 -100%",
        period_id=period_id,
        parsed=parsed_receipt(RepairLine(repair)),
    )
    return store.get_receipt_by_id(receipt_id)


def test_reject_receipt_requires_a_reason(tmp_path) -> None:
    store = ReceiptStore(tmp_path / "hayes.sqlite3")
    receipt = submit(store)

    with pytest.raises(ValueError, match="reason"):
        store.reject_receipt(receipt["message_id"], actor_id="admin-1", reason=" ")

    assert store.get_receipt_by_id(receipt["id"])["status"] == "approved"
    store.close()


def test_reject_receipt_reverses_an_approved_receipt_and_audits_it(tmp_path) -> None:
    store = ReceiptStore(tmp_path / "hayes.sqlite3")
    receipt = submit(store)
    assert store.unpaid_total_cents("user-1") == 6500

    store.reject_receipt(receipt["message_id"], actor_id="admin-2", reason="Submitted by mistake")

    rejected = store.get_receipt_by_id(receipt["id"])
    assert rejected["status"] == "rejected"
    assert rejected["contribution_cents"] == 0
    assert store.unpaid_total_cents("user-1") == 0
    rejection = store.get_rejection(receipt["id"])
    assert rejection["actor_id"] == "admin-2"
    assert rejection["reason"] == "Submitted by mistake"
    store.close()


def test_get_rejection_returns_none_for_a_receipt_that_was_never_rejected(tmp_path) -> None:
    store = ReceiptStore(tmp_path / "hayes.sqlite3")
    receipt = submit(store)

    assert store.get_rejection(receipt["id"]) is None
    store.close()


def test_reject_receipt_rejects_an_already_rejected_receipt(tmp_path) -> None:
    store = ReceiptStore(tmp_path / "hayes.sqlite3")
    receipt = submit(store)
    store.reject_receipt(receipt["message_id"], actor_id="admin-1", reason="First rejection")

    with pytest.raises(ValueError, match="approval-pending, approved, or review-required"):
        store.reject_receipt(receipt["message_id"], actor_id="admin-1", reason="Second attempt")
    store.close()


def test_list_all_receipts_covers_every_submitter(tmp_path) -> None:
    store = ReceiptStore(tmp_path / "hayes.sqlite3")
    submit(store, "user-1")
    submit(store, "user-2", RepairType.WINDOW)

    assert {row["author_id"] for row in store.list_all_receipts()} == {"user-1", "user-2"}
    store.close()


def _finalize_legacy_ticket(store: ReceiptStore, receipt, *, via: str) -> None:
    """Simulate a bot-era finalized ticket that this receipt belongs to."""
    connection = store._connection
    if via == "channel_id":
        connection.execute(
            "INSERT INTO ticket_finalizations (channel_id, status) VALUES (?, 'FINALIZED')",
            (receipt["channel_id"],),
        )
    else:
        ticket_id = connection.execute(
            "INSERT INTO tickets (employee_name, cid, created_by, created_at) "
            "VALUES ('Employee One', '100', 'user-1', '2026-09-01T00:00:00+05:30')"
        ).lastrowid
        connection.execute(
            "UPDATE receipts SET ticket_id = ? WHERE id = ?", (ticket_id, receipt["id"])
        )
        connection.execute(
            "INSERT INTO ticket_finalizations (channel_id, ticket_id, status) "
            "VALUES ('legacy-channel', ?, 'FINALIZED')",
            (ticket_id,),
        )
    connection.commit()


@pytest.mark.parametrize("via", ["channel_id", "ticket_id"])
def test_reject_receipt_is_blocked_on_a_finalized_legacy_ticket(tmp_path, via: str) -> None:
    store = ReceiptStore(tmp_path / "hayes.sqlite3")
    receipt = submit(store)
    _finalize_legacy_ticket(store, receipt, via=via)

    with pytest.raises(ValueError, match="open ticket"):
        store.reject_receipt(receipt["message_id"], actor_id="admin-1", reason="Too late now")

    unchanged = store.get_receipt_by_id(receipt["id"])
    assert unchanged["status"] == "approved"
    assert unchanged["contribution_cents"] > 0
    store.close()


def test_fill_missing_employee_details_fills_only_blank_fields(tmp_path) -> None:
    store = ReceiptStore(tmp_path / "hayes.sqlite3")
    blank_id = store.create_employee_record(
        character_name="Ajay Vagh", character_id="9282", phone_number="766-5584",
        date_joined="2026-09-01", actor_id="boss-1",
    )
    complete_id = store.create_employee_record(
        character_name="Dino James", character_id="1684", rockstar_license="keep-me",
        phone_number="1", discord_id="2", date_joined="2026-09-01", actor_id="boss-1",
    )
    store.create_employee_record(
        character_name="Someone Else", character_id="7084",
        date_joined="2026-09-01", actor_id="boss-1",
    )

    result = store.fill_missing_employee_details(
        [
            {"character_name": "ajay vagh", "character_id": "9282",
             "phone_number": "000-0000", "rockstar_license": "lic-1", "discord_id": "d-1"},
            {"character_name": "Dino James", "character_id": "1684",
             "rockstar_license": "overwrite-attempt"},
            {"character_name": "Akash Patil", "character_id": "7084", "rockstar_license": "x"},
            {"character_name": "Nobody", "character_id": "1", "rockstar_license": "y"},
        ],
        actor_id="admin-1",
    )

    filled = store.get_employee_record(blank_id)
    assert filled["rockstar_license"] == "lic-1"
    assert filled["discord_id"] == "d-1"
    assert filled["phone_number"] == "766-5584"  # already set, not overwritten
    assert store.get_employee_record(complete_id)["rockstar_license"] == "keep-me"
    assert result["updated"] == ["ajay vagh (CID 9282)"]
    assert result["unchanged"] == ["Dino James (CID 1684)"]
    assert len(result["name_mismatch"]) == 1
    assert result["not_found"] == ["Nobody (CID 1)"]
    audit = store._connection.execute(
        "SELECT event_type, actor_id FROM audit_events ORDER BY id DESC"
    ).fetchone()
    assert audit["event_type"] == "employee_record_details_filled"
    assert audit["actor_id"] == "admin-1"


def test_each_fine_adds_three_thousand_and_clearing_resets(tmp_path) -> None:
    store, _, dues = _commission_week(tmp_path)
    due_id = dues["mech-1"]["id"]

    store.set_commission_fine(due_id, True, actor_id="root-1")
    store.set_commission_fine(due_id, True, actor_id="root-1")

    assert store.get_commission_payment(due_id)["fine_cents"] == 600_000
    assert store.unpaid_commission_for_week("2026-09-21") == (2, 3_600_000)

    store.set_commission_fine(due_id, False, actor_id="root-1")
    due = store.get_commission_payment(due_id)
    assert (due["fine_cents"], due["fine_imposed"]) == (0, 0)
    store.close()


def test_a_paid_due_cant_be_fined(tmp_path) -> None:
    store, _, dues = _commission_week(tmp_path)
    store.set_commission_paid(dues["mech-1"]["id"], True, actor_id="root-1")

    with pytest.raises(ValueError, match="can't be fined"):
        store.set_commission_fine(dues["mech-1"]["id"], True, actor_id="root-1")
    store.close()


def test_outstanding_commissions_lists_every_unpaid_week_up_to_this_one(tmp_path) -> None:
    store, this_week, dues = _commission_week(tmp_path)
    last_week = store.create_period("2026-09-14", "2026-09-20")
    store.ensure_commission_payments_for_period(last_week, amount_due_cents=1_500_000)
    advance = store.create_period("2026-09-28", "2026-10-04")
    store.ensure_commission_payments_for_period(advance, amount_due_cents=1_500_000)
    store.set_commission_paid(dues["mech-2"]["id"], True, actor_id="root-1")

    rows = store.outstanding_commissions(through_starts_on="2026-09-21")

    assert [(r["discord_id"], r["starts_on"]) for r in rows] == [
        ("mech-1", "2026-09-14"),
        ("mech-2", "2026-09-14"),
        ("mech-1", "2026-09-21"),
    ]
    store.close()


def test_list_profiles_orders_pending_then_boss_manager_sarkaar_then_rest(tmp_path) -> None:
    store = ReceiptStore(tmp_path / "hayes.sqlite3")
    people = [
        ("u-mech", "Zed Mech", "approved", "Mechanic"),
        ("u-mgr", "Bea Manager", "approved", "Manager"),
        ("u-new", "New Person", "pending", ""),
        ("u-boss", "Carl Boss", "approved", "Boss"),
        ("u-root", "Ann Root", "approved", "Sarkaar"),
        ("u-old", "Gone Guy", "disabled", "Veteran Mechanic"),
        ("u-intern", "Ian Intern", "approved", "Intern Mechanic"),
        ("u-vet", "Vic Vet", "approved", "Veteran Mechanic"),
    ]
    for i, (discord_id, name, status, role) in enumerate(people):
        store.create_profile(
            discord_id, username=discord_id, ingame_name=name, cid=str(i), status=status
        )
        if role:
            store.set_profile_role(discord_id, role, actor_id="test")

    assert [p["discord_id"] for p in store.list_profiles()] == [
        "u-new",
        "u-boss",
        "u-root",
        "u-mgr",
        "u-vet",
        "u-mech",
        "u-intern",
        "u-old",
    ]
    store.close()
