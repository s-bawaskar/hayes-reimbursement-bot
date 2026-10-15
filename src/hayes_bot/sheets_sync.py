"""Mirror the site's data into the shop's Google Sheets.

The site database stays the source of truth. Each sync rewrites tabs that the
site owns (all named "Site ...") inside the existing spreadsheets, so the
hand-built tabs are never touched. Row builders are plain functions of the
store that return a `TabData` (heading, header, body, colour rules), so they
and the formatting requests are testable without any Google connection; the
only thing that talks to Google is `GspreadClient`.
"""

from __future__ import annotations

import json
import re
import time
from collections.abc import Callable
from dataclasses import dataclass, field
from datetime import date, datetime
from pathlib import Path
from typing import Protocol

from hayes_bot.storage import ReceiptStore
from hayes_bot.storage.database import COMMISSION_EXEMPT_ROLES
from hayes_bot.workflow import IST

Rows = list[list[object]]

AUDIT_ROW_LIMIT = 5000
COMMISSION_WEEKS = 60
# Week 1 of the shop's commission sheets starts on this Monday; every week
# after it is numbered from here, matching the hand-made "Week N" tabs.
FIRST_COMMISSION_WEEK = date(2026, 8, 10)
NOTE = "Synced from the Hayes site. Edits made here are overwritten on the next sync."
LOGO_URL = "https://www.hayesvip.shop/static/hayes-logo.png"

# Layout of every tab: a logo banner, a title band, the column headers, then data.
LOGO_ROW, HEADING_ROW, HEADER_ROW, FIRST_BODY_ROW = 0, 1, 2, 3


class Formula(str):
    """A cell the sheet should evaluate. Only the logo uses it; every other
    value is written as plain text so a name starting with "=" stays a name."""


class Section(str):
    """A body row that is just a blue rank band ("MECHANIC") spanning the table."""


# Roster sections, top to bottom: the site's rank -> the band the shop's sheet uses.
ROSTER_SECTIONS: tuple[tuple[str, str], ...] = (
    ("Boss", "OWNER"),
    ("Sarkaar", "MANAGER"),
    ("Manager", "MANAGEMENT TEAM"),
    ("Veteran Mechanic", "VETERAN MECHANIC"),
    ("Expert Mechanic", "EXPERT MECHANIC"),
    ("Lead Mechanic", "LEAD MECHANIC"),
    ("Mechanic", "MECHANIC"),
    ("Intern Mechanic", "INTERN MECHANIC"),
)

# Seats on the roster; the headcount line shows how many are still vacant.
ROSTER_CAPACITY = 25

# Bands that keep a few numbered empty rows under their people, for the next hire.
SPARE_ROWS_UNDER = {"OWNER": 1, "VETERAN MECHANIC": 3, "EXPERT MECHANIC": 3}

# (how to match, text, background, text colour) -- shades the shop's sheets use.
ColorRule = tuple[str, str, str, str]
GREEN = ("#d9ead3", "#38761d")
RED = ("#f4cccc", "#990000")
YELLOW = ("#fff2cc", "#7f6000")
ORANGE = ("#fce5cd", "#b45f06")
BLUE = ("#cfe2f3", "#1155cc")

TRUCK_COLORS: list[ColorRule] = [
    ("contains", "Flatbed", *BLUE),
    ("contains", "Custom", *ORANGE),
    ("contains", "Slam", *GREEN),
]
PAID_COLORS: list[ColorRule] = [
    ("eq", "PAID", *GREEN),
    ("eq", "UNPAID", *RED),
    ("eq", "WAIVE OFF", *YELLOW),
]
# The hand-made commission sheet shows PAID as a dark green chip.
COMMISSION_PAID_COLORS: list[ColorRule] = [
    ("eq", "PAID", "#0b8043", "#ffffff"),
    ("eq", "WAIVE OFF", *YELLOW),
]
STATUS_COLORS: list[ColorRule] = [
    ("eq", "Active", *GREEN),
    ("eq", "LOA", *YELLOW),
    ("eq", "Left", *YELLOW),
    ("eq", "Resigned", *YELLOW),
    ("eq", "Fired", *RED),
    ("eq", "Terminated", *RED),
]
STRIKE_COLORS: list[ColorRule] = [
    ("eq", "1/3", *YELLOW),
    ("eq", "2/3", *ORANGE),
    ("eq", "3/3", *RED),
]
EVENT_COLORS: list[ColorRule] = [
    ("eq", "Strike", *RED),
    ("eq", "Commission Fine", *RED),
    ("eq", "Warning", *YELLOW),
    ("eq", "Promoted", *GREEN),
    ("eq", "Joined", *GREEN),
    ("eq", "Rejoined", *GREEN),
    ("eq", "Demoted", *ORANGE),
    ("eq", "Left", *YELLOW),
]


@dataclass
class TabData:
    heading: str
    header: list[object]
    body: Rows
    footer: Rows = field(default_factory=list)
    colors: dict[str, list[ColorRule]] = field(default_factory=dict)
    bold: tuple[str, ...] = ()
    signature: tuple[str, ...] = ()
    # A yellow week banner between the header and the data (commission sheets).
    banner: str = ""
    # (column, value): rows whose cell in `column` is anything else get a pink wash.
    dim_unless: tuple[str, str] | None = None
    # The commission look: blue frame around a black-bordered table, spare empty
    # rows, an empty box underneath, and dropdowns (column -> choices).
    frame: bool = False
    spare_rows: int = 0
    dropdowns: dict[str, list[str]] = field(default_factory=dict)
    box: bool = False
    # Columns set in Arial Black (the serial number, name and CID).
    heavy: tuple[str, ...] = ()
    # Sizing, so a tab can be set as large as the shop's hand-made sheet.
    body_size: int = 9
    header_font: str = "Arial Black"
    header_size: int = 9
    header_bold: bool = False
    heading_size: int = 14
    banner_font: str = "Arial"
    banner_size: int = 14
    logo_height: int = 110
    row_height: int = 26
    # Widest a column may grow when it is sized to fit its text.
    max_width: int = 380

    @property
    def top(self) -> int:
        return 1 if self.frame else 0

    @property
    def left(self) -> int:
        return 1 if self.frame else 0

    @property
    def total_columns(self) -> int:
        return len(self.header) + 2 * self.left

    @property
    def first_body_row(self) -> int:
        return self.top + FIRST_BODY_ROW + (3 if self.banner else 0)

    def to_rows(self) -> Rows:
        spare: Rows = [[len(self.body) + 1] if i == 0 else [] for i in range(self.spare_rows)]
        table: Rows = [
            [Formula(f'=IMAGE("{LOGO_URL}", 1)')],
            [self.heading],
            self.header,
            *([[], [self.banner], []] if self.banner else []),
            *self.body,
            *spare,
            *self.footer,
        ]
        if not self.frame:
            return [*table, [], [NOTE]]
        # Margin column on the left, blue margin row above and below, then a gap
        # and the empty box, then the note.
        return [[], *([""] + row for row in table), [], [], [], [], [NOTE]]


class SheetsClient(Protocol):
    def write_tab(self, spreadsheet_id: str, title: str, tab: TabData) -> None: ...


def _rgb(hex_color: str) -> dict[str, float]:
    value = hex_color.lstrip("#")
    red, green, blue = (int(value[i : i + 2], 16) / 255 for i in (0, 2, 4))
    return {"red": red, "green": green, "blue": blue}


_HEADER_BLUE = _rgb("#4a86e8")
_SECTION_BLUE = _rgb("#3d85c6")
_GRID_GREY = _rgb("#b7b7b7")
_BORDER = {"style": "SOLID", "color": _GRID_GREY}
_BORDERS = {side: _BORDER for side in ("top", "bottom", "left", "right")}
_BLACK_BORDER = {"style": "SOLID", "color": _rgb("#000000")}
_BLACK_BORDERS = {side: _BLACK_BORDER for side in ("top", "bottom", "left", "right")}


def _column_width(tab: TabData, column: int) -> int:
    longest = len(str(tab.header[column]))
    for row in tab.body:
        if column < len(row) and not isinstance(row[0], Section):
            longest = max(longest, len(str(row[column])))
    per_character = tab.body_size * 8 / 9  # 8px a character at the 9pt default
    return round(min(max(longest * per_character + 28, 90), tab.max_width))


def _cell_value(value: object) -> dict[str, object]:
    if isinstance(value, Formula):
        return {"userEnteredValue": {"formulaValue": str(value)}}
    if isinstance(value, bool):
        return {"userEnteredValue": {"boolValue": value}}
    if isinstance(value, int | float):
        return {"userEnteredValue": {"numberValue": value}}
    if value is None or value == "":
        return {}
    return {"userEnteredValue": {"stringValue": str(value)}}


def _grid(sheet_id: int, start_row: int, end_row: int, start_col: int, end_col: int) -> dict:
    return {
        "sheetId": sheet_id,
        "startRowIndex": start_row,
        "endRowIndex": end_row,
        "startColumnIndex": start_col,
        "endColumnIndex": end_col,
    }


def build_requests(sheet_id: int, tab: TabData, *, existing_rules: int = 0) -> list[dict]:
    """Every Sheets API request that turns an existing tab into `tab`.

    Resets all values, formatting, merges and conditional rules first, so each
    sync fully replaces the last one, whatever its size.
    """
    rows = tab.to_rows()
    columns = len(tab.header)
    top, left = tab.top, tab.left
    right = left + columns
    logo_row, heading_row, header_row = top, top + 1, top + 2
    head_end = top + FIRST_BODY_ROW
    first = tab.first_body_row
    body_end = first + len(tab.body) + tab.spare_rows
    footer_end = body_end + len(tab.footer)
    note_row = len(rows) - 1
    borders = _BLACK_BORDERS if tab.frame else _BORDERS

    def span(start: int, end: int) -> dict:
        return _grid(sheet_id, start, end, left, right)

    def repeat(grid: dict, cell_format: dict, fields: str = "userEnteredFormat") -> dict:
        return {
            "repeatCell": {
                "range": grid,
                "cell": {"userEnteredFormat": cell_format},
                "fields": fields,
            }
        }

    def merge(grid: dict) -> dict:
        return {"mergeCells": {"range": grid, "mergeType": "MERGE_ALL"}}

    centered = {"horizontalAlignment": "CENTER", "verticalAlignment": "MIDDLE"}
    requests: list[dict] = [
        {"unmergeCells": {"range": {"sheetId": sheet_id}}},
        {"setDataValidation": {"range": {"sheetId": sheet_id}}},
        *[{"deleteConditionalFormatRule": {"sheetId": sheet_id, "index": 0}}] * existing_rules,
        {
            "updateSheetProperties": {
                "properties": {
                    "sheetId": sheet_id,
                    "gridProperties": {
                        "rowCount": len(rows),
                        "columnCount": tab.total_columns,
                        "frozenRowCount": head_end,
                        "hideGridlines": True,
                    },
                },
                "fields": "gridProperties(rowCount,columnCount,frozenRowCount,hideGridlines)",
            }
        },
        # Wipe values and formatting everywhere (so nothing from an older layout
        # lingers in a row the new one leaves empty), then write the values (text, so "1/3" or
        # "10000$" are never reinterpreted as a date or a currency).
        {
            "repeatCell": {
                "range": {"sheetId": sheet_id},
                "cell": {},
                "fields": "userEnteredFormat,userEnteredValue",
            }
        },
        {
            "updateCells": {
                "start": {"sheetId": sheet_id, "rowIndex": 0, "columnIndex": 0},
                "rows": [
                    {"values": [_cell_value(value) for value in row]} for row in rows
                ],
                "fields": "userEnteredValue",
            }
        },
    ]  # fmt: skip
    if tab.frame:
        # Blue all round; the table is painted white on top of it below.
        requests.append(
            repeat(
                _grid(sheet_id, 0, footer_end + 1, 0, tab.total_columns),
                {"backgroundColor": _HEADER_BLUE},
            )
        )
    requests += [
        repeat(
            span(logo_row, heading_row),
            {"backgroundColor": _rgb("#ffffff"), "borders": borders, **centered},
        ),
        repeat(
            span(heading_row, header_row),
            {
                "backgroundColor": _HEADER_BLUE,
                "borders": borders,
                "textFormat": {
                    "bold": True,
                    "fontSize": tab.heading_size,
                    "fontFamily": "Georgia",
                },
                **centered,
            },
        ),
        repeat(
            span(header_row, head_end),
            {
                "backgroundColor": _HEADER_BLUE,
                "borders": borders,
                "textFormat": (
                    {
                        "bold": tab.header_bold,
                        "fontSize": tab.header_size,
                        "fontFamily": tab.header_font,
                    }
                    if tab.frame
                    else {"bold": True, "fontSize": 10}
                ),
                "wrapStrategy": "WRAP",
                **centered,
            },
        ),
        merge(span(logo_row, heading_row)),
        merge(span(heading_row, header_row)),
        repeat(
            _grid(sheet_id, note_row, note_row + 1, 0, 1),
            {"textFormat": {"italic": True, "fontSize": 9, "foregroundColor": _rgb("#7f7f7f")}},
        ),
    ]  # fmt: skip
    if tab.banner:
        spacer = {"backgroundColor": _HEADER_BLUE, "borders": borders}
        for row in (head_end, head_end + 2):
            requests.append(repeat(span(row, row + 1), spacer))
        banner_row = head_end + 1
        requests.append(
            repeat(
                span(banner_row, banner_row + 1),
                {
                    "backgroundColor": _rgb("#ffff00"),
                    "borders": borders,
                    "textFormat": {
                        "bold": tab.banner_font == "Arial",
                        "italic": True,
                        "fontSize": tab.banner_size,
                        "fontFamily": tab.banner_font,
                    },
                    **centered,
                },
            )
        )
        requests.append(merge(span(banner_row, banner_row + 1)))
    if tab.body or tab.spare_rows:
        body_format: dict = {"borders": borders, **centered}
        if tab.frame:
            body_format |= {
                "backgroundColor": _rgb("#ffffff"),
                "textFormat": {"fontFamily": "Comfortaa", "fontSize": tab.body_size},
            }
        requests.append(repeat(span(first, body_end), body_format))
    if tab.footer:
        footer_format: dict = {"textFormat": {"bold": True}, **centered}
        if tab.frame:
            footer_format |= {"backgroundColor": _rgb("#ffffff"), "borders": borders}
        requests.append(repeat(span(body_end, footer_end), footer_format))
    for name in tab.bold:
        if name in tab.header and (tab.body or tab.spare_rows):
            column = left + tab.header.index(name)
            grid = _grid(sheet_id, first, body_end, column, column + 1)
            if tab.frame:
                bold = {"bold": True, "fontFamily": "Arial", "fontSize": tab.body_size}
                requests.append(repeat(grid, {"textFormat": bold}, "userEnteredFormat.textFormat"))
            else:
                requests.append(
                    repeat(
                        grid,
                        {"textFormat": {"bold": True}},
                        "userEnteredFormat.textFormat.bold",
                    )
                )
    for name in tab.heavy:
        if name in tab.header and (tab.body or tab.spare_rows):
            column = left + tab.header.index(name)
            heavy = {"bold": False, "fontFamily": "Arial Black", "fontSize": tab.body_size}
            requests.append(
                repeat(
                    _grid(sheet_id, first, body_end, column, column + 1),
                    {"textFormat": heavy},
                    "userEnteredFormat.textFormat",
                )
            )
    for index, row in enumerate(tab.body):
        if row and isinstance(row[0], Section):
            band = span(first + index, first + index + 1)
            requests += [
                repeat(
                    band,
                    {
                        "backgroundColor": _SECTION_BLUE,
                        "borders": borders,
                        "textFormat": {
                            "bold": True,
                            "fontFamily": "Arial",
                            "fontSize": tab.body_size + 1,
                        },
                        **centered,
                    },
                ),
                merge(band),
            ]
    if tab.frame:
        outline = {"style": "SOLID_MEDIUM", "color": _rgb("#000000")}
        sides = {side: outline for side in ("top", "bottom", "left", "right")}
        requests.append({"updateBorders": {"range": span(logo_row, footer_end), **sides}})
        if tab.box:
            box = _grid(sheet_id, footer_end + 2, footer_end + 3, right - 2, right)
            requests += [merge(box), {"updateBorders": {"range": box, **sides}}]
    for name, choices in tab.dropdowns.items():
        if name in tab.header:
            column = left + tab.header.index(name)
            requests.append(
                {
                    "setDataValidation": {
                        "range": _grid(sheet_id, first, body_end, column, column + 1),
                        "rule": {
                            "condition": {
                                "type": "ONE_OF_LIST",
                                "values": [{"userEnteredValue": choice} for choice in choices],
                            },
                            "showCustomUi": True,
                            "strict": False,
                        },
                    }
                }
            )

    for column in range(tab.total_columns):
        margin = tab.frame and column in (0, tab.total_columns - 1)
        requests.append(
            {
                "updateDimensionProperties": {
                    "range": {
                        "sheetId": sheet_id,
                        "dimension": "COLUMNS",
                        "startIndex": column,
                        "endIndex": column + 1,
                    },
                    "properties": {
                        "pixelSize": 18 if margin else _column_width(tab, column - left)
                    },
                    "fields": "pixelSize",
                }
            }
        )
    row_heights = [
        (logo_row, heading_row, tab.logo_height),
        (heading_row, header_row, max(38, round(tab.heading_size * 2))),
        (header_row, head_end, 34),
        *(
            (
                (head_end, head_end + 1, 14),
                (head_end + 1, head_end + 2, max(34, round(tab.banner_size * 2.2))),
                (head_end + 2, first, 14),
            )
            if tab.banner
            else ()
        ),
        (first, footer_end, tab.row_height),
        *(
            (
                (0, 1, 18),
                (footer_end, footer_end + 1, 18),
                *(((footer_end + 2, footer_end + 3, 46),) if tab.box else ()),
            )
            if tab.frame
            else ()
        ),
    ]
    for start, end, height in row_heights:
        if end > start:
            requests.append(
                {
                    "updateDimensionProperties": {
                        "range": {
                            "sheetId": sheet_id,
                            "dimension": "ROWS",
                            "startIndex": start,
                            "endIndex": end,
                        },
                        "properties": {"pixelSize": height},
                        "fields": "pixelSize",
                    }
                }
            )

    # Conditional colouring. Earlier rules win, so the specific columns go first
    # and the whole-row wash for people who've left goes last.
    if tab.body:
        body_rows = first, first + len(tab.body) + tab.spare_rows
        rules: list[dict] = []
        for name, color_rules in tab.colors.items():
            if name not in tab.header:
                continue
            column = left + tab.header.index(name)
            grid = _grid(sheet_id, *body_rows, column, column + 1)
            for match, text, background, foreground in color_rules:
                rules.append(
                    _rule(
                        grid,
                        {
                            "type": "TEXT_EQ" if match == "eq" else "TEXT_CONTAINS",
                            "values": [{"userEnteredValue": text}],
                        },
                        {
                            "backgroundColor": _rgb(background),
                            "textFormat": {"foregroundColor": _rgb(foreground), "bold": True},
                        },
                    )
                )
        for name in tab.signature:
            if name not in tab.header:
                continue
            column = left + tab.header.index(name)
            rules.append(
                _rule(
                    _grid(sheet_id, *body_rows, column, column + 1),
                    {"type": "NOT_BLANK"},
                    {
                        "backgroundColor": _rgb(BLUE[0]),
                        "textFormat": {
                            "foregroundColor": _rgb(BLUE[1]),
                            "bold": True,
                            "italic": True,
                        },
                    },
                )
            )
        if tab.dim_unless and tab.dim_unless[0] in tab.header:
            letter = _column_letter(left + tab.header.index(tab.dim_unless[0]))
            rules.append(
                _rule(
                    span(*body_rows),
                    {
                        "type": "CUSTOM_FORMULA",
                        "values": [
                            {
                                "userEnteredValue": (
                                    f'=AND(${letter}{first + 1}<>"",'
                                    f'${letter}{first + 1}<>"{tab.dim_unless[1]}",'
                                    f'${letter}{first + 1}<>"LOA")'
                                )
                            }
                        ],
                    },
                    {"backgroundColor": _rgb("#f4cccc")},
                )
            )
        requests += [
            {"addConditionalFormatRule": {"rule": rule, "index": index}}
            for index, rule in enumerate(rules)
        ]
    return requests


def _rule(grid: dict, condition: dict, cell_format: dict) -> dict:
    return {
        "ranges": [grid],
        "booleanRule": {"condition": condition, "format": cell_format},
    }


def _column_letter(index: int) -> str:
    letters = ""
    index += 1
    while index:
        index, remainder = divmod(index - 1, 26)
        letters = chr(65 + remainder) + letters
    return letters


class GspreadClient:
    """Writes tabs through a Google service account (needs the `gspread` package)."""

    # Google allows about 60 write requests a minute per user; one request per
    # tab keeps a full sync well under that, and a 429 just waits and retries.
    RETRY_WAIT_SECONDS = 30
    RETRIES = 3

    def __init__(self, service_account_file: str) -> None:
        import gspread

        self._gspread = gspread
        self._client = gspread.service_account(filename=service_account_file)
        self._books: dict[str, object] = {}
        self._sheets: dict[str, dict[str, tuple[int, int]]] = {}

    def _book(self, spreadsheet_id: str) -> object:
        book = self._books.get(spreadsheet_id)
        if book is None:
            book = self._client.open_by_key(spreadsheet_id)
            self._books[spreadsheet_id] = book
            metadata = book.fetch_sheet_metadata()
            self._sheets[spreadsheet_id] = {
                sheet["properties"]["title"]: (
                    sheet["properties"]["sheetId"],
                    len(sheet.get("conditionalFormats", [])),
                )
                for sheet in metadata["sheets"]
            }
        return book

    def _with_retry(self, action: Callable[[], object]) -> object:
        for attempt in range(self.RETRIES):
            try:
                return action()
            except self._gspread.exceptions.APIError as error:
                rate_limited = getattr(error.response, "status_code", 0) == 429
                if not rate_limited or attempt == self.RETRIES - 1:
                    raise
                time.sleep(self.RETRY_WAIT_SECONDS)
        raise AssertionError("unreachable")

    def write_tab(self, spreadsheet_id: str, title: str, tab: TabData) -> None:
        book = self._book(spreadsheet_id)
        known = self._sheets[spreadsheet_id]
        if title not in known:
            sheet = self._with_retry(
                lambda: book.add_worksheet(
                    title, rows=len(tab.to_rows()), cols=max(tab.total_columns, 2)
                )
            )
            known[title] = (sheet.id, 0)
        sheet_id, existing_rules = known[title]
        requests = build_requests(sheet_id, tab, existing_rules=existing_rules)
        self._with_retry(lambda: book.batch_update({"requests": requests}))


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
    history_id: str = ""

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
            # Employee history and the audit log have their own workbook; until
            # one is set they stay with the employee records.
            history_id=extract_sheet_id(getattr(settings, "hayes_sheet_history_id", "")) or "",
        )

    @property
    def configured(self) -> bool:
        return bool(self.service_account_file) and any(
            (self.roster_id, self.commission_id, self.tow_id, self.records_id, self.history_id)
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
    """Phone from the HR roster: the record linked by Discord ID, else the one
    with the same CID as the profile (records are often added before the
    Discord ID is filled in), taking the first that has a number."""
    profile = store.get_profile(discord_id)
    candidates = [store.find_employee_record_by_discord_id(discord_id)]
    if profile is not None:
        candidates.append(store.find_employee_record_by_character_id(profile["cid"]))
    for record in candidates:
        if record is not None and (record["phone_number"] or "").strip():
            return record["phone_number"].strip()
    return ""


def _rank_label(position: str | None) -> str:
    """The rank shown on the sheets. Sarkaar is an alias; the official post is Manager."""
    return "Manager" if position == "Sarkaar" else (position or "")


def _latest(events: list, event_type: str) -> str:
    dates = [e["event_date"] for e in events if e["event_type"] == event_type]
    return format_date(max(dates)) if dates else ""


def roster_tab(store: ReceiptStore, *, active_only: bool) -> TabData:
    """One row per employee record: the roster sheet's columns plus history."""
    events_by_record: dict[int, list] = {}
    for event in store.list_employee_events():
        events_by_record.setdefault(event["employee_record_id"], []).append(event)
    trucks = {t["discord_id"]: t for t in reversed(store.list_tow_trucks())}
    on_leave = store.on_leave_record_ids(datetime.now(IST).date().isoformat())

    header: list[object] = [
        "Sr. No.", "Name", "CID", "Phone Number", "Discord ID", "Rank", "Status",
        "Rockstar License ID", "Joining Date", "Date Left", "Reason", "Date Rejoined",
        "LOA Start Date", "LOA End Date", "Strikes", "Last Promotion Date", "Tow Truck",
        "Vehicle Number", "NOC",
    ]  # fmt: skip
    body: Rows = []
    records = store.list_employee_records(status="Active" if active_only else None)
    if active_only:
        # Rank bands like the shop's roster, rebuilt from each person's current
        # rank every sync, so a promotion moves them up a section by itself.
        known = {rank for rank, _ in ROSTER_SECTIONS}
        grouped = [
            (band, [r for r in records if r["position"] == rank]) for rank, band in ROSTER_SECTIONS
        ]
        other = [r for r in records if r["position"] not in known]
        sections = [*grouped, ("OTHER", other)] if other else grouped
    else:
        sections = [("", records)]
    for band, members in sections:
        if band:
            body.append([Section(band)])
        numbered = 0
        for record in members:
            numbered += 1
            body.append(
                _roster_row(store, record, numbered, events_by_record, trucks, on_leave)
            )
        for _ in range(SPARE_ROWS_UNDER.get(band, 0)):
            numbered += 1
            body.append([numbered])
    tab = TabData(
        heading="Hayes Employee Roster" if active_only else "Employee Records",
        header=header,
        body=body,
        colors={"Status": STATUS_COLORS, "Strikes": STRIKE_COLORS, "Tow Truck": TRUCK_COLORS},
        frame=True,
        dim_unless=None if active_only else ("Status", "Active"),
        body_size=11,
        header_font="Arial",
        header_size=11,
        header_bold=True,
        logo_height=200,
        row_height=30,
    )
    if active_only:
        # The shop's headcount line replaces the plain title, counting the
        # Status column live like the original roster does.
        column = chr(ord("A") + tab.left + header.index("Status"))
        first = tab.first_body_row + 1
        span = f"{column}{first}:{column}{first + len(body) + tab.spare_rows}"
        active, inactive, leave = (f'COUNTIF({span},"{s}")' for s in ("ACTIVE", "INACTIVE", "LOA"))
        staff = f"({active} + {inactive} + {leave})"
        tab.heading = Formula(
            f'="Total Hayes Employee: " & {staff} & " | ACTIVE: " & {active}'
            f' & " | INACTIVE: " & {inactive} & " | LOA: " & {leave}'
            f' & " | VACANT: " & ({ROSTER_CAPACITY} - {staff})'
        )
    return tab


def _roster_row(
    store: ReceiptStore,
    record,
    number: int,
    events_by_record: dict[int, list],
    trucks: dict,
    on_leave: set[int],
) -> list[object]:
    events = events_by_record.get(record["id"], [])
    # The most recent LOA, as a start/end pair (end blank while open-ended).
    pairs = store.loa_pairs(e for e in events if e["event_type"] in ("LOA Start", "LOA End"))
    loa_start, loa_end = pairs[-1] if pairs else (None, None)
    truck = trucks.get(record["discord_id"] or "")
    strikes = store.strike_count(record["id"])
    return [
        number,
        record["character_name"],
        record["character_id"],
        record["phone_number"] or "",
        record["discord_id"] or "",
        _rank_label(record["position"]),
        "LOA" if record["id"] in on_leave else record["status"],
        record["rockstar_license"] or "",
        format_date(record["date_joined"]),
        format_date(record["date_left"]),
        record["reason"] or "",
        _latest(events, "Rejoined"),
        format_date(loa_start["event_date"]) if loa_start else "",
        format_date(loa_end["event_date"]) if loa_end else "",
        f"{strikes}/3" if strikes else "",
        _latest(events, "Promoted"),
        truck["truck_model"] if truck else "",
        truck["truck_number"] if truck else "",
        "" if record["status"] == "Active" else record["noc_status"],
    ]


def _from_to(store: ReceiptStore, event) -> tuple[str, str]:
    """Ranks for promotions/demotions, the active window for a strike."""
    if event["event_type"] == "Strike":
        return format_date(event["event_date"]), format_date(store.strike_end(event["event_date"]))
    return _rank_label(event["from_position"]), _rank_label(event["to_position"])


def history_tab(store: ReceiptStore) -> TabData:
    header: list[object] = [
        "Date", "Name", "CID", "Event", "From", "To", "Reason", "Logged By", "Logged At",
    ]  # fmt: skip
    dated: list[tuple[str, list[object]]] = [
        (
            e["event_date"],
            [
                format_date(e["event_date"]),
                e["character_name"],
                e["character_id"],
                e["event_type"],
                *_from_to(store, e),
                # An LOA's reason stays on the site; only its dates go to the sheet.
                "" if e["event_type"].startswith("LOA") else e["reason"] or "",
                _name_for(store, e["created_by"]),
                format_time(e["created_at"]),
            ],
        )
        for e in store.list_employee_events()
    ]
    # Commission fines come from the commission dues, same as the site's timeline.
    for record in store.list_employee_records():
        for item in store.employee_overview(record["id"])["commission_items"]:
            if item["fine_cents"]:
                dated.append(
                    (
                        item["starts_on"],
                        [
                            format_date(item["starts_on"]),
                            record["character_name"],
                            record["character_id"],
                            "Commission Fine",
                            "",
                            "",
                            f"${_dollars(item['fine_cents'])} fine, week of "
                            f"{format_date(item['starts_on'])}",
                            "Commissions",
                            "",
                        ],
                    )
                )
    body: Rows = [row for _, row in sorted(dated, key=lambda pair: pair[0])]
    return TabData(
        heading="Employee History",
        header=header,
        body=body,
        colors={"Event": EVENT_COLORS},
        signature=("Logged By",),
        frame=True,
    )


def tow_tab(store: ReceiptStore) -> TabData:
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
                _rank_label(profile["role"] if profile is not None else ""),
                f"{_dollars(truck['deposit_cents'])}$",
                "PAID" if truck["paid"] else "UNPAID",
                truck["truck_model"],
                format_date(truck["date_assigned"]),
                truck["truck_number"],
                _name_for(store, truck["assigned_by"]),
            ]
        )
    return TabData(
        heading="Tow Truck Sheet",
        header=header,
        body=body,
        colors={"PAID": PAID_COLORS, "TRUCK NAME": TRUCK_COLORS},
        signature=("ASSIGNED BY",),
        frame=True,
    )


def commission_tabs(
    store: ReceiptStore, *, weeks: int = COMMISSION_WEEKS
) -> list[tuple[str, TabData]]:
    """One (tab title, data) per week from week 1 that has dues, oldest first, so the tabs
    are created in week order."""
    header: list[object] = [
        "SL NO.", "NAME", "CID", "PHONE NO.", "POSITION", "AMOUNT", "PAID/UNPAID",
        "DATE OF PAYMENT", "SIGNATURE",
    ]  # fmt: skip
    tabs: list[tuple[str, TabData]] = []
    # A login profile can have no role yet; the roster knows their position.
    positions: dict[str, str] = {}
    for record in store.list_employee_records():
        for key in (record["discord_id"], record["character_id"]):
            if key and record["position"]:
                positions.setdefault(str(key), record["position"])
    for period in reversed(store.list_periods(limit=weeks)):
        starts = datetime.strptime(period["starts_on"], "%Y-%m-%d")
        ends = datetime.strptime(period["ends_on"], "%Y-%m-%d")
        week_number = (starts.date() - FIRST_COMMISSION_WEEK).days // 7 + 1
        if week_number < 1:
            continue
        body: Rows = []
        total = 0
        for row in store.list_commission_payments(period["id"]):
            if row["role"] in COMMISSION_EXEMPT_ROLES:
                continue
            # Like the hand-made sheet: the fine is part of the amount, and an
            # unpaid row is left blank for someone to pick PAID from the dropdown.
            amount = _dollars(row["amount_due_cents"] + (row["fine_cents"] or 0))
            if row["waived"]:
                status = "WAIVE OFF"
            else:
                status = "PAID" if row["paid"] else ""
                total += amount
            body.append(
                [
                    len(body) + 1,
                    row["ingame_name"],
                    row["cid"],
                    _phone_for(store, row["discord_id"]),
                    _rank_label(
                        row["role"]
                        or positions.get(str(row["discord_id"]))
                        or positions.get(str(row["cid"]))
                    ),
                    amount,
                    status,
                    format_date(row["paid_at"]) if row["paid"] else "",
                    _name_for(store, row["marked_by"]) if row["paid"] else "",
                ]
            )
        if not any(row[5] for row in body):
            # Nobody owed anything (only the auto-paid $0 managers), so this week
            # was never really collected on the site; the hand-made tab has it.
            continue
        total_row: list[object] = ["", "", "", "", "", total]
        tabs.append(
            (
                f"Site Week {week_number}",
                TabData(
                    heading="Commission Sheet",
                    banner=f"WEEK {starts:%d/%m/%y} to {ends:%d/%m/%y} (Week {week_number})",
                    header=header,
                    body=body,
                    footer=[total_row],
                    colors={"PAID/UNPAID": COMMISSION_PAID_COLORS},
                    signature=("SIGNATURE",),
                    frame=True,
                    box=True,
                    spare_rows=5,
                    dropdowns={"PAID/UNPAID": ["PAID", "UNPAID", "WAIVE OFF"]},
                    body_size=12,
                    header_size=11,
                    heading_size=22,
                    banner_font="Arial Black",
                    banner_size=18,
                    logo_height=200,
                    row_height=34,
                ),
            )
        )
    return tabs


def audit_tab(store: ReceiptStore, *, limit: int = AUDIT_ROW_LIMIT) -> TabData:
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
    # Each column is sized to its longest text, the long Details one up to 900px.
    return TabData(
        heading="Audit Log (newest first)",
        header=header,
        body=body,
        frame=True,
        max_width=900,
    )


@dataclass
class SyncResult:
    synced_at: str
    tabs: list[dict[str, object]] = field(default_factory=list)
    errors: list[str] = field(default_factory=list)

    @property
    def ok(self) -> bool:
        return not self.errors

    def to_json(self) -> str:
        return json.dumps({"synced_at": self.synced_at, "tabs": self.tabs, "errors": self.errors})


def sync_all(
    store: ReceiptStore,
    client: SheetsClient,
    config: SheetsConfig,
    *,
    now: datetime | None = None,
) -> SyncResult:
    """Rewrite every site-owned tab. One failing tab doesn't stop the others."""
    result = SyncResult(synced_at=(now or datetime.now().astimezone(IST)).isoformat())
    jobs: list[tuple[str, str, str, Callable[[], TabData]]] = []

    def active_roster() -> TabData:
        return roster_tab(store, active_only=True)

    def all_records() -> TabData:
        return roster_tab(store, active_only=False)

    if config.roster_id:
        jobs.append(("Roster", config.roster_id, "Site Roster", active_roster))
    if config.records_id:
        jobs.append(("Records", config.records_id, "Site Employee Records", all_records))
    history = config.history_id or config.records_id
    if history:
        jobs += [
            ("History", history, "Site Employee History", lambda: history_tab(store)),
            ("History", history, "Site Audit Log", lambda: audit_tab(store)),
        ]
    if config.tow_id:
        jobs.append(("Tow", config.tow_id, "Site Tow Trucks", lambda: tow_tab(store)))
    if config.commission_id:
        for title, data in commission_tabs(store):
            jobs.append(("Commission", config.commission_id, title, lambda data=data: data))

    for label, spreadsheet_id, title, build in jobs:
        try:
            tab = build()
            client.write_tab(spreadsheet_id, title, tab)
        except Exception as error:  # noqa: BLE001 - report every tab's failure, keep going
            result.errors.append(f"{label} / {title}: {error}")
        else:
            result.tabs.append({"sheet": label, "tab": title, "rows": len(tab.body)})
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
