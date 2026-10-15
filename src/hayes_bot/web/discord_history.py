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
    "rizu mirza": "Kaleen Triparthi",
    "michael": "Michael Bablu",
}

# Commission fines as announced: (date, amount in dollars, people). Each is
# the running total that day, so a fine that climbs on consecutive days is one
# fine; `commission_notes` folds those chains into a single history note.
FINES: tuple[tuple[str, int, tuple[str, ...]], ...] = (
    ("2026-08-24", 2000, ("Harshita", "Akira", "Henry Wick")),
    ("2026-08-31", 2000, ("Rohan Walker", "Mayank Baisla", "Alex Mersain")),
    ("2026-09-01", 4000, ("Mayank Baisla",)),
    ("2026-09-07", 2000, ("Rohan Walker", "Mayank Baisla", "Pardhan", "Alex Mersain",
                          "Henry Wick", "Lisa Dior")),
    ("2026-09-08", 4000, ("Pardhan", "Alex Mersain", "Henry Wick")),
    ("2026-09-09", 6000, ("Pardhan", "Alex Mersain", "Henry Wick")),
    ("2026-09-14", 2000, ("Akira", "Lisa Dior", "Rohan Walker", "Mayank Baisla",
                          "Pardhan", "Alex Mersain", "Leo Shelby")),
    ("2026-09-15", 2000, ("Rohan Walker", "Pardhan")),
    ("2026-09-16", 4000, ("Pardhan",)),
    ("2026-09-21", 2000, ("Alex Mersain", "Leo Shelby", "Michael Bablu", "Bhairav Singh",
                          "Baali Singh", "Mayank Baisla", "Tony Gujjar", "Lisa Clayton",
                          "Samay Lala")),
    ("2026-09-29", 4000, ("Zaisha", "Mir4ge")),
    ("2026-09-30", 6000, ("Zaisha", "Mir4ge")),
    ("2026-10-01", 8000, ("Zaisha", "Mir4ge")),
    ("2026-10-04", 14000, ("Zaisha", "Mir4ge")),
    ("2026-10-05", 2000, ("Lisa Dior", "Mayank Baisla", "Alex Mersain", "Rizu Mirza",
                          "Tony Gujjar")),
    ("2026-10-10", 15000, ("Rohan Walker",)),
    ("2026-10-12", 5000, ("Lalu Patel", "Yuvi Thakur")),
    ("2026-10-12", 20000, ("Rohan Walker",)),
)
# Resignations and the comebacks that followed: (date, people). Both are
# history-only (they're Active again already), so they only fill the timeline.
RESIGNED: tuple[tuple[str, tuple[str, ...]], ...] = (
    ("2026-08-25", ("Millie Jones",)),
    ("2026-09-17", ("Jack Willson",)),
    ("2026-09-23", ("Leo Shelby",)),
)
REINSTATED: tuple[tuple[str, tuple[str, ...]], ...] = (
    ("2026-09-13", ("Millie Jones",)),
    ("2026-09-30", ("Jack Willson",)),
    ("2026-10-02", ("Leo Shelby",)),
)
REINSTATED_AS = "Mechanic"

# Intern Mechanic -> Mechanic promotions: (date, people). History-only; the
# records already show Mechanic. Dates are Sarkaar's sheet where it has one.
PROMOTED: tuple[tuple[str, tuple[str, ...]], ...] = (
    ("2026-08-21", ("Henry Wick",)),
    ("2026-08-23", ("Max Patel",)),
    ("2026-08-24", ("Millie Jones", "Lisa Clayton", "Aryan Agarwal")),
    ("2026-08-25", ("Samay Lala",)),
    ("2026-09-06", ("Mayank Baisla",)),
    ("2026-09-08", ("Leo Shelby",)),
    ("2026-09-12", ("Dino James",)),
    ("2026-09-14", ("Jack Willson", "Michael Bablu")),
    ("2026-09-24", ("Arthur Gangay",)),
    ("2026-09-26", ("Oggy Oberoi",)),
    ("2026-10-02", ("Edwards Gogo", "Alex Mersain")),
    ("2026-10-03", ("Lalu Patel",)),
    ("2026-10-13", ("Yuvi Thakur",)),
)
PROMOTED_FROM, PROMOTED_TO = "Intern Mechanic", "Mechanic"

# Still owed at the final amount (confirmed by Sarkaar).
STILL_OWED = {"zaisha", "baali singh"}


def commission_notes() -> list[tuple[str, str, str]]:
    """(date, reason, person) -- one Note per fine chain, at its final amount."""
    from datetime import date as _date

    chains: dict[str, list[list[tuple[str, int]]]] = {}
    for day, amount, people in FINES:
        for name in people:
            person = ALIASES.get(name.lower(), name)  # one person, however tagged
            runs = chains.setdefault(person, [])
            last = runs[-1][-1] if runs else None
            gap = (
                (_date.fromisoformat(day) - _date.fromisoformat(last[0])).days
                if last
                else None
            )
            if last and gap is not None and gap <= 3 and amount > last[1]:
                runs[-1].append((day, amount))
            else:
                runs.append([(day, amount)])
    notes = []
    for person, runs in chains.items():
        for run in runs:
            (start, first), (end, final) = run[0], run[-1]
            span = f"{start[8:]}/{start[5:7]}" + (
                f" to {end[8:]}/{end[5:7]}" if end != start else ""
            )
            reason = f"Commission fine ${final:,} ({span})"
            if len(run) > 1:
                reason += f", climbed from ${first:,}"
            if person.lower() in STILL_OWED and run is runs[-1]:
                reason += "; still owed"
            notes.append((end, reason, person))
    return sorted(notes)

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
    target = _norm(ALIASES.get(_norm(name), name))
    # The alias target first, then the name as written (the record may carry
    # either), then the target's first name to forgive a spelling difference.
    tries = [target, _norm(name), target.split()[0]]
    why = "no match"
    for wanted in dict.fromkeys(tries):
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
        if partial or len(exact) > 1:
            why = "ambiguous"
    return None, why


@dataclass
class Row:
    date: str
    event_type: str
    reason: str
    discord_name: str
    record_id: int | None
    record_name: str
    state: str  # "add" | "exists" | "no match" | "ambiguous"
    to_position: str = ""
    from_position: str = ""


def build_plan(
    records: Sequence[Any],
    existing: Iterable[Any],
    overrides: dict[str, int] | None = None,
) -> list[Row]:
    """One row per person per event, oldest first, deduped within an event.

    `overrides` maps a lowercased Discord name to the employee record id the
    importer picked by hand for a name that didn't match.
    """
    have = {
        (e["employee_record_id"], e["event_type"], e["event_date"], e["reason"] or "")
        for e in existing
    }
    # A promotion/leave/return already on a record that day counts as there,
    # whatever its wording (the site or the sheet import may have added it).
    have_any = {(rid, kind, day) for rid, kind, day, _ in have}
    by_id = {r["id"]: r for r in records}
    overrides = overrides or {}
    events = list(EVENTS) + [
        (day, "Note", reason, (person,)) for day, reason, person in commission_notes()
    ] + [
        (day, "Promoted", f"Promoted from {PROMOTED_FROM} to {PROMOTED_TO}", people)
        for day, people in PROMOTED
    ] + [
        (day, "Left", "Resigned (own request)", people) for day, people in RESIGNED
    ] + [
        (day, "Rejoined", f"Reinstated as {REINSTATED_AS}", people)
        for day, people in REINSTATED
    ]
    events.sort(key=lambda e: e[0])  # stable: strikes keep their issue order
    rows: list[Row] = []
    for date, event_type, reason, people in events:
        seen: set[int] = set()
        for person in people:
            record, why = match_record(person, records)
            if record is None and overrides.get(_norm(person)) in by_id:
                record, why = by_id[overrides[_norm(person)]], ""
            if record is None:
                rows.append(Row(date, event_type, reason, person, None, "", why))
                continue
            if record["id"] in seen:
                continue
            seen.add(record["id"])
            exists = (record["id"], event_type, date, reason) in have or (
                event_type in ("Promoted", "Left", "Rejoined")
                and (record["id"], event_type, date) in have_any
            )
            rows.append(
                Row(
                    date, event_type, reason, person, record["id"],
                    record["character_name"], "exists" if exists else "add",
                    REINSTATED_AS if event_type == "Rejoined"
                    else PROMOTED_TO if event_type == "Promoted" else "",
                    PROMOTED_FROM if event_type == "Promoted" else "",
                )
            )
    return rows
