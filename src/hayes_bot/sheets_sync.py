"""Mirror the site's data into the shop's Google Sheets.

The site database stays the source of truth. Each sync rewrites tabs that the
site owns (all named "Site ...") inside the existing spreadsheets, so the
hand-built tabs and their formatting are never touched. Row builders are plain
functions of the store, so they're testable without any Google connection; the
only thing that talks to Google is `GspreadClient`.
"""

from __future__ import annotations

import json
import re
from collections.abc import Callable
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path
from typing import Protocol

from hayes_bot.storage import ReceiptStore
from hayes_bot.workflow import IST

Rows = list[list[object]]

AUDIT_ROW_LIMIT = 5000
COMMISSION_WEEKS = 12
NOTE = "Synced from the Hayes site. Edits made here are overwritten on the next sync."


class SheetsClient(Protocol):
    def write_tab(self, spreadsheet_id: str, title: str, rows: Rows) -> None: ...


class GspreadClient:
    """Writes tabs through a Google service account (needs the `gspread` package)."""

    def __init__(self, service_account_file: str) -> None:
        import gspread

        self._gspread = gspread
        self._client = gspread.service_account(filename=service_account_file)
        self._books: dict[str, object] = {}

    def write_tab(self, spreadsheet_id: str, title: str, rows: Rows) -> None:
        book = self._books.get(spreadsheet_id)
        if book is None:
            book = self._client.open_by_key(spreadsheet_id)
            self._books[spreadsheet_id] = book
        width = max((len(row) for row in rows), default=1)
        try:
            sheet = book.worksheet(title)
        except self._gspread.WorksheetNotFound:
            sheet = book.add_worksheet(title, rows=max(len(rows) + 10, 50), cols=max(width, 8))
        sheet.clear()
        if sheet.row_count < len(rows) or sheet.col_count < width:
            sheet.resize(rows=max(sheet.row_count, len(rows)), cols=max(sheet.col_count, width))
        sheet.update(values=rows, range_name="A1", value_input_option="RAW")


def extract_sheet_id(value: str) -> str:
    """Accept either a bare spreadsheet ID or a full docs.google.com URL."""
    value = value.strip()
    match = re.search(r"/spreadsheets/d/([A-Za-z0-9_-]+)", value)
    return match.group(1) if match else value


@dataclass(frozen=True)
class SheetsConfig:
    service_account_file: str = ""
    roster_id: str = ""
    commission_id: str = ""
    tow_id: str = ""
    records_id: str = ""

    @classmethod
    def from_settings(cls, settings: object) -> SheetsConfig:
        roster = extract_sheet_id(getattr(settings, "hayes_sheet_roster_id", ""))
        return cls(
            service_account_file=getattr(settings, "hayes_google_service_account_file", "").strip(),
            roster_id=roster,
            commission_id=extract_sheet_id(getattr(settings, "hayes_sheet_commission_id", "")),
            tow_id=extract_sheet_id(getattr(settings, "hayes_sheet_tow_id", "")),
            # The employee records have no sheet of their own yet; keep them
            # in the roster workbook until one is set.
            records_id=extract_sheet_id(getattr(settings, "hayes_sheet_records_id", "")) or roster,
        )

    @property
    def configured(self) -> bool:
        return bool(self.service_account_file) and any(
            (self.roster_id, self.commission_id, self.tow_id, self.records_id)
        )


def format_date(value: str | None) -> str:
    """ISO date or timestamp -> dd/mm/yyyy (IST), the format the sheets use."""
    if not value:
        return ""
    try:
        if len(value) == 10:
            return datetime.strptime(value, "%Y-%m-%d").strftime("%d/%m/%Y")
        return datetime.fromisoformat(value).astimezone(IST).strftime("%d/%m/%Y")
    except ValueError:
        return value


def format_time(value: str | None) -> str:
    if not value:
        return ""
    try:
        return datetime.fromisoformat(value).astimezone(IST).strftime("%d/%m/%Y %H:%M")
    except ValueError:
        return value


def _dollars(cents: int) -> int:
    return cents // 100


def _name_for(store: ReceiptStore, discord_id: str | None) -> str:
    if not discord_id:
        return ""
    profile = store.get_profile(discord_id)
    if profile is not None:
        return profile["ingame_name"]
    record = store.find_employee_record_by_discord_id(discord_id)
    return record["character_name"] if record is not None else discord_id


def _phone_for(store: ReceiptStore, discord_id: str) -> str:
    record = store.find_employee_record_by_discord_id(discord_id)
    return (record["phone_number"] or "") if record is not None else ""


def _with_note(header: list[object], body: Rows) -> Rows:
    return [[NOTE], header, *body]


def _latest(events: list, event_type: str) -> str:
    dates = [e["event_date"] for e in events if e["event_type"] == event_type]
    return format_date(max(dates)) if dates else ""


def roster_rows(store: ReceiptStore, *, active_only: bool) -> Rows:
    """One row per employee record: the roster sheet's columns plus history."""
    events_by_record: dict[int, list] = {}
    for event in store.list_employee_events():
        events_by_record.setdefault(event["employee_record_id"], []).append(event)
    trucks = {t["discord_id"]: t for t in reversed(store.list_tow_trucks())}

    header: list[object] = [
        "Sr. No.", "Name", "CID", "Phone Number", "Discord ID", "Rank", "Status",
        "Rockstar License ID", "Joining Date", "Last Promotion Date", "LOA Start Date",
        "LOA End Date", "Strikes", "Tow Truck", "Vehicle Number", "Date Left", "Reason", "NOC",
    ]  # fmt: skip
    body: Rows = []
    for record in store.list_employee_records(status="Active" if active_only else None):
        events = events_by_record.get(record["id"], [])
        truck = trucks.get(record["discord_id"] or "")
        strikes = store.strike_count(record["id"])
        body.append(
            [
                len(body) + 1,
                record["character_name"],
                record["character_id"],
                record["phone_number"] or "",
                record["discord_id"] or "",
                record["position"] or "",
                record["status"],
                record["rockstar_license"] or "",
                format_date(record["date_joined"]),
                _latest(events, "Promoted"),
                _latest(events, "LOA Start"),
                _latest(events, "LOA End"),
                f"{strikes}/3" if strikes else "",
                truck["truck_model"] if truck else "",
                truck["truck_number"] if truck else "",
                format_date(record["date_left"]),
                record["reason"] or "",
                "" if record["status"] == "Active" else record["noc_status"],
            ]
        )
    return _with_note(header, body)


def history_rows(store: ReceiptStore) -> Rows:
    header: list[object] = [
        "Date", "Name", "CID", "Event", "From", "To", "Reason", "Logged By", "Logged At",
    ]  # fmt: skip
    body: Rows = [
        [
            format_date(e["event_date"]),
            e["character_name"],
            e["character_id"],
            e["event_type"],
            e["from_position"] or "",
            e["to_position"] or "",
            e["reason"] or "",
            _name_for(store, e["created_by"]),
            format_time(e["created_at"]),
        ]
        for e in store.list_employee_events()
    ]
    return _with_note(header, body)


def tow_rows(store: ReceiptStore) -> Rows:
    header: list[object] = [
        "SL NO.", "NAME", "CID", "PHONE NO.", "POSITION", "DEPOSIT", "PAID", "TRUCK NAME",
        "DATE OF ASSIGNMENT", "TOW TRUCK NUMBER", "ASSIGNED BY",
    ]  # fmt: skip
    body: Rows = []
    for truck in store.list_tow_trucks():
        profile = store.get_profile(truck["discord_id"])
        body.append(
            [
                len(body) + 1,
                truck["ingame_name"],
                truck["cid"],
                _phone_for(store, truck["discord_id"]),
                (profile["role"] if profile is not None else "") or "",
                f"{_dollars(truck['deposit_cents'])}$",
                "PAID" if truck["paid"] else "UNPAID",
                truck["truck_model"],
                format_date(truck["date_assigned"]),
                truck["truck_number"],
                _name_for(store, truck["assigned_by"]),
            ]
        )
    return _with_note(header, body)


def commission_tabs(
    store: ReceiptStore, *, weeks: int = COMMISSION_WEEKS
) -> list[tuple[str, Rows]]:
    """One (tab title, rows) per recent week, newest first."""
    header: list[object] = [
        "SL NO.", "NAME", "CID", "PHONE NO.", "POSITION", "AMOUNT", "FINE", "PAID/UNPAID",
        "DATE OF PAYMENT", "SIGNATURE",
    ]  # fmt: skip
    tabs: list[tuple[str, Rows]] = []
    for period in store.list_periods(limit=weeks):
        starts = datetime.strptime(period["starts_on"], "%Y-%m-%d")
        ends = datetime.strptime(period["ends_on"], "%Y-%m-%d")
        body: Rows = []
        total = 0
        for row in store.list_commission_payments(period["id"]):
            if row["waived"]:
                status = "WAIVE OFF"
            else:
                status = "PAID" if row["paid"] else "UNPAID"
                if row["paid"]:
                    total += row["amount_due_cents"] + (row["fine_cents"] or 0)
            body.append(
                [
                    len(body) + 1,
                    row["ingame_name"],
                    row["cid"],
                    _phone_for(store, row["discord_id"]),
                    row["role"] or "",
                    _dollars(row["amount_due_cents"]),
                    _dollars(row["fine_cents"] or 0),
                    status,
                    format_date(row["paid_at"]) if row["paid"] else "--",
                    _name_for(store, row["marked_by"]) if row["paid"] else "",
                ]
            )
        title_row: list[object] = [
            f"WEEK {starts:%d/%m/%y} to {ends:%d/%m/%y}",
        ]
        total_row: list[object] = ["", "", "", "", "", "TOTAL COLLECTED", _dollars(total)]
        rows = [[NOTE], title_row, header, *body, [], total_row]
        tabs.append((f"Site Week {starts:%d-%m-%y}", rows))
    return tabs


def audit_rows(store: ReceiptStore, *, limit: int = AUDIT_ROW_LIMIT) -> Rows:
    header: list[object] = ["Time (IST)", "Event", "Actor", "Details"]
    body: Rows = [
        [
            format_time(event["created_at"]),
            event["event_type"],
            _name_for(store, event["actor_id"]) if event["actor_id"] else "System",
            (event["details_json"] or "")[:5000],
        ]
        for event in store.list_audit_events(limit=limit)
    ]
    return _with_note(header, body)


@dataclass
class SyncResult:
    synced_at: str
    tabs: list[dict[str, object]] = field(default_factory=list)
    errors: list[str] = field(default_factory=list)

    @property
    def ok(self) -> bool:
        return not self.errors

    def to_json(self) -> str:
        return json.dumps(
            {"synced_at": self.synced_at, "tabs": self.tabs, "errors": self.errors}
        )


def sync_all(
    store: ReceiptStore,
    client: SheetsClient,
    config: SheetsConfig,
    *,
    now: datetime | None = None,
) -> SyncResult:
    """Rewrite every site-owned tab. One failing tab doesn't stop the others."""
    result = SyncResult(synced_at=(now or datetime.now().astimezone(IST)).isoformat())
    jobs: list[tuple[str, str, str, Callable[[], Rows]]] = []
    def active_roster() -> Rows:
        return roster_rows(store, active_only=True)

    def all_records() -> Rows:
        return roster_rows(store, active_only=False)

    if config.roster_id:
        jobs.append(("Roster", config.roster_id, "Site Roster", active_roster))
    if config.records_id:
        records = config.records_id
        jobs += [
            ("Records", records, "Site Employee Records", all_records),
            ("Records", records, "Site Employee History", lambda: history_rows(store)),
            ("Records", records, "Site Audit Log", lambda: audit_rows(store)),
        ]
    if config.tow_id:
        jobs.append(("Tow", config.tow_id, "Site Tow Trucks", lambda: tow_rows(store)))
    if config.commission_id:
        for title, rows in commission_tabs(store):
            jobs.append(("Commission", config.commission_id, title, lambda rows=rows: rows))

    for label, spreadsheet_id, title, build in jobs:
        try:
            rows = build()
            client.write_tab(spreadsheet_id, title, rows)
        except Exception as error:  # noqa: BLE001 - report every tab's failure, keep going
            result.errors.append(f"{label} / {title}: {error}")
        else:
            result.tabs.append({"sheet": label, "tab": title, "rows": max(0, len(rows) - 2)})
    if not jobs:
        result.errors.append("No spreadsheet IDs are set.")
    return result


def read_state(path: Path) -> dict[str, object] | None:
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None


def write_state(path: Path, result: SyncResult) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(result.to_json(), encoding="utf-8")
