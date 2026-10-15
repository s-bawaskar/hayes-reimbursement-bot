"""One-off back-fill of warnings and strikes that were announced in Discord.

The old process posted each warning/strike as a Discord message; this turns
that log into `employee_events` rows. Dates are the Kolkata (IST) dates the
messages were posted on. Commission fines aren't here: the Commissions page
owns them and they change what people owe.
"""

from __future__ import annotations

import re
from collections.abc import Iterable, Sequence
from dataclasses import dataclass
from typing import Any

# Discord display name (lowercased) -> name on the employee record.
ALIASES: dict[str, str] = {
    "kenji": "Akira Renji",
    "akira": "Akira Renji",
    "mir4ge": "Baali Singh",
    "mirage": "Baali Singh",
    "lisa dior": "Lisa Clayton",
}

# (date, event type, reason, people as they appeared in Discord)
EVENTS: tuple[tuple[str, str, str, tuple[str, ...]], ...] = (
    ("2026-08-21", "Warning", "Fewer than 60 repairs in the last week",
     ("Kenji", "Akshay", "Jack Willson")),
    ("2026-08-26", "Strike", "Breaking multiple HAYES rules and policies", ("Harshita",)),
    ("2026-08-30", "Strike",
     "Inactivity and failure to maintain the expected level of activity during duty",
     ("Zayn Knox",)),
    ("2026-08-31", "Warning",
     "Tow Trucks illegally parked and left unattended (PD complaints)",
     ("Jack Willson", "Leo Shelby", "Rizu Mirza")),
    ("2026-09-01", "Strike",
     "Improper handling of Tow Trucks: illegally parked and left unattended",
     ("Leo Shelby",)),
    ("2026-09-08", "Warning", "Inactivity: less than 8 hours of duty",
     ("Rohan Walker", "Arthur Gangay", "Pardhan", "Jack Willson", "Henry Wick")),
    ("2026-09-12", "Warning", "Duty time: less than 4 hours so far this week (8 required)",
     ("Yuvi Thakur", "Ryu Kenji", "Rohan Walker", "Akira Renji", "Samay Lala",
      "Alex Mersain", "Pardhan", "Lisa Clayton")),
    ("2026-09-14", "Strike", "Inactivity strike",
     ("Yuvi Thakur", "Kenji", "Rizu Mirza", "Rohan Walker", "Akira", "Pardhan",
      "Lisa Dior")),
    ("2026-09-20", "Warning", "Less than 8 hours of duty; had to complete before 12 AM",
     ("Yuvi Thakur", "Alex Mersain", "Pardhan", "Rohan Walker", "Arthur Gangay")),
    ("2026-09-23", "Strike", "Inactivity strike", ("Mir4ge",)),
    ("2026-09-27", "Strike", "Impounding a truck is a rule break and falls under power gaming",
     ("Oggy",)),
    ("2026-09-29", "Strike", "Inactivity strike", ("Mir4ge",)),
    ("2026-10-05", "Warning", "Inactivity: less than 8 hours of duty last week",
     ("Alex Mersain", "Mayank Baisla")),
    ("2026-10-07", "Strike", "Insufficient duty hours in the last week", ("Alex Mersain",)),
    ("2026-10-12", "Warning", "Multiple complaints of not following dispatch rules",
     ("Edwards Gogo",)),
    ("2026-10-14", "Strike", "Improper impoundment without a documented call or proper justification",
     ("Leo Shelby",)),
)


def _norm(name: str) -> str:
    return re.sub(r"\s+", " ", name.strip().lower())


def match_record(name: str, records: Sequence[Any]) -> tuple[Any | None, str]:
    """Find the employee record for a Discord name.

    Returns (record, "") on a single match, else (None, why). Tries the alias
    table, then the full name, then a unique first-name or partial match so
    "Pardhan" finds "Pardhan Singh".
    """
    wanted = _norm(ALIASES.get(_norm(name), name))
    exact = [r for r in records if _norm(r["character_name"]) == wanted]
    if len(exact) == 1:
        return exact[0], ""
    partial = [
        r
        for r in records
        if wanted in _norm(r["character_name"]).split()
        or wanted in _norm(r["character_name"])
    ]
    if len(partial) == 1:
        return partial[0], ""
    return None, "ambiguous" if partial or len(exact) > 1 else "no match"


@dataclass
class Row:
    date: str
    event_type: str
    reason: str
    discord_name: str
    record_id: int | None
    record_name: str
    state: str  # "add" | "exists" | "no match" | "ambiguous"


def build_plan(records: Sequence[Any], existing: Iterable[Any]) -> list[Row]:
    """One row per person per event, oldest first, deduped within an event."""
    have = {(e["employee_record_id"], e["event_type"], e["event_date"]) for e in existing}
    rows: list[Row] = []
    for date, event_type, reason, people in EVENTS:
        seen: set[int] = set()
        for person in people:
            record, why = match_record(person, records)
            if record is None:
                rows.append(Row(date, event_type, reason, person, None, "", why))
                continue
            if record["id"] in seen:
                continue
            seen.add(record["id"])
            exists = (record["id"], event_type, date) in have
            rows.append(
                Row(
                    date, event_type, reason, person, record["id"],
                    record["character_name"], "exists" if exists else "add",
                )
            )
    return rows
