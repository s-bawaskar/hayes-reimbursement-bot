from datetime import datetime

import pytest

from hayes_bot.config import Settings
from hayes_bot.sheets_sync import (
    NOTE,
    SheetsConfig,
    commission_tabs,
    extract_sheet_id,
    format_date,
    history_rows,
    roster_rows,
    sync_all,
    tow_rows,
)
from hayes_bot.storage import ReceiptStore
from hayes_bot.web.app import create_app
from hayes_bot.workflow import IST


class FakeClient:
    def __init__(self, fail_on: str = "") -> None:
        self.tabs: dict[tuple[str, str], list] = {}
        self.fail_on = fail_on

    def write_tab(self, spreadsheet_id: str, title: str, rows: list) -> None:
        if title == self.fail_on:
            raise RuntimeError("boom")
        self.tabs[(spreadsheet_id, title)] = rows


@pytest.fixture
def store(tmp_path):
    store = ReceiptStore(tmp_path / "hayes.sqlite3")
    store.create_profile("u-ann", username="a", ingame_name="Ann", cid="1001", status="approved")
    store.set_profile_role("u-ann", "Mechanic", actor_id="root")
    store.create_profile("u-root", username="r", ingame_name="Root", cid="1", status="approved")
    store.create_employee_record(
        character_name="Ann",
        character_id="1001",
        phone_number="111-2222",
        discord_id="u-ann",
        date_joined="2026-08-10",
        actor_id="u-root",
    )
    store.create_employee_record(
        character_name="Gone Guy",
        character_id="2002",
        date_joined="2026-08-11",
        actor_id="u-root",
    )
    return store


def record_id(store, cid):
    return next(r["id"] for r in store.list_employee_records() if r["character_id"] == cid)


def test_extract_sheet_id_accepts_a_url_or_an_id() -> None:
    url = "https://docs.google.com/spreadsheets/d/1lRWpsDRqHFtc_Z-xoxq/edit?gid=0#gid=0"
    assert extract_sheet_id(url) == "1lRWpsDRqHFtc_Z-xoxq"
    assert extract_sheet_id("  abc123  ") == "abc123"


def test_format_date_uses_the_sheets_day_month_year() -> None:
    assert format_date("2026-08-10") == "10/08/2026"
    assert format_date("2026-08-10T23:30:00+00:00") == "11/08/2026"
    assert format_date(None) == ""


def test_records_default_to_the_roster_workbook() -> None:
    settings = Settings(
        _env_file=None,
        hayes_google_service_account_file="/k.json",
        hayes_sheet_roster_id="https://docs.google.com/spreadsheets/d/ROSTER/edit",
    )
    config = SheetsConfig.from_settings(settings)

    assert config.roster_id == "ROSTER"
    assert config.records_id == "ROSTER"
    assert config.configured


def test_promotion_moves_position_and_shows_on_the_roster(store) -> None:
    rid = record_id(store, "1001")
    store.add_employee_event(
        rid, event_type="Promoted", event_date="2026-09-14", to_position="Lead Mechanic",
        actor_id="u-root",
    )  # fmt: skip

    assert store.get_employee_record(rid)["position"] == "Lead Mechanic"
    rows = roster_rows(store, active_only=True)
    header, ann = rows[1], rows[2]
    assert rows[0] == [NOTE]
    assert ann[header.index("Rank")] == "Lead Mechanic"
    assert ann[header.index("Last Promotion Date")] == "14/09/2026"
    assert ann[header.index("Joining Date")] == "10/08/2026"


def test_strikes_count_cap_and_need_a_reason(store) -> None:
    rid = record_id(store, "1001")
    with pytest.raises(ValueError, match="reason"):
        store.add_employee_event(rid, event_type="Strike", event_date="2026-09-01", actor_id="r")
    for _ in range(3):
        store.add_employee_event(
            rid, event_type="Strike", event_date="2026-09-01", reason="late", actor_id="r"
        )
    with pytest.raises(ValueError, match="3 strikes"):
        store.add_employee_event(
            rid, event_type="Strike", event_date="2026-09-02", reason="late", actor_id="r"
        )
    store.add_employee_event(
        rid, event_type="Strike Removed", event_date="2026-09-03", actor_id="r"
    )

    assert store.strike_count(rid) == 2
    header, ann = roster_rows(store, active_only=True)[1:3]
    assert ann[header.index("Strikes")] == "2/3"


def test_promotion_needs_a_destination_and_dates_are_validated(store) -> None:
    rid = record_id(store, "1001")
    with pytest.raises(ValueError, match="position"):
        store.add_employee_event(rid, event_type="Promoted", event_date="2026-09-01", actor_id="r")
    with pytest.raises(ValueError, match="date"):
        store.add_employee_event(rid, event_type="Note", event_date="31/09/2026", actor_id="r")


def test_event_changes_are_audited_and_deleting_a_record_removes_its_events(store) -> None:
    rid = record_id(store, "2002")
    event_id = store.add_employee_event(
        rid, event_type="Note", event_date="2026-09-01", reason="hi", actor_id="u-root"
    )
    store.delete_employee_event(event_id, actor_id="u-root")
    store.add_employee_event(rid, event_type="Note", event_date="2026-09-02", actor_id="u-root")
    store.delete_employee_record(rid, actor_id="u-root")

    kinds = [e["event_type"] for e in store.list_audit_events(limit=50)]
    assert "employee_event_added" in kinds and "employee_event_deleted" in kinds
    assert store.list_employee_events(rid) == []


def test_history_rows_list_every_event_with_who_logged_it(store) -> None:
    rid = record_id(store, "1001")
    store.add_employee_event(
        rid, event_type="Strike", event_date="2026-09-01", reason="late", actor_id="u-root"
    )

    rows = history_rows(store)

    assert rows[2][:4] == ["01/09/2026", "Ann", "1001", "Strike"]
    assert rows[2][6] == "late" and rows[2][7] == "Root"


def test_commission_tab_mirrors_the_sheet_columns(store) -> None:
    period = store.create_period("2026-08-10", "2026-08-16")
    store.ensure_commission_payments_for_period(period, amount_due_cents=1_500_000)
    due = next(r for r in store.list_commission_payments(period) if r["discord_id"] == "u-ann")
    store.set_commission_paid(due["id"], True, actor_id="u-root")

    (title, rows), = commission_tabs(store)

    assert title == "Site Week 10-08-26"
    assert rows[1] == ["WEEK 10/08/26 to 16/08/26"]
    header = rows[2]
    ann = next(r for r in rows[3:] if r and r[1] == "Ann")
    assert ann[header.index("PHONE NO.")] == "111-2222"
    assert ann[header.index("AMOUNT")] == 15000
    assert ann[header.index("PAID/UNPAID")] == "PAID"
    assert ann[header.index("SIGNATURE")] == "Root"
    assert rows[-1][-1] == 15000


def test_tow_tab_lists_assignments(store) -> None:
    store.create_tow_truck(
        discord_id="u-ann", deposit_cents=1_000_000, paid=True, date_assigned="2026-08-20",
        truck_model="MLT Flatbed Tow Truck", truck_number="29GVN369", actor_id="u-root",
    )  # fmt: skip

    rows = tow_rows(store)

    assert rows[2][1:3] == ["Ann", "1001"]
    assert rows[2][5:11] == [
        "10000$", "PAID", "MLT Flatbed Tow Truck", "20/08/2026", "29GVN369", "Root",
    ]  # fmt: skip


def test_sync_all_writes_each_configured_sheet_and_survives_a_failing_tab(store) -> None:
    store.create_period("2026-08-10", "2026-08-16")
    config = SheetsConfig(
        service_account_file="/k.json", roster_id="R", records_id="R", commission_id="C", tow_id="T"
    )
    client = FakeClient(fail_on="Site Tow Trucks")

    result = sync_all(store, client, config, now=datetime(2026, 10, 15, 9, 0, tzinfo=IST))

    assert {("R", "Site Roster"), ("R", "Site Employee History"), ("R", "Site Audit Log")} <= set(
        client.tabs
    )
    assert ("C", "Site Week 10-08-26") in client.tabs
    assert ("T", "Site Tow Trucks") not in client.tabs
    assert not result.ok and "Site Tow Trucks" in result.errors[0]
    assert all(t["tab"] != "Site Tow Trucks" for t in result.tabs)


def test_sync_all_with_nothing_configured_reports_it(store) -> None:
    result = sync_all(store, FakeClient(), SheetsConfig())
    assert result.errors == ["No spreadsheet IDs are set."]


def _app(tmp_path, store, **overrides):
    settings = Settings(
        _env_file=None,
        discord_client_id="c",
        discord_client_secret="s",
        flask_secret_key="k",
        hayes_csrf_enabled=False,
        hayes_sarkaar_discord_ids="admin-1",
        hayes_database_path=str(tmp_path / "hayes.sqlite3"),
        **overrides,
    )
    return create_app(settings, store).test_client()


def login(client, discord_id):
    with client.session_transaction() as s:
        s["user"] = {"discord_id": discord_id, "username": discord_id}


def test_managers_can_log_history_but_only_root_can_remove_it(store, tmp_path) -> None:
    store.create_profile("mgr", username="m", ingame_name="Mgr", cid="9", status="approved")
    store.set_profile_role("mgr", "Manager", actor_id="root")
    rid = record_id(store, "1001")
    client = _app(tmp_path, store)

    login(client, "mgr")
    client.post(
        f"/employees/{rid}/history",
        data={"event_type": "Strike", "event_date": "2026-09-01", "reason": "late"},
    )
    page = client.get(f"/employees/{rid}/history").data.decode()
    assert "1/3" in page and "late" in page

    event_id = store.list_employee_events(rid)[0]["id"]
    assert client.post(f"/employees/{rid}/history/{event_id}/delete").status_code == 403
    login(client, "admin-1")
    client.post(f"/employees/{rid}/history/{event_id}/delete")
    assert store.list_employee_events(rid) == []


def test_history_is_closed_to_ordinary_staff(store, tmp_path) -> None:
    rid = record_id(store, "1001")
    client = _app(tmp_path, store)
    login(client, "u-ann")

    assert client.get(f"/employees/{rid}/history").status_code == 403


def test_sheets_page_is_root_only_and_says_when_unconfigured(store, tmp_path) -> None:
    store.create_profile("boss", username="b", ingame_name="Boss", cid="8", status="approved")
    store.set_profile_role("boss", "Boss", actor_id="root")
    client = _app(tmp_path, store)

    login(client, "boss")
    assert client.get("/sheets").status_code == 403
    assert client.post("/sheets/sync").status_code == 403

    login(client, "admin-1")
    assert "Not set up on the server" in client.get("/sheets").data.decode()
    response = client.post("/sheets/sync", follow_redirects=True)
    assert "isn&#39;t set up" in response.data.decode()
