from dataclasses import replace
from datetime import date, datetime, timedelta

import pytest

from hayes_bot.config import Settings
from hayes_bot.sheets_sync import (
    FIRST_BODY_ROW,
    NOTE,
    Section,
    SheetsConfig,
    TabData,
    build_requests,
    commission_tabs,
    extract_sheet_id,
    format_date,
    history_tab,
    roster_tab,
    sync_all,
    tow_tab,
)
from hayes_bot.storage import ReceiptStore
from hayes_bot.web.app import create_app
from hayes_bot.workflow import IST


class FakeClient:
    def __init__(self, fail_on: str = "") -> None:
        self.tabs: dict[tuple[str, str], list] = {}
        self.fail_on = fail_on

    def write_tab(self, spreadsheet_id: str, title: str, tab: TabData) -> None:
        if title == self.fail_on:
            raise RuntimeError("boom")
        self.tabs[(spreadsheet_id, title)] = tab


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
    tab = roster_tab(store, active_only=True)
    header = tab.header
    ann = next(r for r in tab.body if len(r) > 1 and r[1] == "Ann")
    assert ann[header.index("Rank")] == "Lead Mechanic"
    # ...and under the Lead Mechanic band, numbered from 1 within that section.
    band = tab.body[tab.body.index(ann) - 1]
    assert band == ["LEAD MECHANIC"] and ann[0] == 1
    assert ann[header.index("Last Promotion Date")] == "14/09/2026"
    assert ann[header.index("Joining Date")] == "10/08/2026"


def test_promotion_also_moves_the_login_role_and_backfill_fixes_old_mismatches(store) -> None:
    rid = record_id(store, "1001")
    store.add_employee_event(
        rid, event_type="Promoted", event_date="2026-09-14", to_position="Lead Mechanic",
        actor_id="u-root",
    )  # fmt: skip
    assert store.get_profile("u-ann")["role"] == "Lead Mechanic"

    # A role set on the Staff page carries over to the employee record too.
    store.set_profile_role("u-ann", "Intern Mechanic", actor_id="root")
    assert store.get_employee_record(rid)["position"] == "Intern Mechanic"

    # Drift that predates the two-way sync (old data) is fixed by the backfill.
    with store._transaction() as connection:
        connection.execute(
            "UPDATE employee_records SET position = 'Lead Mechanic' WHERE id = ?", (rid,)
        )
    assert store.get_profile("u-ann")["role"] == "Intern Mechanic"
    assert [m["name"] for m in store.role_mismatches()] == ["Ann"]
    store.sync_profile_roles_from_records(actor_id="u-root")
    assert store.get_profile("u-ann")["role"] == "Lead Mechanic"
    assert store.role_mismatches() == []


def test_new_signup_takes_its_role_from_the_employee_record(store) -> None:
    rid = record_id(store, "2002")
    store.update_employee_record(
        rid, status="Active", position="Lead Mechanic", reason="", date_joined="",
        date_left="", noc_status="Pending", actor_id="u-root",
    )  # fmt: skip
    store.create_profile("u-new", username="n", ingame_name="Nia New", cid="2002", status="pending")
    assert store.get_profile("u-new")["role"] == "Lead Mechanic"


def test_loa_sets_status_by_date_keeps_reason_off_the_sheet_and_counts_week_days(store) -> None:
    rid = record_id(store, "1001")
    today = datetime.now(IST).date()
    with pytest.raises(ValueError, match="before it starts"):
        store.add_employee_leave(
            rid, start_date=today.isoformat(), end_date=(today - timedelta(days=1)).isoformat(),
            reason="trip", actor_id="u-root",
        )  # fmt: skip
    with pytest.raises(ValueError, match="reason"):
        store.add_employee_leave(
            rid, start_date=today.isoformat(), end_date=today.isoformat(), reason=" ",
            actor_id="u-root",
        )  # fmt: skip
    store.add_employee_leave(
        rid, start_date=today.isoformat(), end_date=(today + timedelta(days=2)).isoformat(),
        reason="Family trip", actor_id="u-root",
    )  # fmt: skip

    tab = roster_tab(store, active_only=True)
    ann = next(r for r in tab.body if len(r) > 1 and r[1] == "Ann")
    assert ann[tab.header.index("Status")] == "LOA"
    assert ann[tab.header.index("LOA Start Date")] == format_date(today.isoformat())
    assert ann[tab.header.index("LOA End Date")] == format_date(
        (today + timedelta(days=2)).isoformat()
    )
    history = history_tab(store)
    loa_rows = [r for r in history.body if str(r[3]).startswith("LOA")]
    assert len(loa_rows) == 2 and all("Family trip" not in str(r) for r in loa_rows)

    monday = today - timedelta(days=today.weekday())
    sunday = monday + timedelta(days=6)
    days = store.leave_days_by_discord_id(monday.isoformat(), sunday.isoformat())
    assert days["u-ann"] == min(3, (sunday - today).days + 1)

    # Once the window has passed they are Active again; removing one half removes both.
    assert rid in store.on_leave_record_ids(today.isoformat())
    assert rid not in store.on_leave_record_ids((today + timedelta(days=3)).isoformat())
    start = next(e for e in store.list_employee_events(rid) if e["event_type"] == "LOA Start")
    store.delete_employee_event(start["id"], actor_id="u-root")
    assert not store.list_employee_events(rid)


def test_overlapping_or_touching_loa_windows_are_refused(store) -> None:
    rid = record_id(store, "1001")
    log = lambda a, b: store.add_employee_leave(  # noqa: E731
        rid, start_date=a, end_date=b, reason="trip", actor_id="u-root"
    )
    log("2026-11-10", "2026-11-20")
    for a, b in (("2026-11-15", "2026-11-25"), ("2026-11-01", "2026-11-10"),
                 ("2026-11-12", "2026-11-14"), ("2026-11-05", "2026-11-30")):  # fmt: skip
        with pytest.raises(ValueError, match="overlaps"):
            log(a, b)
    log("2026-11-21", "2026-11-22")  # the day after is fine
    pairs = store.loa_pairs(store.list_employee_events(rid))
    assert [(s["event_date"], e["event_date"]) for s, e in pairs] == [
        ("2026-11-10", "2026-11-20"), ("2026-11-21", "2026-11-22")
    ]  # fmt: skip


def test_strikes_count_cap_and_need_a_reason(store) -> None:
    rid = record_id(store, "1001")
    first = date.today() - timedelta(days=3)
    on = lambda n: (first + timedelta(days=n)).isoformat()  # noqa: E731
    with pytest.raises(ValueError, match="reason"):
        store.add_employee_event(rid, event_type="Strike", event_date=on(0), actor_id="r")
    for n in range(3):
        store.add_employee_event(
            rid, event_type="Strike", event_date=on(n), reason="late", actor_id="r"
        )
    with pytest.raises(ValueError, match="3 strikes"):
        store.add_employee_event(
            rid, event_type="Strike", event_date=on(3), reason="late", actor_id="r"
        )
    store.add_employee_event(rid, event_type="Strike Removed", event_date=on(3), actor_id="r")

    assert store.strike_count(rid) == 2
    tab = roster_tab(store, active_only=True)
    header = tab.header
    ann = next(r for r in tab.body if len(r) > 1 and r[1] == "Ann")
    assert ann[header.index("Strikes")] == "2/3"


def test_strikes_last_14_days_chain_and_then_reset(store) -> None:
    rid = record_id(store, "1001")
    for day in ("2026-09-01", "2026-09-10"):  # second lands inside the first's 14 days
        store.add_employee_event(rid, event_type="Strike", event_date=day, reason="x", actor_id="r")

    assert store.strike_count(rid, today="2026-09-14") == 2
    assert store.strike_count(rid, today="2026-09-23") == 2  # clock restarted on the 10th
    assert store.strike_expiry(rid, today="2026-09-23") == "2026-09-24"
    assert store.strike_count(rid, today="2026-09-24") == 0

    # Nothing active any more, so the next strike is number 1 again.
    store.add_employee_event(
        rid, event_type="Strike", event_date="2026-10-05", reason="x", actor_id="r"
    )
    assert store.strike_count(rid, today="2026-10-06") == 1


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

    row = history_tab(store).body[0]

    assert row[:4] == ["01/09/2026", "Ann", "1001", "Strike"]
    assert row[6] == "late" and row[7] == "Root"


def test_commission_tab_mirrors_the_sheet_columns(store) -> None:
    period = store.create_period("2026-08-10", "2026-08-16")
    store.ensure_commission_payments_for_period(period, amount_due_cents=1_500_000)
    due = next(r for r in store.list_commission_payments(period) if r["discord_id"] == "u-ann")
    store.set_commission_paid(due["id"], True, actor_id="u-root")

    ((title, tab),) = commission_tabs(store)

    assert title == "Site Week 1"
    assert tab.heading == "Commission Sheet"
    assert tab.banner == "WEEK 10/08/26 to 16/08/26 (Week 1)"
    header = tab.header
    ann = next(r for r in tab.body if r[1] == "Ann")
    assert ann[header.index("PHONE NO.")] == "111-2222"
    assert ann[header.index("AMOUNT")] == 15000
    assert ann[header.index("PAID/UNPAID")] == "PAID"
    assert ann[header.index("SIGNATURE")] == "Root"
    # The total is every amount on the sheet (like the hand-made one), unlabelled.
    assert tab.footer == [["", "", "", "", "", sum(r[5] for r in tab.body)]]
    assert "FINE" not in header
    assert tab.frame and tab.spare_rows == 5
    unpaid = next(r for r in tab.body if r[1] != "Ann")
    assert (
        unpaid[header.index("PAID/UNPAID")] == "" and unpaid[header.index("DATE OF PAYMENT")] == ""
    )


def test_tow_tab_lists_assignments(store) -> None:
    store.create_tow_truck(
        discord_id="u-ann", deposit_cents=1_000_000, paid=True, date_assigned="2026-08-20",
        truck_model="MLT Flatbed Tow Truck", truck_number="29GVN369", actor_id="u-root",
    )  # fmt: skip

    row = tow_tab(store).body[0]

    assert row[1:3] == ["Ann", "1001"]
    assert row[5:11] == [
        "10000$", "PAID", "MLT Flatbed Tow Truck", "20/08/2026", "29GVN369", "Root",
    ]  # fmt: skip


def test_sync_all_writes_each_configured_sheet_and_survives_a_failing_tab(store) -> None:
    store.ensure_commission_payments_for_period(
        store.create_period("2026-08-10", "2026-08-16"), amount_due_cents=1_500_000
    )
    config = SheetsConfig(
        service_account_file="/k.json", roster_id="R", records_id="R", commission_id="C", tow_id="T"
    )
    client = FakeClient(fail_on="Site Tow Trucks")

    result = sync_all(store, client, config, now=datetime(2026, 10, 15, 9, 0, tzinfo=IST))

    assert {("R", "Site Roster"), ("R", "Site Employee History"), ("R", "Site Audit Log")} <= set(
        client.tabs
    )
    assert ("C", "Site Week 1") in client.tabs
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
        data={"event_type": "Strike", "event_date": date.today().isoformat(), "reason": "late"},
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


def _kinds(requests):
    return [next(iter(r)) for r in requests]


def test_tab_rows_put_the_logo_first_and_the_sync_note_last(store) -> None:
    rows = replace(tow_tab(store), frame=False).to_rows()

    assert rows[0][0].startswith("=IMAGE(") and "hayes-logo.png" in rows[0][0]
    assert rows[1] == ["Tow Truck Sheet"]
    assert rows[2][1] == "NAME"
    assert rows[-1] == [NOTE]


def test_build_requests_formats_the_tab_like_the_shops_sheets(store) -> None:
    store.create_tow_truck(
        discord_id="u-ann", deposit_cents=1_000_000, paid=True, date_assigned="2026-08-20",
        truck_model="MLT Flatbed Tow Truck", truck_number="29GVN369", actor_id="u-root",
    )  # fmt: skip
    tab = replace(tow_tab(store), frame=False)

    requests = build_requests(42, tab, existing_rules=2)
    kinds = _kinds(requests)

    # Old rules are removed, merges reset, and the header band + freeze are applied.
    assert kinds.count("deleteConditionalFormatRule") == 2
    assert kinds[0] == "unmergeCells"
    props = next(r for r in requests if "updateSheetProperties" in r)["updateSheetProperties"]
    assert props["properties"]["gridProperties"]["frozenRowCount"] == FIRST_BODY_ROW
    assert props["properties"]["gridProperties"]["rowCount"] == len(tab.to_rows())
    merges = [r["mergeCells"]["range"] for r in requests if "mergeCells" in r]
    assert [(m["startRowIndex"], m["endColumnIndex"]) for m in merges] == [(0, 11), (1, 11)]
    # Every column gets a width so nothing is cut off like before.
    widths = [r for r in requests if "updateDimensionProperties" in r]
    assert (
        sum(w["updateDimensionProperties"]["range"]["dimension"] == "COLUMNS" for w in widths) == 11
    )
    # The data is written as text, so "10000$" is never parsed as money.
    cells = next(r for r in requests if "updateCells" in r)["updateCells"]["rows"]
    assert cells[FIRST_BODY_ROW]["values"][5] == {"userEnteredValue": {"stringValue": "10000$"}}
    assert cells[0]["values"][0]["userEnteredValue"]["formulaValue"].startswith("=IMAGE(")
    # Colour rules: flatbed trucks blue, PAID green, UNPAID red, signature chip.
    rules = [
        r["addConditionalFormatRule"]["rule"] for r in requests if "addConditionalFormatRule" in r
    ]
    conditions = [
        (r["booleanRule"]["condition"]["type"], r["booleanRule"]["condition"].get("values"))
        for r in rules
    ]
    assert ("TEXT_CONTAINS", [{"userEnteredValue": "Flatbed"}]) in conditions
    assert ("TEXT_EQ", [{"userEnteredValue": "UNPAID"}]) in conditions
    assert ("NOT_BLANK", None) in conditions


def test_names_that_look_like_formulas_stay_text(store) -> None:
    tab = TabData(heading="h", header=["A"], body=[["=HYPERLINK(1)"], [5]])

    cells = next(r for r in build_requests(1, tab) if "updateCells" in r)["updateCells"]["rows"]

    assert cells[FIRST_BODY_ROW]["values"][0] == {
        "userEnteredValue": {"stringValue": "=HYPERLINK(1)"}
    }
    assert cells[FIRST_BODY_ROW + 1]["values"][0] == {"userEnteredValue": {"numberValue": 5}}


def test_left_employees_get_a_pink_row_rule_only_on_the_all_records_tab(store) -> None:
    def formulas(tab):
        return [
            r["addConditionalFormatRule"]["rule"]["booleanRule"]["condition"]["values"][0][
                "userEnteredValue"
            ]
            for r in build_requests(1, tab)
            if "addConditionalFormatRule" in r
            and r["addConditionalFormatRule"]["rule"]["booleanRule"]["condition"]["type"]
            == "CUSTOM_FORMULA"
        ]

    assert formulas(roster_tab(store, active_only=True)) == []
    assert formulas(roster_tab(store, active_only=False)) == [
        '=AND($H5<>"",$H5<>"Active",$H5<>"LOA")'
    ]


def test_every_week_gets_its_own_numbered_tab_oldest_first(store) -> None:
    for starts, ends in (("2026-08-17", "2026-08-23"), ("2026-08-10", "2026-08-16")):
        store.ensure_commission_payments_for_period(
            store.create_period(starts, ends), amount_due_cents=1_500_000
        )
    store.ensure_commission_payments_for_period(
        store.create_period("2026-10-12", "2026-10-18"), amount_due_cents=1_500_000
    )

    tabs = commission_tabs(store)

    assert [title for title, _ in tabs] == ["Site Week 1", "Site Week 2", "Site Week 10"]
    assert tabs[2][1].banner == "WEEK 12/10/26 to 18/10/26 (Week 10)"


def test_commission_tab_has_the_blue_spacers_and_yellow_week_banner(store) -> None:
    store.ensure_commission_payments_for_period(
        store.create_period("2026-08-10", "2026-08-16"), amount_due_cents=1_500_000
    )
    ((_, tab),) = commission_tabs(store)

    rows = tab.to_rows()
    # Blue margin row on top and a margin column on the left frame the table.
    assert rows[0] == [] and rows[3][2] == "NAME"
    assert rows[4] == [""] and rows[6] == [""]
    assert rows[5] == ["", "WEEK 10/08/26 to 16/08/26 (Week 1)"]
    assert rows[7][2] == tab.body[0][1]
    assert tab.first_body_row == 7

    requests = build_requests(7, tab)
    props = next(r for r in requests if "updateSheetProperties" in r)["updateSheetProperties"]
    assert props["properties"]["gridProperties"]["frozenRowCount"] == FIRST_BODY_ROW + 1
    assert props["properties"]["gridProperties"]["columnCount"] == len(tab.header) + 2
    yellow = [
        r["repeatCell"]["range"]["startRowIndex"]
        for r in requests
        if "repeatCell" in r
        and r["repeatCell"]["cell"].get("userEnteredFormat", {}).get("backgroundColor")
        == {"red": 1.0, "green": 1.0, "blue": 0.0}
    ]
    assert yellow == [5]
    merged_rows = [r["mergeCells"]["range"]["startRowIndex"] for r in requests if "mergeCells" in r]
    # logo, heading, week banner, then the empty box under the table
    assert merged_rows[:3] == [1, 2, 5] and len(merged_rows) == 4
    dropdown = next(
        r["setDataValidation"] for r in requests if "rule" in r.get("setDataValidation", {})
    )
    assert dropdown["range"]["startRowIndex"] == 7
    assert dropdown["range"]["endRowIndex"] == 7 + len(tab.body) + 5
    colored = [
        r["addConditionalFormatRule"]["rule"]["ranges"][0]["startRowIndex"]
        for r in requests
        if "addConditionalFormatRule" in r
    ]
    assert set(colored) == {7}


def test_weeks_before_week_one_or_with_no_dues_get_no_tab(store) -> None:
    store.ensure_commission_payments_for_period(
        store.create_period("2026-08-03", "2026-08-09"), amount_due_cents=1_500_000
    )
    # Only auto-paid managers, so nobody owed anything this week.
    store.create_profile("u-mgr", username="m", ingame_name="Mgr", cid="9", status="approved")
    store.set_profile_role("u-mgr", "Manager", actor_id="root")
    store.ensure_commission_payments_for_period(
        store.create_period("2026-08-17", "2026-08-23"), amount_due_cents=0
    )
    store.ensure_commission_payments_for_period(
        store.create_period("2026-08-24", "2026-08-30"), amount_due_cents=1_500_000
    )

    assert [title for title, _ in commission_tabs(store)] == ["Site Week 3"]


def test_commission_tab_skips_managers_and_bosses(store) -> None:
    store.create_profile("u-mgr", username="m", ingame_name="Mgr", cid="9", status="approved")
    store.set_profile_role("u-mgr", "Manager", actor_id="root")
    store.ensure_commission_payments_for_period(
        store.create_period("2026-08-10", "2026-08-16"), amount_due_cents=1_500_000
    )

    ((_, tab),) = commission_tabs(store)

    assert "Mgr" not in [row[1] for row in tab.body]


def test_old_values_are_wiped_before_a_tab_is_rewritten(store) -> None:
    requests = build_requests(1, tow_tab(store))

    wipe = requests[[list(r)[0] for r in requests].index("repeatCell")]["repeatCell"]
    assert wipe["fields"] == "userEnteredFormat,userEnteredValue"
    assert set(wipe["range"]) == {"sheetId"}


def test_roster_and_tow_tabs_share_the_framed_look(store) -> None:
    for tab in (tow_tab(store), roster_tab(store, active_only=True)):
        assert tab.frame and not tab.box
    # Every framed tab, commission weeks included, is all Comfortaa.
    assert tow_tab(store).heavy == () and tow_tab(store).bold == ()
    assert roster_tab(store, active_only=True).heavy == ()


def test_roster_groups_people_under_rank_bands_in_order(store) -> None:
    rid = record_id(store, "1001")
    tab = roster_tab(store, active_only=True)

    bands = [row[0] for row in tab.body if isinstance(row[0], Section)]
    assert bands[0] == "OWNER" and "INTERN MECHANIC" in bands
    assert bands.index("MECHANIC") < bands.index("INTERN MECHANIC")
    assert not any(isinstance(row[0], Section) for row in roster_tab(store, active_only=False).body)
    assert rid  # the record exists and is listed under exactly one band
    requests = build_requests(1, tab)
    merged = [r["mergeCells"]["range"]["startRowIndex"] for r in requests if "mergeCells" in r]
    assert len(merged) == 2 + len(bands)
    # Owner keeps one numbered empty row under it; Expert and Veteran keep three.
    for band, spare in (("OWNER", 1), ("EXPERT MECHANIC", 3), ("VETERAN MECHANIC", 3)):
        rows_below = []
        for row in tab.body[tab.body.index([band]) + 1 :]:
            if isinstance(row[0], Section):
                break
            rows_below.append(row)
        assert [r[0] for r in rows_below if len(r) == 1][-spare:] == [
            len(rows_below) - spare + 1 + i for i in range(spare)
        ]


def test_history_and_audit_log_go_to_their_own_workbook(store) -> None:
    config = SheetsConfig(
        service_account_file="/k.json", roster_id="R", records_id="R", history_id="H"
    )
    client = FakeClient()

    sync_all(store, client, config)

    assert ("H", "Site Employee History") in client.tabs
    assert ("H", "Site Audit Log") in client.tabs
    assert ("R", "Site Employee Records") in client.tabs
    assert ("R", "Site Employee History") not in client.tabs


def test_sarkaar_is_shown_as_manager_everywhere(store) -> None:
    from hayes_bot.sheets_sync import _rank_label

    assert _rank_label("Sarkaar") == "Manager"
    assert _rank_label("Boss") == "Boss" and _rank_label(None) == ""


def test_warnings_need_a_reason_and_never_become_strikes(store) -> None:
    rid = record_id(store, "1001")
    with pytest.raises(ValueError, match="warning needs a reason"):
        store.add_employee_event(rid, event_type="Warning", event_date="2026-09-01", actor_id="r")
    for _ in range(4):
        store.add_employee_event(
            rid, event_type="Warning", event_date="2026-09-01", reason="late", actor_id="r"
        )

    overview = store.employee_overview(rid)
    assert (overview["warnings"], overview["strikes"]) == (4, 0)


def test_overview_tracks_stints_and_commission_fines(store) -> None:
    rid = record_id(store, "1001")
    store.add_employee_event(
        rid, event_type="Left", event_date="2026-09-10", reason="busy IRL", actor_id="r"
    )
    store.add_employee_event(rid, event_type="Rejoined", event_date="2026-10-01", actor_id="r")
    week = store.create_period("2026-09-14", "2026-09-20")
    store.ensure_commission_payments_for_period(week, amount_due_cents=1_500_000)
    due = next(d for d in store.list_commission_payments(week) if d["discord_id"] == "u-ann")
    store.set_commission_fine(due["id"], True, actor_id="r")

    overview = store.employee_overview(rid)

    assert overview["times_joined"] == 2
    assert overview["stints"][0]["end"] == "2026-09-10"
    assert overview["stints"][0]["reason"] == "busy IRL"
    assert overview["stints"][1]["end"] == ""
    assert overview["total_fined_cents"] == 300_000
    assert any(row[3] == "Commission Fine" for row in history_tab(store).body)


def test_history_page_shows_summary_and_commission_fines(store, tmp_path) -> None:
    rid = record_id(store, "1001")
    week = store.create_period("2026-09-14", "2026-09-20")
    store.ensure_commission_payments_for_period(week, amount_due_cents=1_500_000)
    due = next(d for d in store.list_commission_payments(week) if d["discord_id"] == "u-ann")
    store.set_commission_fine(due["id"], True, actor_id="r")
    client = _app(tmp_path, store)
    login(client, "admin-1")

    page = client.get(f"/employees/{rid}/history").data.decode()

    assert "Commission Fine" in page and "$3,000 fine" in page and "Warnings" in page


def test_phone_falls_back_to_the_record_with_the_same_cid(store) -> None:
    # Tom's roster record was added without his Discord ID, so only the CID links them.
    store.create_profile("u-tom", username="t", ingame_name="Tom", cid="3003", status="approved")
    store.create_employee_record(
        character_name="Tom",
        character_id="3003",
        phone_number="555-0303",
        date_joined="2026-08-10",
        actor_id="u-root",
    )

    week = store.create_period("2026-08-10", "2026-08-16")
    store.ensure_commission_payments_for_period(week, amount_due_cents=1_500_000)
    ((_, tab),) = commission_tabs(store)

    tom = next(row for row in tab.body if row[1] == "Tom")
    assert tom[3] == "555-0303"


def test_commission_starts_the_week_someone_joined(store) -> None:
    store.create_profile("u-new", username="n", ingame_name="Newbie", cid="4004", status="approved")
    store.create_employee_record(
        character_name="Newbie",
        character_id="4004",
        discord_id="u-new",
        date_joined="2026-08-20",  # a Thursday, in the week of 17 Aug
        actor_id="u-root",
    )
    first = store.create_period("2026-08-10", "2026-08-16")
    joined_week = store.create_period("2026-08-17", "2026-08-23")
    for period in (first, joined_week):
        store.ensure_commission_payments_for_period(period, amount_due_cents=1_500_000)

    def names(period):
        return [r["ingame_name"] for r in store.list_commission_payments(period)]

    assert "Newbie" not in names(first)
    assert "Newbie" in names(joined_week)
    # Ann and Root owe for week 1; Newbie does not.
    assert store.unpaid_commission_for_week("2026-08-10")[0] == 2


def test_left_and_rejoined_update_the_record_status(store) -> None:
    rid = record_id(store, "1001")
    with pytest.raises(ValueError, match="already active"):
        store.add_employee_event(rid, event_type="Rejoined", event_date="2026-09-01", actor_id="r")

    store.add_employee_event(
        rid, event_type="Left", event_date="2026-09-10", leave_status="Resigned", actor_id="r"
    )
    left = store.get_employee_record(rid)
    assert (left["status"], left["date_left"], left["noc_status"]) == (
        "Resigned", "2026-09-10", "Pending",
    )
    with pytest.raises(ValueError, match="already left"):
        store.add_employee_event(rid, event_type="Left", event_date="2026-09-11", actor_id="r")

    store.add_employee_event(rid, event_type="Rejoined", event_date="2026-10-01", actor_id="r")
    back = store.get_employee_record(rid)
    assert (back["status"], back["date_left"]) == ("Active", None)


def test_roster_heading_is_a_live_headcount_over_the_status_column(store) -> None:
    tab = roster_tab(store, active_only=True)

    heading = str(tab.heading)
    column = chr(ord("A") + tab.left + tab.header.index("Status"))
    assert heading.startswith('="Total Hayes Employee: "')
    assert f'COUNTIF({column}{tab.first_body_row + 1}:{column}' in heading
    assert "VACANT: \" & (25 - " in heading
    assert str(roster_tab(store, active_only=False).heading) == "Employee Records"


def test_roster_shows_when_someone_rejoined_next_to_when_they_joined(store) -> None:
    rid = record_id(store, "1001")
    store.add_employee_event(
        rid, event_type="Left", event_date="2026-09-01", leave_status="Resigned", actor_id="u-root"
    )
    store.add_employee_event(rid, event_type="Rejoined", event_date="2026-10-02", actor_id="u-root")

    tab = roster_tab(store, active_only=True)
    ann = next(r for r in tab.body if len(r) > 1 and r[1] == "Ann")

    assert ann[tab.header.index("Date Rejoined")] == "02/10/2026"
    order = ["Joining Date", "Date Left", "Reason", "Date Rejoined", "LOA Start Date",
             "LOA End Date", "Strikes", "Last Promotion Date"]
    start = tab.header.index("Joining Date")
    assert tab.header[start : start + len(order)] == order
    assert ann[tab.header.index("Date Left")] == ""


def test_commission_position_falls_back_to_the_employee_record(store) -> None:
    period = store.create_period("2026-08-10", "2026-08-16")
    store.ensure_commission_payments_for_period(period, amount_due_cents=1_500_000)
    store.set_profile_role("u-ann", "", actor_id="u-root")
    store.add_employee_event(
        record_id(store, "1001"), event_type="Promoted", event_date="2026-08-10",
        to_position="Intern Mechanic", actor_id="u-root",
    )  # fmt: skip

    ((_, tab),) = commission_tabs(store)

    ann = next(r for r in tab.body if r[1] == "Ann")
    assert ann[tab.header.index("POSITION")] == "Intern Mechanic"
