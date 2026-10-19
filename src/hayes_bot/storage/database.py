"""Small transactional SQLite repository for auditable receipt processing."""

from __future__ import annotations

import hashlib
import json
import sqlite3
import threading
from collections.abc import Iterable, Iterator
from contextlib import contextmanager
from datetime import datetime, timedelta
from pathlib import Path
from uuid import uuid4

from hayes_bot.calculation.engine import calculate_receipt
from hayes_bot.calculation.models import CalculationResult, ParsedReceipt
from hayes_bot.names import proper_name
from hayes_bot.storage.migrations import run_migrations

REJECTABLE_STATUSES = ("approval_pending", "approved", "review_required")

# A profile's descriptive rank, set via the Staff Management screen, lowest to
# highest -- the ordering itself is meaningful, not just display order: index
# doubles as rank for the actor-vs-target hierarchy checks in web/app.py (only
# Manager/Boss/Sarkaar may grant roles at all, never above their own rank, and
# never to a target ranked at or above themselves). "Sarkaar" sits at the top
# for that comparison and so a real profile row can display/store it, but
# storing this string grants no actual authority by itself -- admin identity
# is still solely `Settings.sarkaar_discord_ids` (see `web.auth.is_admin`);
# web/app.py is what stops anyone but the hardcoded account from ever being
# assigned it.
PROFILE_ROLES: tuple[str, ...] = (
    "",
    "Intern Mechanic",
    "Mechanic",
    "Lead Mechanic",
    "Expert Mechanic",
    "Veteran Mechanic",
    "Manager",
    "Boss",
    "Sarkaar",
)


def profile_role_rank(role: str) -> int:
    """Where `role` sits in PROFILE_ROLES' hierarchy; unknown values rank lowest."""
    return PROFILE_ROLES.index(role) if role in PROFILE_ROLES else 0


# The order staff are *listed* in (Employee Records and Staff Management) --
# deliberately different from `profile_role_rank`'s permission hierarchy
# (where Sarkaar outranks Boss): here Boss sorts first on its own, Sarkaar and Manager tie for
# second (each tuple below is a tie-group, broken only by name), and the
# remaining positions keep their usual seniority below that.
_POSITION_DISPLAY_TIERS: tuple[tuple[str, ...], ...] = (
    ("Boss",),
    ("Sarkaar", "Manager"),
    ("Veteran Mechanic",),
    ("Expert Mechanic",),
    ("Lead Mechanic",),
    ("Mechanic",),
    ("Intern Mechanic",),
    ("",),
)


def position_display_rank(position: str) -> int:
    """Sort key for a position under Employee Records' own hierarchy above."""
    for tier_index, positions in enumerate(_POSITION_DISPLAY_TIERS):
        if position in positions:
            return tier_index
    return len(_POSITION_DISPLAY_TIERS)


# Employee Records' status sort order: currently employed first, then
# voluntary departures, then involuntary ones -- Left grouped next to
# Resigned (another voluntary exit) and Terminated next to Fired (another
# involuntary one).
_EMPLOYEE_RECORD_STATUS_ORDER: tuple[str, ...] = (
    "Active",
    "Resigned",
    "Left",
    "Fired",
    "Terminated",
)


def _employee_record_status_rank(status: str) -> int:
    """Sort key for a status under Employee Records' own ordering above."""
    return (
        _EMPLOYEE_RECORD_STATUS_ORDER.index(status)
        if status in _EMPLOYEE_RECORD_STATUS_ORDER
        else len(_EMPLOYEE_RECORD_STATUS_ORDER)
    )


# The fixed set of tow truck models Tow Truck Management may assign -- these are
# the only three that actually exist, so it's a closed choice, not free text.
TOW_TRUCK_MODELS: tuple[str, ...] = (
    "MLT Flatbed Tow Truck",
    "MLT Custom Tow Truck",
    "Slam Civilian Tow Truck",
)

# What a staff member owes for a week's commission unless an admin overrides
# it for that specific (period, staff member) row.
DEFAULT_WEEKLY_COMMISSION_CENTS = 1_500_000  # $15,000

# These ranks run the shop rather than work the floor, so they don't owe a
# weekly commission -- a due generated for one of them is $0 and marked paid
# automatically, rather than showing as an outstanding debt to collect.
COMMISSION_EXEMPT_ROLES: tuple[str, ...] = ("Manager", "Boss", "Sarkaar")

# What one "Impose Fine" click adds on top of a late week's commission due.
COMMISSION_FINE_CENTS = 300_000  # $3,000

# Why a week's commission due was waived. "Other" must come with a note.
COMMISSION_WAIVE_REASONS: tuple[str, ...] = ("LOA", "Other")
_WAIVE_NOTE_MAX_LENGTH = 200

# An employee_records row's status -- "Active" is everyone currently on
# staff; the rest are the distinct ways someone stops being on staff, kept
# separate (not merged into one "inactive" bucket) because the reason and
# record-keeping expectations differ for each.
EMPLOYEE_STATUSES: tuple[str, ...] = ("Active", "Left", "Resigned", "Fired", "Terminated")

# An employee_records row's NOC (No Objection Certificate) clearance state.
# Meaningless while someone is still Active (there's nothing to clear yet),
# so the web layer displays "--" for Active rows regardless of this value.
NOC_STATUSES: tuple[str, ...] = ("Pending", "On Hold", "Cleared")

# The dated events that make up an employee's history. Promoted/Demoted also
# move the record's current position; Strike/Strike Removed drive the strike
# count; the rest are informational.
EMPLOYEE_EVENT_TYPES: tuple[str, ...] = (
    "Joined",
    "Promoted",
    "Demoted",
    "Strike",
    "Strike Removed",
    "Warning",
    "LOA Start",
    "LOA End",
    "Left",
    "Rejoined",
    "Note",
)
MAX_STRIKES = 3
# How long a strike stays active, counted from the day it was issued.
STRIKE_DAYS = 14

# The Google Forms whose responses are stored in form_submissions.
FORM_TYPES: tuple[str, ...] = ("application", "resignation", "contract", "agreement")

# Which question text fills which searchable column; first match wins, so
# "Discord Username" must be tried before anything that merely says "name".
_FORM_FIELD_LABELS: tuple[tuple[str, str], ...] = (
    ("email", "email"),
    ("discord_username", "discord username"),
    ("discord_user_id", "discord user id"),
    ("discord_user_id", "discord id"),
    ("character_name", "character name"),
    ("character_id", "character id"),
    ("character_id", "character cid"),
    ("phone_number", "phone number"),
)


# When a staff member joined, per the HR roster (matched on Discord ID, else
# CID). Commission starts the week they joined, so dues for earlier weeks are
# never created and leftover ones are hidden. No roster entry -> no limit.
_JOINED_ON_SQL = """COALESCE((
    SELECT er.date_joined FROM employee_records er
    WHERE COALESCE(er.date_joined, '') <> ''
      AND ((er.discord_id <> '' AND er.discord_id = profiles.discord_id)
           OR TRIM(er.character_id) = TRIM(profiles.cid))
    ORDER BY er.id DESC LIMIT 1
), '0000-00-00')"""

# For rows already in commission_payments joined to periods: true when the due
# is for a week before they joined and nothing real (a fine, a human-marked
# payment) was ever recorded on it.
_BEFORE_JOINING_SQL = f"""({_JOINED_ON_SQL} > periods.ends_on
    AND commission_payments.fine_cents = 0
    AND (commission_payments.paid = 0 OR COALESCE(commission_payments.marked_by, '') = 'system'))"""


def form_fields(answers: list[dict[str, str]]) -> dict[str, str]:
    """The searchable fields (CID, name, Discord username/ID, ...) pulled out
    of a response's ordered question/answer list."""
    return _form_fields(answers)


def _form_fields(answers: list[dict[str, str]]) -> dict[str, str]:
    fields = {name: "" for name, _ in _FORM_FIELD_LABELS}
    for entry in answers:
        question = entry["question"].lower()
        for name, label in _FORM_FIELD_LABELS:
            if label in question and not fields[name]:
                fields[name] = entry["answer"].strip()
                break
    fields["character_name"] = proper_name(fields["character_name"])
    return fields


class ReceiptStore:
    """Persistence boundary; callers provide already parsed and calculated data."""

    def __init__(self, path: str | Path) -> None:
        self.path = str(path)
        if self.path != ":memory:":
            Path(self.path).parent.mkdir(parents=True, exist_ok=True)
        # check_same_thread=False: Flask's dev server dispatches requests across
        # threads while sharing one ReceiptStore/connection built at app
        # startup. SQLite's default build is thread-safe at the C level
        # ("serialized" mode); `_lock` serializes `_transaction()` so two
        # threads can't interleave BEGIN/COMMIT on the shared connection.
        self._lock = threading.RLock()
        self._connection = sqlite3.connect(self.path, check_same_thread=False)
        self._connection.row_factory = sqlite3.Row
        self._connection.execute("PRAGMA foreign_keys = ON")
        self._connection.execute("PRAGMA journal_mode = WAL")
        self._connection.execute("PRAGMA busy_timeout = 5000")
        run_migrations(self._connection)

    def close(self) -> None:
        self._connection.close()

    def registered_channel_ids(self) -> set[str]:
        rows = self._connection.execute(
            "SELECT channel_id FROM reimbursement_tickets WHERE active = 1"
        ).fetchall()
        return {str(row["channel_id"]) for row in rows}

    def get_registered_ticket(self, channel_id: str) -> sqlite3.Row | None:
        return self._connection.execute(
            """
            SELECT * FROM reimbursement_tickets
            WHERE channel_id = ? AND active = 1
            """,
            (channel_id,),
        ).fetchone()

    def get_ticket(self, ticket_id: int) -> sqlite3.Row | None:
        return self._connection.execute(
            "SELECT * FROM tickets WHERE id = ?", (ticket_id,)
        ).fetchone()

    def get_profile(self, discord_id: str) -> sqlite3.Row | None:
        return self._connection.execute(
            "SELECT * FROM profiles WHERE discord_id = ?", (discord_id,)
        ).fetchone()

    def create_profile(
        self, discord_id: str, *, username: str, ingame_name: str, cid: str, status: str
    ) -> None:
        """Create a Discord account's one-time profile (in-game name + CID).

        One row per Discord account, created once at first login -- there is no
        update path for `ingame_name`/`cid` here on purpose; editing an existing
        profile isn't a feature yet. `status` is 'approved' immediately for a
        hardcoded Sarkaar admin (see `Settings.sarkaar_discord_ids`), 'pending'
        otherwise, gated behind an admin approving it via the Staff Management
        screen.
        """
        ingame_name = proper_name(ingame_name)
        cid = cid.strip()
        if not ingame_name:
            raise ValueError("In-game name is required")
        if not cid:
            raise ValueError("CID is required")
        now = datetime.now().astimezone().isoformat()
        with self._transaction() as connection:
            connection.execute(
                """
                INSERT INTO profiles (
                    discord_id, username, ingame_name, cid, status, created_at, updated_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?)
                """,
                (discord_id, username, ingame_name, cid, status, now, now),
            )
            record = self._profile_record(connection, discord_id, cid)
            if record is not None and record["position"]:
                self._sync_profile_role(connection, record, record["position"], discord_id, now)

    def update_profile_username(self, discord_id: str, username: str) -> None:
        """Keep a profile's displayed Discord username current on every login."""
        with self._transaction() as connection:
            connection.execute(
                "UPDATE profiles SET username = ?, updated_at = ? WHERE discord_id = ?",
                (username, datetime.now().astimezone().isoformat(), discord_id),
            )

    def list_profiles(
        self, *, search: str | None = None, status: str | None = None
    ) -> list[sqlite3.Row]:
        clauses: list[str] = []
        params: list[str] = []
        if search:
            like = f"%{search.strip()}%"
            clauses.append(
                "(username LIKE ? OR ingame_name LIKE ? OR cid LIKE ? OR discord_id LIKE ?)"
            )
            params.extend([like, like, like, like])
        if status:
            clauses.append("status = ?")
            params.append(status)
        where = f"WHERE {' AND '.join(clauses)}" if clauses else ""
        rows = self._connection.execute(
            f"SELECT * FROM profiles {where} ORDER BY created_at DESC", params
        ).fetchall()
        # Pending sign-ups first (they need action), then active staff by
        # position -- Boss, Manager/Sarkaar, then seniority -- then disabled.
        status_order = {"pending": 0, "approved": 1, "disabled": 2}
        return sorted(
            rows,
            key=lambda row: (
                status_order.get(row["status"], 3),
                position_display_rank(row["role"] or ""),
                (row["ingame_name"] or "").lower(),
            ),
        )

    def set_profile_status(self, discord_id: str, status: str, *, actor_id: str) -> None:
        if status not in ("pending", "approved", "disabled"):
            raise ValueError(f"Unknown profile status: {status}")
        now = datetime.now().astimezone().isoformat()
        with self._transaction() as connection:
            previous = connection.execute(
                "SELECT status FROM profiles WHERE discord_id = ?", (discord_id,)
            ).fetchone()
            connection.execute(
                """
                UPDATE profiles
                SET status = ?, updated_at = ?, approved_by = ?, approved_at = ?
                WHERE discord_id = ?
                """,
                (status, now, actor_id, now, discord_id),
            )
            if previous is not None and previous["status"] != status:
                self._audit(
                    connection,
                    event_type="profile_status_changed",
                    actor_id=actor_id,
                    receipt_id=None,
                    period_id=None,
                    details={
                        "discord_id": discord_id,
                        "from_status": previous["status"],
                        "to_status": status,
                    },
                    created_at=now,
                )

    def set_profile_role(self, discord_id: str, role: str, *, actor_id: str) -> None:
        """Set a profile's rank, recording who changed it and from what.

        Every other action that changes something an admin might dispute later
        (rejecting a receipt, recording a payout) already writes to
        audit_events; role/approval changes previously didn't, which meant
        "who promoted this person" or "who re-enabled them" was unrecoverable
        once the profiles row was overwritten. Skips the audit write when the
        value doesn't actually change (e.g. re-saving the same role), so this
        stays a real change history, not a click log.
        """
        role = role.strip()
        if role not in PROFILE_ROLES:
            raise ValueError(f"Unknown role: {role!r}")
        now = datetime.now().astimezone().isoformat()
        with self._transaction() as connection:
            previous = connection.execute(
                "SELECT role FROM profiles WHERE discord_id = ?", (discord_id,)
            ).fetchone()
            connection.execute(
                "UPDATE profiles SET role = ?, updated_at = ? WHERE discord_id = ?",
                (role, now, discord_id),
            )
            if previous is not None and previous["role"] != role:
                self._sync_record_position(connection, discord_id, role, actor_id, now)
                self._audit(
                    connection,
                    event_type="profile_role_changed",
                    actor_id=actor_id,
                    receipt_id=None,
                    period_id=None,
                    details={
                        "discord_id": discord_id,
                        "from_role": previous["role"],
                        "to_role": role,
                    },
                    created_at=now,
                )

    def has_active_tow_truck(self, discord_id: str) -> bool:
        """Whether `discord_id` still has a truck assignment on file at all --
        there's no separate "returned" flag; the assignment simply gets
        deleted in Tow Truck Management once the truck is back."""
        row = self._connection.execute(
            "SELECT EXISTS(SELECT 1 FROM tow_trucks WHERE discord_id = ?) AS has_truck",
            (discord_id,),
        ).fetchone()
        return bool(row["has_truck"])

    def has_unpaid_commission_dues(self, discord_id: str) -> bool:
        row = self._connection.execute(
            "SELECT EXISTS(SELECT 1 FROM commission_payments "
            "WHERE discord_id = ? AND paid = 0 AND waived = 0) AS has_unpaid",
            (discord_id,),
        ).fetchone()
        return bool(row["has_unpaid"])

    def delete_profile(self, discord_id: str, *, actor_id: str) -> None:
        """Permanently remove a profile and every other row tied to it.

        This wipes the full history -- receipts, their receipt_versions,
        payouts, tow truck assignments, and commission dues -- for this
        `discord_id`, not just the profile row. `audit_events` rows are kept
        (both ones this person authored and ones referencing one of their
        now-deleted receipts, with `receipt_id` cleared on those so the
        now-dangling foreign key doesn't block the receipt delete): the
        audit log stays a record of what happened even after the underlying
        data is gone, rather than being rewritten by the deletion itself.
        What was wiped is summarized in this call's own audit entry so the
        deletion remains traceable there.
        """
        now = datetime.now().astimezone().isoformat()
        with self._transaction() as connection:
            profile = connection.execute(
                "SELECT * FROM profiles WHERE discord_id = ?", (discord_id,)
            ).fetchone()
            if profile is None:
                raise ValueError("Profile not found")
            has_truck = self.has_active_tow_truck(discord_id)
            has_unpaid = self.has_unpaid_commission_dues(discord_id)
            receipt_ids = [
                row["id"]
                for row in connection.execute(
                    "SELECT id FROM receipts WHERE author_id = ?", (discord_id,)
                ).fetchall()
            ]
            receipt_versions_deleted = 0
            if receipt_ids:
                placeholders = ",".join("?" for _ in receipt_ids)
                receipt_versions_deleted = connection.execute(
                    f"DELETE FROM receipt_versions WHERE receipt_id IN ({placeholders})",
                    receipt_ids,
                ).rowcount
                # audit_events.receipt_id is a foreign key into receipts -- the
                # rows themselves stay (that's the "leave the audit log alone"
                # part), but the reference has to be cleared first or deleting
                # the receipt underneath it violates the FK constraint.
                connection.execute(
                    f"UPDATE audit_events SET receipt_id = NULL "
                    f"WHERE receipt_id IN ({placeholders})",
                    receipt_ids,
                )
            receipts_deleted = connection.execute(
                "DELETE FROM receipts WHERE author_id = ?", (discord_id,)
            ).rowcount
            payouts_deleted = connection.execute(
                "DELETE FROM payouts WHERE author_id = ?", (discord_id,)
            ).rowcount
            connection.execute(
                "DELETE FROM commission_payments WHERE discord_id = ?", (discord_id,)
            )
            connection.execute("DELETE FROM tow_trucks WHERE discord_id = ?", (discord_id,))
            connection.execute("DELETE FROM profiles WHERE discord_id = ?", (discord_id,))
            details: dict[str, object] = {
                "discord_id": discord_id,
                "ingame_name": profile["ingame_name"],
                "cid": profile["cid"],
                "receipts_deleted": receipts_deleted,
                "receipt_versions_deleted": receipt_versions_deleted,
                "payouts_deleted": payouts_deleted,
                "had_active_tow_truck": bool(has_truck),
                "had_unpaid_commission_dues": bool(has_unpaid),
            }
            self._audit(
                connection,
                event_type="profile_deleted",
                actor_id=actor_id,
                receipt_id=None,
                period_id=None,
                details=details,
                created_at=now,
            )

    def list_periods(self, *, limit: int) -> list[sqlite3.Row]:
        """The most recent weeks, newest first."""
        return self._connection.execute(
            "SELECT * FROM periods ORDER BY starts_on DESC LIMIT ?", (limit,)
        ).fetchall()

    def create_period(self, starts_on: str, ends_on: str) -> int:
        with self._transaction() as connection:
            connection.execute(
                "INSERT OR IGNORE INTO periods (starts_on, ends_on) VALUES (?, ?)",
                (starts_on, ends_on),
            )
            row = connection.execute(
                "SELECT id FROM periods WHERE starts_on = ? AND ends_on = ?",
                (starts_on, ends_on),
            ).fetchone()
            assert row is not None
            return int(row["id"])

    def save_web_receipt(
        self,
        *,
        author_id: str,
        submitted_at: str,
        content: str,
        period_id: int,
        parsed: ParsedReceipt,
        calculation: CalculationResult | None = None,
    ) -> tuple[int, str, int]:
        """Store a receipt submitted through the website, linked to `author_id`.

        There is no Discord message behind this, so `message_id` is a synthetic
        `web:<uuid>` value and `channel_id` a `web:<author_id>` placeholder, both
        only there to satisfy the bot-era NOT NULL (UNIQUE) columns.

        A clean 100%-eligible result is approved immediately; review-required
        and ineligible-percentage results are stored at $0. Returns
        (receipt_id, stored_status, stored_contribution_cents) so the caller can
        show the outcome without a second read.
        """
        calculation = calculation or calculate_receipt(parsed)
        stored_status = calculation.status.value
        stored_contribution_cents = calculation.contribution_cents
        if calculation.status.value == "eligible":
            stored_status = "approved"
        message_id = f"web:{uuid4().hex}"
        channel_id = f"web:{author_id}"
        now = datetime.now().astimezone().isoformat()
        content_hash = hashlib.sha256(content.encode("utf-8")).hexdigest()
        parsed_json = json.dumps(_parsed_to_dict(parsed), sort_keys=True)
        calculation_json = json.dumps(_calculation_to_dict(calculation), sort_keys=True)

        with self._transaction() as connection:
            period = connection.execute(
                "SELECT id FROM periods WHERE id = ?", (period_id,)
            ).fetchone()
            if period is None:
                raise ValueError(f"Unknown reimbursement period: {period_id}")
            cursor = connection.execute(
                """
                INSERT INTO receipts (
                    message_id, channel_id, author_id, message_created_at,
                    current_content, content_hash, period_id, status,
                    contribution_cents, parsed_json, calculation_json,
                    created_at, updated_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    message_id,
                    channel_id,
                    author_id,
                    submitted_at,
                    content,
                    content_hash,
                    period_id,
                    stored_status,
                    stored_contribution_cents,
                    parsed_json,
                    calculation_json,
                    now,
                    now,
                ),
            )
            receipt_id = int(cursor.lastrowid)
            connection.execute(
                """
                INSERT INTO receipt_versions (
                    receipt_id, event_type, content, content_hash,
                    parsed_json, calculation_json, observed_at
                ) VALUES (?, 'created', ?, ?, ?, ?, ?)
                """,
                (receipt_id, content, content_hash, parsed_json, calculation_json, now),
            )
            self._audit(
                connection,
                event_type="web_receipt_submitted",
                actor_id=author_id,
                receipt_id=receipt_id,
                period_id=period_id,
                details={
                    "message_id": message_id,
                    "content_hash": content_hash,
                    "status": stored_status,
                    "contribution_cents": stored_contribution_cents,
                },
                created_at=now,
            )
            return receipt_id, stored_status, stored_contribution_cents

    def recalculate_receipt(
        self, receipt_id: int, *, actor_id: str, parsed: ParsedReceipt
    ) -> tuple[str, int]:
        """Re-run the calculation for a review-required receipt.

        For when the parser or rules have since learned to read its text (a new
        repair alias, say). The same outcome mapping as a fresh submission
        applies: eligible is approved at the calculated amount, anything else
        is stored at $0 -- a receipt that still can't be read just stays
        review-required. Returns (stored_status, stored_contribution_cents).
        """
        calculation = calculate_receipt(parsed)
        stored_status = calculation.status.value
        if stored_status == "eligible":
            stored_status = "approved"
        stored_contribution_cents = calculation.contribution_cents
        now = datetime.now().astimezone().isoformat()
        parsed_json = json.dumps(_parsed_to_dict(parsed), sort_keys=True)
        calculation_json = json.dumps(_calculation_to_dict(calculation), sort_keys=True)

        with self._transaction() as connection:
            row = connection.execute(
                "SELECT id, period_id, status, current_content, content_hash FROM receipts "
                "WHERE id = ?",
                (receipt_id,),
            ).fetchone()
            if row is None:
                raise ValueError("Receipt was not found")
            if row["status"] != "review_required":
                raise ValueError("Only a review-required receipt can be recalculated")
            connection.execute(
                """
                UPDATE receipts
                SET status = ?, contribution_cents = ?, parsed_json = ?,
                    calculation_json = ?, updated_at = ?
                WHERE id = ?
                """,
                (
                    stored_status,
                    stored_contribution_cents,
                    parsed_json,
                    calculation_json,
                    now,
                    row["id"],
                ),
            )
            connection.execute(
                """
                INSERT INTO receipt_versions (
                    receipt_id, event_type, content, content_hash,
                    parsed_json, calculation_json, observed_at
                ) VALUES (?, 'recalculated', ?, ?, ?, ?, ?)
                """,
                (
                    row["id"],
                    row["current_content"],
                    row["content_hash"],
                    parsed_json,
                    calculation_json,
                    now,
                ),
            )
            self._audit(
                connection,
                event_type="receipt_recalculated",
                actor_id=actor_id,
                receipt_id=row["id"],
                period_id=row["period_id"],
                details={
                    "previous_status": row["status"],
                    "status": stored_status,
                    "contribution_cents": stored_contribution_cents,
                    "reason": calculation.reason,
                },
                created_at=now,
            )
        return stored_status, stored_contribution_cents

    def approve_receipt_with_amount(
        self, receipt_id: int, amount_cents: int, *, actor_id: str, note: str = ""
    ) -> None:
        """Approve a review-required receipt at an amount an admin worked out
        by hand, for when the parser still can't read it. The manual amount,
        who set it and why are kept in `calculation_json` (`manual`) so the
        receipt shows it was hand-approved, not calculated."""
        if amount_cents < 0:
            raise ValueError("Amount can't be negative")
        note = note.strip()
        now = datetime.now().astimezone().isoformat()
        with self._transaction() as connection:
            row = connection.execute(
                "SELECT id, period_id, status, current_content, content_hash, "
                "parsed_json, calculation_json FROM receipts WHERE id = ?",
                (receipt_id,),
            ).fetchone()
            if row is None:
                raise ValueError("Receipt was not found")
            if row["status"] != "review_required":
                raise ValueError("Only a review-required receipt can be approved by hand")
            previous_reason = None
            if row["calculation_json"]:
                previous_reason = json.loads(row["calculation_json"]).get("reason")
            calculation_json = json.dumps(
                {
                    "status": "eligible",
                    "contribution_cents": amount_cents,
                    "reason": None,
                    "manual": {
                        "amount_cents": amount_cents,
                        "approved_by": actor_id,
                        "approved_at": now,
                        "note": note,
                        "review_reason": previous_reason,
                    },
                },
                sort_keys=True,
            )
            connection.execute(
                """
                UPDATE receipts
                SET status = 'approved', contribution_cents = ?, calculation_json = ?,
                    updated_at = ?
                WHERE id = ?
                """,
                (amount_cents, calculation_json, now, row["id"]),
            )
            connection.execute(
                """
                INSERT INTO receipt_versions (
                    receipt_id, event_type, content, content_hash,
                    parsed_json, calculation_json, observed_at
                ) VALUES (?, 'manually_approved', ?, ?, ?, ?, ?)
                """,
                (
                    row["id"],
                    row["current_content"],
                    row["content_hash"],
                    row["parsed_json"] or "{}",
                    calculation_json,
                    now,
                ),
            )
            self._audit(
                connection,
                event_type="receipt_manually_approved",
                actor_id=actor_id,
                receipt_id=row["id"],
                period_id=row["period_id"],
                details={
                    "amount_cents": amount_cents,
                    "note": note,
                    "review_reason": previous_reason,
                },
                created_at=now,
            )

    def get_receipt_by_id(self, receipt_id: int) -> sqlite3.Row | None:
        return self._connection.execute(
            "SELECT * FROM receipts WHERE id = ?", (receipt_id,)
        ).fetchone()

    def list_receipts_by_submitter(self, author_id: str) -> list[sqlite3.Row]:
        return self._connection.execute(
            "SELECT * FROM receipts WHERE author_id = ? ORDER BY created_at DESC, id DESC",
            (author_id,),
        ).fetchall()

    def unpaid_total_cents(self, author_id: str) -> int:
        """Sum of this submitter's approved receipts not yet swept into a payout."""
        row = self._connection.execute(
            """
            SELECT COALESCE(SUM(contribution_cents), 0) AS total FROM receipts
            WHERE author_id = ? AND status = 'approved' AND payout_id IS NULL
            """,
            (author_id,),
        ).fetchone()
        assert row is not None
        return int(row["total"])

    def paid_total_cents(self, author_id: str) -> int:
        """Lifetime total this submitter has actually been paid (all payouts summed)."""
        row = self._connection.execute(
            "SELECT COALESCE(SUM(total_cents), 0) AS total FROM payouts WHERE author_id = ?",
            (author_id,),
        ).fetchone()
        assert row is not None
        return int(row["total"])

    def payout_totals_by_author(self, *, since: str | None = None) -> list[sqlite3.Row]:
        """Every author's summed payouts (`author_id`, `total_cents`), highest first.

        The cross-author counterpart to `paid_total_cents` -- used by the
        management dashboard for period/all-time totals and the top-earner
        stat. `since` is an ISO-8601 timestamp restricting to payouts with
        `paid_at >= since`; omit it for all-time.
        """
        # julianday() normalizes both sides to UTC; a plain string comparison
        # would misorder a server-local `paid_at` against an IST-offset `since`.
        where, params = "", ()
        if since is not None:
            where, params = "WHERE julianday(paid_at) >= julianday(?)", (since,)
        return self._connection.execute(
            f"""
            SELECT author_id, COALESCE(SUM(total_cents), 0) AS total_cents
            FROM payouts
            {where}
            GROUP BY author_id
            ORDER BY total_cents DESC
            """,
            params,
        ).fetchall()

    def record_payout(self, author_id: str, actor_id: str, *, note: str = "") -> int:
        """Mark every currently-unpaid approved receipt for `author_id` as paid.

        Returns the new payout's id. Raises if there's nothing to pay out --
        callers should check `unpaid_total_cents` first if they want to avoid
        the round trip, but this re-checks inside the transaction regardless,
        since the unpaid total could change between a GET rendering the page
        and this POST being submitted.
        """
        note = note.strip()
        now = datetime.now().astimezone().isoformat()
        with self._transaction() as connection:
            row = connection.execute(
                """
                SELECT COALESCE(SUM(contribution_cents), 0) AS total FROM receipts
                WHERE author_id = ? AND status = 'approved' AND payout_id IS NULL
                """,
                (author_id,),
            ).fetchone()
            total_cents = int(row["total"])
            if total_cents <= 0:
                raise ValueError("Nothing to pay out")
            cursor = connection.execute(
                """
                INSERT INTO payouts (author_id, total_cents, note, paid_by, paid_at)
                VALUES (?, ?, ?, ?, ?)
                """,
                (author_id, total_cents, note or None, actor_id, now),
            )
            payout_id = int(cursor.lastrowid)
            connection.execute(
                """
                UPDATE receipts SET payout_id = ?
                WHERE author_id = ? AND status = 'approved' AND payout_id IS NULL
                """,
                (payout_id, author_id),
            )
            self._audit(
                connection,
                event_type="payout_recorded",
                actor_id=actor_id,
                receipt_id=None,
                period_id=None,
                details={"author_id": author_id, "total_cents": total_cents, "note": note},
                created_at=now,
            )
            return payout_id

    def list_payouts(self, author_id: str) -> list[sqlite3.Row]:
        return self._connection.execute(
            "SELECT * FROM payouts WHERE author_id = ? ORDER BY id DESC",
            (author_id,),
        ).fetchall()

    UNDO_PAYOUT_WINDOW = timedelta(hours=24)

    def undo_payout(
        self, payout_id: int, actor_id: str, *, author_id: str | None = None
    ) -> None:
        """Reverse a payout: unmark its receipts as paid and delete the record.

        Deliberately narrow, as a misclick safety net rather than a general
        "edit history" feature: only the *most recent* payout for that
        submitter can be undone (an older one can't be pulled out from under
        later ones without the ordering getting confusing), and only within
        `UNDO_PAYOUT_WINDOW` of when it was recorded -- past that, the
        submitter may already be relying on it, and reversing it should be a
        manual adjustment with its own explanation, not a silent undo.

        `author_id`, when given, must be the payout's submitter, so a route
        scoped to one person can't undo someone else's payout by its id.
        """
        now_dt = datetime.now().astimezone()
        with self._transaction() as connection:
            payout = connection.execute(
                "SELECT * FROM payouts WHERE id = ?", (payout_id,)
            ).fetchone()
            if payout is None or (author_id is not None and payout["author_id"] != author_id):
                raise ValueError("Payout not found")
            latest = connection.execute(
                "SELECT id FROM payouts WHERE author_id = ? ORDER BY id DESC LIMIT 1",
                (payout["author_id"],),
            ).fetchone()
            if latest is None or latest["id"] != payout_id:
                raise ValueError("Only the most recent payout for a submitter can be undone")
            paid_at = datetime.fromisoformat(payout["paid_at"])
            if now_dt - paid_at > self.UNDO_PAYOUT_WINDOW:
                raise ValueError("This payout is too old to undo")
            connection.execute(
                "UPDATE receipts SET payout_id = NULL WHERE payout_id = ?", (payout_id,)
            )
            connection.execute("DELETE FROM payouts WHERE id = ?", (payout_id,))
            self._audit(
                connection,
                event_type="payout_undone",
                actor_id=actor_id,
                receipt_id=None,
                period_id=None,
                details={
                    "payout_id": payout_id,
                    "author_id": payout["author_id"],
                    "total_cents": payout["total_cents"],
                    "original_note": payout["note"],
                },
                created_at=now_dt.isoformat(),
            )

    def reject_receipt(self, message_id: str, actor_id: str, reason: str) -> None:
        """Reject a receipt, or reverse one that was already approved.

        Only `approval_pending`, `approved`, and `review_required` receipts can
        be rejected -- the last so an unreadable receipt can be closed out with
        a reason instead of sitting in review forever. Blocked once the
        receipt is swept into a payout (`record_payout`), or if it belongs to a
        bot-era ticket that was finalized (`ticket_finalizations`), so money
        already handed out is never silently un-counted.
        """
        now = datetime.now().astimezone().isoformat()
        reason = reason.strip()
        if not reason:
            raise ValueError("A rejection reason is required")
        with self._transaction() as connection:
            row = connection.execute(
                "SELECT id, period_id, status, channel_id, ticket_id, payout_id FROM receipts "
                "WHERE message_id = ?",
                (message_id,),
            ).fetchone()
            if row is None:
                raise ValueError("Receipt message was not found")
            if row["status"] not in REJECTABLE_STATUSES:
                raise ValueError(
                    "Only an approval-pending, approved, or review-required receipt "
                    "can be rejected"
                )
            if row["payout_id"] is not None:
                raise ValueError("This receipt has already been paid out and can't be rejected")
            finalization = connection.execute(
                """
                SELECT status FROM ticket_finalizations
                WHERE channel_id = ? OR (ticket_id IS NOT NULL AND ticket_id = ?)
                """,
                (row["channel_id"], row["ticket_id"]),
            ).fetchone()
            if finalization is not None and finalization["status"] != "OPEN":
                raise ValueError("Only receipts in an open ticket can be rejected")
            connection.execute(
                """
                UPDATE receipts
                SET status = 'rejected', contribution_cents = 0, updated_at = ?
                WHERE id = ?
                """,
                (now, row["id"]),
            )
            self._audit(
                connection,
                event_type="receipt_rejected",
                actor_id=actor_id,
                receipt_id=row["id"],
                period_id=row["period_id"],
                details={"message_id": message_id, "reason": reason},
                created_at=now,
            )

    def get_rejection(self, receipt_id: int) -> dict[str, object] | None:
        """Who rejected a receipt and why, for display in the admin UI.

        Reads back the audit trail `reject_receipt` wrote (there's no
        `rejected_by`/`rejected_reason` column on `receipts` itself); the most
        recent matching event covers a receipt rejected more than once via
        approve/reject reversal, though that's not a flow this app exposes.
        """
        row = self._connection.execute(
            """
            SELECT actor_id, details_json, created_at FROM audit_events
            WHERE receipt_id = ? AND event_type = 'receipt_rejected'
            ORDER BY id DESC LIMIT 1
            """,
            (receipt_id,),
        ).fetchone()
        if row is None:
            return None
        details = json.loads(row["details_json"])
        return {
            "actor_id": row["actor_id"],
            "reason": details["reason"],
            "rejected_at": row["created_at"],
        }

    def list_all_receipts(self) -> list[sqlite3.Row]:
        return self._connection.execute(
            "SELECT * FROM receipts ORDER BY author_id, created_at DESC, id DESC"
        ).fetchall()

    def create_tow_truck(
        self,
        *,
        discord_id: str,
        deposit_cents: int,
        paid: bool,
        date_assigned: str,
        truck_model: str,
        truck_number: str,
        actor_id: str,
    ) -> int:
        truck_model = truck_model.strip()
        truck_number = truck_number.strip()
        date_assigned = date_assigned.strip()
        if truck_model not in TOW_TRUCK_MODELS:
            raise ValueError("Unknown truck model")
        if not truck_number:
            raise ValueError("Truck number is required")
        if not date_assigned:
            raise ValueError("Date assigned is required")
        now = datetime.now().astimezone().isoformat()
        with self._transaction() as connection:
            profile = connection.execute(
                "SELECT * FROM profiles WHERE discord_id = ?", (discord_id,)
            ).fetchone()
            if profile is None:
                raise ValueError("Staff member not found")
            already_assigned = connection.execute(
                "SELECT id FROM tow_trucks WHERE discord_id = ?", (discord_id,)
            ).fetchone()
            if already_assigned is not None:
                raise ValueError("This staff member already has a truck assigned")
            cursor = connection.execute(
                """
                INSERT INTO tow_trucks (
                    discord_id, deposit_cents, paid, date_assigned, truck_model,
                    truck_number, assigned_by, created_at, updated_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    discord_id,
                    deposit_cents,
                    1 if paid else 0,
                    date_assigned,
                    truck_model,
                    truck_number,
                    actor_id,
                    now,
                    now,
                ),
            )
            tow_truck_id = int(cursor.lastrowid)
            self._audit(
                connection,
                event_type="tow_truck_assigned",
                actor_id=actor_id,
                receipt_id=None,
                period_id=None,
                details={
                    "tow_truck_id": tow_truck_id,
                    "discord_id": discord_id,
                    "ingame_name": profile["ingame_name"],
                    "cid": profile["cid"],
                    "truck_model": truck_model,
                    "truck_number": truck_number,
                    "deposit_cents": deposit_cents,
                },
                created_at=now,
            )
            return tow_truck_id

    def list_tow_trucks(self, *, search: str | None = None) -> list[sqlite3.Row]:
        clauses: list[str] = []
        params: list[str] = []
        if search:
            like = f"%{search.strip()}%"
            clauses.append(
                "(profiles.ingame_name LIKE ? OR profiles.cid LIKE ? "
                "OR profiles.discord_id LIKE ? OR tow_trucks.truck_model LIKE ? "
                "OR tow_trucks.truck_number LIKE ?)"
            )
            params.extend([like, like, like, like, like])
        where = f"WHERE {' AND '.join(clauses)}" if clauses else ""
        return self._connection.execute(
            f"""
            SELECT tow_trucks.*, profiles.ingame_name, profiles.cid
            FROM tow_trucks
            JOIN profiles ON profiles.discord_id = tow_trucks.discord_id
            {where}
            ORDER BY tow_trucks.created_at DESC
            """,
            params,
        ).fetchall()

    def tow_truck_assigned_discord_ids(self) -> set[str]:
        """Every staff member who already has a truck -- one truck per person,
        so this excludes them from the "assign a truck" picker."""
        rows = self._connection.execute("SELECT DISTINCT discord_id FROM tow_trucks").fetchall()
        return {row["discord_id"] for row in rows}

    def get_tow_truck(self, tow_truck_id: int) -> sqlite3.Row | None:
        return self._connection.execute(
            """
            SELECT tow_trucks.*, profiles.ingame_name, profiles.cid
            FROM tow_trucks
            JOIN profiles ON profiles.discord_id = tow_trucks.discord_id
            WHERE tow_trucks.id = ?
            """,
            (tow_truck_id,),
        ).fetchone()

    def update_tow_truck(
        self,
        tow_truck_id: int,
        *,
        deposit_cents: int,
        paid: bool,
        date_assigned: str,
        truck_model: str,
        truck_number: str,
        actor_id: str,
    ) -> None:
        truck_model = truck_model.strip()
        truck_number = truck_number.strip()
        date_assigned = date_assigned.strip()
        if truck_model not in TOW_TRUCK_MODELS:
            raise ValueError("Unknown truck model")
        if not truck_number:
            raise ValueError("Truck number is required")
        if not date_assigned:
            raise ValueError("Date assigned is required")
        now = datetime.now().astimezone().isoformat()
        with self._transaction() as connection:
            previous = connection.execute(
                "SELECT * FROM tow_trucks WHERE id = ?", (tow_truck_id,)
            ).fetchone()
            if previous is None:
                raise ValueError("Tow truck assignment not found")
            connection.execute(
                """
                UPDATE tow_trucks
                SET deposit_cents = ?, paid = ?, date_assigned = ?, truck_model = ?,
                    truck_number = ?, updated_at = ?
                WHERE id = ?
                """,
                (
                    deposit_cents,
                    1 if paid else 0,
                    date_assigned,
                    truck_model,
                    truck_number,
                    now,
                    tow_truck_id,
                ),
            )
            self._audit(
                connection,
                event_type="tow_truck_updated",
                actor_id=actor_id,
                receipt_id=None,
                period_id=None,
                details={
                    "tow_truck_id": tow_truck_id,
                    "discord_id": previous["discord_id"],
                    "deposit_cents": deposit_cents,
                    "paid": bool(paid),
                    "truck_model": truck_model,
                    "truck_number": truck_number,
                },
                created_at=now,
            )

    def delete_tow_truck(self, tow_truck_id: int, *, actor_id: str) -> None:
        now = datetime.now().astimezone().isoformat()
        with self._transaction() as connection:
            row = connection.execute(
                "SELECT * FROM tow_trucks WHERE id = ?", (tow_truck_id,)
            ).fetchone()
            if row is None:
                raise ValueError("Tow truck assignment not found")
            connection.execute("DELETE FROM tow_trucks WHERE id = ?", (tow_truck_id,))
            self._audit(
                connection,
                event_type="tow_truck_deleted",
                actor_id=actor_id,
                receipt_id=None,
                period_id=None,
                details={
                    "tow_truck_id": tow_truck_id,
                    "discord_id": row["discord_id"],
                    "truck_model": row["truck_model"],
                    "truck_number": row["truck_number"],
                },
                created_at=now,
            )

    def ensure_commission_payments_for_period(
        self, period_id: int, *, amount_due_cents: int
    ) -> None:
        """Create this week's commission due for every approved staff member
        who doesn't already have one for `period_id`.

        Idempotent via `commission_payments`' UNIQUE(period_id, discord_id) --
        safe to call on every page view. Only touches currently-approved
        profiles; a profile approved partway through a week gets picked up the
        next time this runs, and a since-disabled profile's past rows are left
        alone (still a real historical record of what they owed).

        A profile whose role is in `COMMISSION_EXEMPT_ROLES` (Manager/Boss/
        Sarkaar) gets a $0 due that's already marked paid -- they run the
        shop rather than work the floor, so there's nothing to collect and
        nothing that should ever show as outstanding for them.
        """
        now = datetime.now().astimezone().isoformat()
        exempt_placeholders = ",".join("?" for _ in COMMISSION_EXEMPT_ROLES)
        # Runs on every Commission Management page view, so skip the write
        # transaction entirely once every approved profile already has a row.
        missing = self._connection.execute(
            f"""
            SELECT EXISTS(
                SELECT 1 FROM profiles
                WHERE status = 'approved' AND NOT EXISTS (
                    SELECT 1 FROM commission_payments
                    WHERE period_id = ? AND discord_id = profiles.discord_id
                ) AND {_JOINED_ON_SQL} <= (SELECT ends_on FROM periods WHERE id = ?)
            ) AS missing
            """,
            (period_id, period_id),
        ).fetchone()
        if not missing["missing"]:
            return
        with self._transaction() as connection:
            connection.execute(
                f"""
                WITH staff AS (
                    SELECT discord_id, role IN ({exempt_placeholders}) AS exempt
                    FROM profiles WHERE status = 'approved'
                      AND {_JOINED_ON_SQL} <= (SELECT ends_on FROM periods WHERE id = ?)
                )
                INSERT OR IGNORE INTO commission_payments (
                    period_id, discord_id, amount_due_cents, paid, paid_at,
                    marked_by, created_at, updated_at
                )
                SELECT
                    ?, discord_id,
                    CASE WHEN exempt THEN 0 ELSE ? END,
                    exempt,
                    CASE WHEN exempt THEN ? END,
                    CASE WHEN exempt THEN 'system' END,
                    ?, ?
                FROM staff
                """,
                (*COMMISSION_EXEMPT_ROLES, period_id, period_id, amount_due_cents, now, now, now),
            )

    def list_commission_payments(
        self, period_id: int, *, search: str | None = None
    ) -> list[sqlite3.Row]:
        clauses = ["commission_payments.period_id = ?"]
        params: list[object] = [period_id]
        if search:
            like = f"%{search.strip()}%"
            clauses.append(
                "(profiles.ingame_name LIKE ? OR profiles.cid LIKE ? "
                "OR profiles.discord_id LIKE ?)"
            )
            params.extend([like, like, like])
        where = " AND ".join(clauses)
        rows = self._connection.execute(
            f"""
            SELECT commission_payments.*, profiles.ingame_name, profiles.cid, profiles.role
            FROM commission_payments
            JOIN profiles ON profiles.discord_id = commission_payments.discord_id
            JOIN periods ON periods.id = commission_payments.period_id
            WHERE {where} AND NOT {_BEFORE_JOINING_SQL}
            """,
            params,
        ).fetchall()
        # Paid dues float to the top (Manager/Boss/Sarkaar's auto-paid $0 dues
        # land there too), then grouped by rank highest-to-lowest within each
        # paid/unpaid bucket, matching the hierarchy staff have always used --
        # not something a plain SQL ORDER BY can express, since rank comes
        # from PROFILE_ROLES' position, not an alphabetical/numeric column.
        return sorted(
            rows,
            key=lambda row: (
                0 if row["paid"] or row["waived"] else 1,
                -profile_role_rank(row["role"]),
                row["ingame_name"].lower(),
            ),
        )

    def commission_status_for(self, discord_id: str, period_id: int) -> dict[str, object]:
        """One staff member's commission standing, for their own view.

        `current` is their due for `period_id` (None if they have no row for
        it). `overdue_*` covers unpaid dues from weeks that started before
        this one -- a due paid in advance for a later week isn't counted,
        and neither is a waived one.
        """
        current = self._connection.execute(
            "SELECT amount_due_cents, fine_cents, paid, paid_at, waived, waive_reason, "
            "waive_note FROM commission_payments WHERE discord_id = ? AND period_id = ?",
            (discord_id, period_id),
        ).fetchone()
        overdue = self._connection.execute(
            """
            SELECT COUNT(*) AS weeks,
                   COALESCE(SUM(
                       commission_payments.amount_due_cents + commission_payments.fine_cents
                   ), 0) AS total,
                   COALESCE(MAX(commission_payments.fine_cents > 0), 0) AS fined
            FROM commission_payments
            JOIN periods ON periods.id = commission_payments.period_id
            WHERE commission_payments.discord_id = ? AND commission_payments.paid = 0
              AND commission_payments.waived = 0
              AND periods.starts_on < (SELECT starts_on FROM periods WHERE id = ?)
            """,
            (discord_id, period_id),
        ).fetchone()
        return {
            "current": current,
            "overdue_weeks": int(overdue["weeks"]),
            "overdue_cents": int(overdue["total"]),
            "overdue_fined": bool(overdue["fined"]),
        }

    def unpaid_commission_for_week(
        self, starts_on: str, *, exclude_discord_ids: Iterable[str] = ()
    ) -> tuple[int, int]:
        """(count, total cents) of unpaid commission dues for the week
        starting `starts_on`. The total includes any fines on those dues.

        Only approved staff count -- a disabled or pending account's leftover
        due isn't money anyone is still collecting. Waived dues don't count.
        Skips `COMMISSION_EXEMPT_ROLES` by their *current* role (a due created
        before someone was promoted would otherwise still count) plus any
        `exclude_discord_ids` -- the hardcoded Sarkaar admins, whose profile
        role may not say "Sarkaar".
        """
        excluded = tuple(exclude_discord_ids)
        role_placeholders = ",".join("?" for _ in COMMISSION_EXEMPT_ROLES)
        id_clause = (
            f"AND commission_payments.discord_id NOT IN ({','.join('?' for _ in excluded)})"
            if excluded
            else ""
        )
        row = self._connection.execute(
            f"""
            SELECT COUNT(*) AS count,
                   COALESCE(SUM(
                       commission_payments.amount_due_cents + commission_payments.fine_cents
                   ), 0) AS total
            FROM commission_payments
            JOIN periods ON periods.id = commission_payments.period_id
            JOIN profiles ON profiles.discord_id = commission_payments.discord_id
            WHERE commission_payments.paid = 0
              AND commission_payments.waived = 0
              AND profiles.status = 'approved'
              AND periods.starts_on = ?
              AND NOT {_BEFORE_JOINING_SQL}
              AND COALESCE(profiles.role, '') NOT IN ({role_placeholders})
              {id_clause}
            """,
            (starts_on, *COMMISSION_EXEMPT_ROLES, *excluded),
        ).fetchone()
        assert row is not None
        return int(row["count"]), int(row["total"])

    def get_commission_payment(self, commission_id: int) -> sqlite3.Row | None:
        return self._connection.execute(
            """
            SELECT commission_payments.*, profiles.ingame_name, profiles.cid, profiles.role
            FROM commission_payments
            JOIN profiles ON profiles.discord_id = commission_payments.discord_id
            WHERE commission_payments.id = ?
            """,
            (commission_id,),
        ).fetchone()

    def set_commission_paid(self, commission_id: int, paid: bool, *, actor_id: str) -> None:
        now = datetime.now().astimezone().isoformat()
        with self._transaction() as connection:
            row = connection.execute(
                "SELECT * FROM commission_payments WHERE id = ?", (commission_id,)
            ).fetchone()
            if row is None:
                raise ValueError("Commission due not found")
            connection.execute(
                """
                UPDATE commission_payments
                SET paid = ?, paid_at = ?, marked_by = ?, updated_at = ?
                WHERE id = ?
                """,
                (1 if paid else 0, now if paid else None, actor_id, now, commission_id),
            )
            self._audit(
                connection,
                event_type="commission_marked_paid" if paid else "commission_marked_unpaid",
                actor_id=actor_id,
                receipt_id=None,
                period_id=row["period_id"],
                details={
                    "commission_id": commission_id,
                    "discord_id": row["discord_id"],
                    "amount_due_cents": row["amount_due_cents"],
                },
                created_at=now,
            )

    def mark_all_commissions_paid(self, period_id: int, *, actor_id: str) -> int:
        """Mark every unpaid, unwaived due in `period_id` paid in one go --
        for catching up a week whose payments were collected off the site.
        Each due gets its own audit entry, same as marking it one by one.
        Returns how many were marked."""
        now = datetime.now().astimezone().isoformat()
        with self._transaction() as connection:
            rows = connection.execute(
                "SELECT * FROM commission_payments "
                "WHERE period_id = ? AND paid = 0 AND waived = 0",
                (period_id,),
            ).fetchall()
            for row in rows:
                connection.execute(
                    """
                    UPDATE commission_payments
                    SET paid = 1, paid_at = ?, marked_by = ?, updated_at = ?
                    WHERE id = ?
                    """,
                    (now, actor_id, now, row["id"]),
                )
                self._audit(
                    connection,
                    event_type="commission_marked_paid",
                    actor_id=actor_id,
                    receipt_id=None,
                    period_id=period_id,
                    details={
                        "commission_id": row["id"],
                        "discord_id": row["discord_id"],
                        "amount_due_cents": row["amount_due_cents"],
                        "fine_cents": row["fine_cents"],
                        "bulk": True,
                    },
                    created_at=now,
                )
        return len(rows)

    def set_commission_fine(self, commission_id: int, imposed: bool, *, actor_id: str) -> None:
        """Add one fine to a late commission due, or clear its fines.

        `imposed=True` adds `COMMISSION_FINE_CENTS` on top of whatever fines
        the due already has, so each click is another $3,000. `imposed=False`
        records "no fine" and clears any fines. A paid or waived due can't be
        fined. Doesn't check that the week has ended -- that's a UI nudge for
        when to surface the button, not a rule this layer enforces.
        """
        now = datetime.now().astimezone().isoformat()
        with self._transaction() as connection:
            row = connection.execute(
                "SELECT * FROM commission_payments WHERE id = ?", (commission_id,)
            ).fetchone()
            if row is None:
                raise ValueError("Commission due not found")
            if imposed and (row["paid"] or row["waived"]):
                raise ValueError("A paid or waived commission can't be fined.")
            fine_cents = row["fine_cents"] + COMMISSION_FINE_CENTS if imposed else 0
            connection.execute(
                """
                UPDATE commission_payments
                SET fine_imposed = ?, fine_cents = ?, fine_decided_by = ?, fine_decided_at = ?,
                    updated_at = ?
                WHERE id = ?
                """,
                (1 if imposed else 0, fine_cents, actor_id, now, now, commission_id),
            )
            self._audit(
                connection,
                event_type="commission_fine_imposed" if imposed else "commission_fine_waived",
                actor_id=actor_id,
                receipt_id=None,
                period_id=row["period_id"],
                details={
                    "commission_id": commission_id,
                    "discord_id": row["discord_id"],
                    "from_fine_cents": row["fine_cents"],
                    "to_fine_cents": fine_cents,
                },
                created_at=now,
            )

    def outstanding_commissions(
        self, *, through_starts_on: str, exclude_discord_ids: Iterable[str] = ()
    ) -> list[sqlite3.Row]:
        """Every unpaid, unwaived due up to and including the week starting
        `through_starts_on`, for approved non-leadership staff -- one row per
        (staff member, week), oldest week first. Advance weeks are left out.
        """
        excluded = tuple(exclude_discord_ids)
        role_placeholders = ",".join("?" for _ in COMMISSION_EXEMPT_ROLES)
        id_clause = (
            f"AND commission_payments.discord_id NOT IN ({','.join('?' for _ in excluded)})"
            if excluded
            else ""
        )
        return self._connection.execute(
            f"""
            SELECT commission_payments.discord_id, profiles.ingame_name, periods.starts_on,
                   commission_payments.amount_due_cents, commission_payments.fine_cents
            FROM commission_payments
            JOIN periods ON periods.id = commission_payments.period_id
            JOIN profiles ON profiles.discord_id = commission_payments.discord_id
            WHERE commission_payments.paid = 0
              AND commission_payments.waived = 0
              AND profiles.status = 'approved'
              AND periods.starts_on <= ?
              AND NOT {_BEFORE_JOINING_SQL}
              AND COALESCE(profiles.role, '') NOT IN ({role_placeholders})
              {id_clause}
            ORDER BY periods.starts_on, profiles.ingame_name COLLATE NOCASE
            """,
            (through_starts_on, *COMMISSION_EXEMPT_ROLES, *excluded),
        ).fetchall()

    def record_event(self, event_type: str, *, actor_id: str, details: dict[str, object]) -> None:
        """Add an audit entry for something that isn't a row change, such as
        a message sent to Discord from the site."""
        now = datetime.now().astimezone().isoformat()
        with self._transaction() as connection:
            self._audit(
                connection,
                event_type=event_type,
                actor_id=actor_id,
                receipt_id=None,
                period_id=None,
                details=details,
                created_at=now,
            )

    def waive_commission(
        self, commission_id: int, reason: str, note: str = "", *, actor_id: str
    ) -> None:
        """Waive one week's due (e.g. the staff member was on LOA).

        A waived due is settled without being collected: it stops counting as
        unpaid, overdue or fine-eligible, but isn't marked paid. Only an unpaid
        due can be waived.
        """
        note = note.strip()
        if reason not in COMMISSION_WAIVE_REASONS:
            raise ValueError("Pick a reason for waiving this commission.")
        if reason == "Other" and not note:
            raise ValueError("Add a note explaining why this commission is waived.")
        if len(note) > _WAIVE_NOTE_MAX_LENGTH:
            raise ValueError(f"Keep the note under {_WAIVE_NOTE_MAX_LENGTH} characters.")
        now = datetime.now().astimezone().isoformat()
        with self._transaction() as connection:
            row = connection.execute(
                "SELECT * FROM commission_payments WHERE id = ?", (commission_id,)
            ).fetchone()
            if row is None:
                raise ValueError("Commission due not found")
            if row["paid"]:
                raise ValueError("This commission is already paid, so there's nothing to waive.")
            if row["waived"]:
                raise ValueError("This commission is already waived.")
            connection.execute(
                """
                UPDATE commission_payments
                SET waived = 1, waive_reason = ?, waive_note = ?, waived_by = ?,
                    waived_at = ?, updated_at = ?
                WHERE id = ?
                """,
                (reason, note or None, actor_id, now, now, commission_id),
            )
            self._audit(
                connection,
                event_type="commission_waived",
                actor_id=actor_id,
                receipt_id=None,
                period_id=row["period_id"],
                details={
                    "commission_id": commission_id,
                    "discord_id": row["discord_id"],
                    "amount_due_cents": row["amount_due_cents"],
                    "reason": reason,
                    "note": note,
                },
                created_at=now,
            )

    def unwaive_commission(self, commission_id: int, *, actor_id: str) -> None:
        """Undo a waive, so the due is owed (unpaid) again."""
        now = datetime.now().astimezone().isoformat()
        with self._transaction() as connection:
            row = connection.execute(
                "SELECT * FROM commission_payments WHERE id = ?", (commission_id,)
            ).fetchone()
            if row is None:
                raise ValueError("Commission due not found")
            if not row["waived"]:
                raise ValueError("This commission isn't waived.")
            connection.execute(
                """
                UPDATE commission_payments
                SET waived = 0, waive_reason = NULL, waive_note = NULL, waived_by = NULL,
                    waived_at = NULL, updated_at = ?
                WHERE id = ?
                """,
                (now, commission_id),
            )
            self._audit(
                connection,
                event_type="commission_unwaived",
                actor_id=actor_id,
                receipt_id=None,
                period_id=row["period_id"],
                details={
                    "commission_id": commission_id,
                    "discord_id": row["discord_id"],
                    "previous_reason": row["waive_reason"],
                    "previous_note": row["waive_note"],
                },
                created_at=now,
            )

    def update_commission_amount(
        self, commission_id: int, amount_due_cents: int, *, actor_id: str
    ) -> None:
        if amount_due_cents < 0:
            raise ValueError("Amount due can't be negative")
        now = datetime.now().astimezone().isoformat()
        with self._transaction() as connection:
            row = connection.execute(
                "SELECT * FROM commission_payments WHERE id = ?", (commission_id,)
            ).fetchone()
            if row is None:
                raise ValueError("Commission due not found")
            connection.execute(
                "UPDATE commission_payments SET amount_due_cents = ?, updated_at = ? WHERE id = ?",
                (amount_due_cents, now, commission_id),
            )
            if row["amount_due_cents"] != amount_due_cents:
                self._audit(
                    connection,
                    event_type="commission_amount_updated",
                    actor_id=actor_id,
                    receipt_id=None,
                    period_id=row["period_id"],
                    details={
                        "commission_id": commission_id,
                        "discord_id": row["discord_id"],
                        "from_amount_cents": row["amount_due_cents"],
                        "to_amount_cents": amount_due_cents,
                    },
                    created_at=now,
                )

    def delete_commission_payment(self, commission_id: int, *, actor_id: str) -> None:
        now = datetime.now().astimezone().isoformat()
        with self._transaction() as connection:
            row = connection.execute(
                "SELECT * FROM commission_payments WHERE id = ?", (commission_id,)
            ).fetchone()
            if row is None:
                raise ValueError("Commission due not found")
            connection.execute("DELETE FROM commission_payments WHERE id = ?", (commission_id,))
            self._audit(
                connection,
                event_type="commission_deleted",
                actor_id=actor_id,
                receipt_id=None,
                period_id=row["period_id"],
                details={
                    "commission_id": commission_id,
                    "discord_id": row["discord_id"],
                    "amount_due_cents": row["amount_due_cents"],
                },
                created_at=now,
            )

    def create_employee_record(
        self,
        *,
        character_name: str,
        character_id: str,
        phone_number: str = "",
        rockstar_license: str = "",
        discord_id: str = "",
        date_joined: str,
        actor_id: str,
    ) -> int:
        character_name = proper_name(character_name)
        character_id = character_id.strip()
        if not character_name:
            raise ValueError("Character name is required")
        if not character_id:
            raise ValueError("Character ID is required")
        now = datetime.now().astimezone().isoformat()
        with self._transaction() as connection:
            cursor = connection.execute(
                """
                INSERT INTO employee_records (
                    character_name, character_id, phone_number, rockstar_license,
                    discord_id, status, date_joined, noc_cleared,
                    created_by, created_at, updated_at
                ) VALUES (?, ?, ?, ?, ?, 'Active', ?, 0, ?, ?, ?)
                """,
                (
                    character_name,
                    character_id,
                    phone_number.strip(),
                    rockstar_license.strip(),
                    discord_id.strip(),
                    date_joined,
                    actor_id,
                    now,
                    now,
                ),
            )
            record_id = int(cursor.lastrowid)
            self._audit(
                connection,
                event_type="employee_record_created",
                actor_id=actor_id,
                receipt_id=None,
                period_id=None,
                details={
                    "employee_record_id": record_id,
                    "character_name": character_name,
                    "character_id": character_id,
                },
                created_at=now,
            )
            return record_id

    def fill_missing_employee_details(
        self, records: list[dict[str, str]], *, actor_id: str
    ) -> dict[str, list[str]]:
        """Fill blank phone/license/Discord fields from pasted records.

        Matched on Character ID, and only when the character name agrees too --
        a CID typo would otherwise write someone's license onto the wrong
        person. Never overwrites a field that already has a value. Returns
        labels under "updated", "unchanged", "not_found", and "name_mismatch"
        for the caller to report.
        """
        fillable = ("phone_number", "rockstar_license", "discord_id")
        result: dict[str, list[str]] = {
            "updated": [],
            "unchanged": [],
            "not_found": [],
            "name_mismatch": [],
        }
        now = datetime.now().astimezone().isoformat()
        with self._transaction() as connection:
            for record in records:
                name = record.get("character_name", "").strip()
                cid = record.get("character_id", "").strip()
                label = f"{name or '?'} (CID {cid or '?'})"
                rows = (
                    connection.execute(
                        "SELECT * FROM employee_records WHERE TRIM(character_id) = ?", (cid,)
                    ).fetchall()
                    if cid
                    else []
                )
                if not rows:
                    result["not_found"].append(label)
                    continue
                matching = [
                    row for row in rows if row["character_name"].strip().lower() == name.lower()
                ]
                if not matching:
                    result["name_mismatch"].append(
                        f"{label}, on record as {rows[0]['character_name']}"
                    )
                    continue
                any_filled = False
                for row in matching:
                    filled = {
                        field: record[field].strip()
                        for field in fillable
                        if record.get(field, "").strip() and not (row[field] or "").strip()
                    }
                    if not filled:
                        continue
                    any_filled = True
                    assignments = ", ".join(f"{field} = ?" for field in filled)
                    connection.execute(
                        f"UPDATE employee_records SET {assignments}, updated_by = ?, "
                        "updated_at = ? WHERE id = ?",
                        (*filled.values(), actor_id, now, row["id"]),
                    )
                    self._audit(
                        connection,
                        event_type="employee_record_details_filled",
                        actor_id=actor_id,
                        receipt_id=None,
                        period_id=None,
                        details={
                            "employee_record_id": row["id"],
                            "character_name": row["character_name"],
                            "character_id": row["character_id"],
                            "filled": filled,
                        },
                        created_at=now,
                    )
                result["updated" if any_filled else "unchanged"].append(label)
        return result

    def list_employee_records(
        self, *, search: str | None = None, status: str | None = None
    ) -> list[sqlite3.Row]:
        clauses: list[str] = []
        params: list[str] = []
        if search:
            like = f"%{search.strip()}%"
            clauses.append(
                "(character_name LIKE ? OR character_id LIKE ? OR discord_id LIKE ? "
                "OR phone_number LIKE ?)"
            )
            params.extend([like, like, like, like])
        if status:
            clauses.append("status = ?")
            params.append(status)
        where = f"WHERE {' AND '.join(clauses)}" if clauses else ""
        rows = self._connection.execute(
            f"SELECT * FROM employee_records {where}", params
        ).fetchall()
        # Status order first (see `_employee_record_status_rank`), then
        # Employee Records' own leadership hierarchy (not the same ordering
        # as `profile_role_rank` -- see `position_display_rank`),
        # then alphabetical within a tier.
        return sorted(
            rows,
            key=lambda row: (
                _employee_record_status_rank(row["status"]),
                position_display_rank(row["position"] or ""),
                row["character_name"].lower(),
            ),
        )

    def count_employee_records(self, *, status: str | None = None) -> int:
        if status:
            row = self._connection.execute(
                "SELECT COUNT(*) AS n FROM employee_records WHERE status = ?", (status,)
            ).fetchone()
        else:
            row = self._connection.execute("SELECT COUNT(*) AS n FROM employee_records").fetchone()
        return int(row["n"])

    def get_employee_record(self, record_id: int) -> sqlite3.Row | None:
        return self._connection.execute(
            "SELECT * FROM employee_records WHERE id = ?", (record_id,)
        ).fetchone()

    def find_employee_record_by_discord_id(self, discord_id: str) -> sqlite3.Row | None:
        """Most recent Employee Record for a Discord ID, if any.

        Used as a display-name fallback when a profile has been deleted but
        payout/audit history referencing that `discord_id` still exists --
        the HR roster isn't touched by `delete_profile`, so it may still
        have a readable name even after the profile itself is gone.
        """
        return self._connection.execute(
            "SELECT * FROM employee_records WHERE discord_id = ? ORDER BY id DESC LIMIT 1",
            (discord_id,),
        ).fetchone()

    def update_employee_record(
        self,
        record_id: int,
        *,
        status: str,
        position: str,
        reason: str,
        date_joined: str,
        date_left: str,
        noc_status: str,
        actor_id: str,
    ) -> None:
        if status not in EMPLOYEE_STATUSES:
            raise ValueError(f"Unknown status: {status!r}")
        position = position.strip()
        if position not in PROFILE_ROLES:
            raise ValueError(f"Unknown position: {position!r}")
        if noc_status not in NOC_STATUSES:
            raise ValueError(f"Unknown NOC status: {noc_status!r}")
        now = datetime.now().astimezone().isoformat()
        with self._transaction() as connection:
            previous = connection.execute(
                "SELECT * FROM employee_records WHERE id = ?", (record_id,)
            ).fetchone()
            if previous is None:
                raise ValueError("Employee record not found")
            connection.execute(
                """
                UPDATE employee_records
                SET status = ?, position = ?, reason = ?, date_joined = ?, date_left = ?,
                    noc_status = ?, noc_cleared = ?, updated_by = ?, updated_at = ?
                WHERE id = ?
                """,
                (
                    status,
                    position,
                    reason.strip(),
                    date_joined.strip() or None,
                    date_left.strip() or None,
                    noc_status,
                    1 if noc_status == "Cleared" else 0,
                    actor_id,
                    now,
                    record_id,
                ),
            )
            if previous["position"] != position:
                self._sync_profile_role(connection, previous, position, actor_id, now)
            if previous["status"] != status:
                self._audit(
                    connection,
                    event_type="employee_record_status_changed",
                    actor_id=actor_id,
                    receipt_id=None,
                    period_id=None,
                    details={
                        "employee_record_id": record_id,
                        "character_name": previous["character_name"],
                        "from_status": previous["status"],
                        "to_status": status,
                    },
                    created_at=now,
                )

    def _profile_record(
        self, connection: sqlite3.Connection, discord_id: str, cid: str
    ) -> sqlite3.Row | None:
        """The active employee record behind a login profile: Discord ID, else CID."""
        return connection.execute(
            """
            SELECT * FROM employee_records
            WHERE status = 'Active'
              AND (discord_id = ? OR (TRIM(?) <> '' AND TRIM(character_id) = TRIM(?)))
            ORDER BY (discord_id = ?) DESC LIMIT 1
            """,
            (discord_id, cid, cid, discord_id),
        ).fetchone()

    def _sync_record_position(
        self,
        connection: sqlite3.Connection,
        discord_id: str,
        role: str,
        actor_id: str,
        now: str,
    ) -> None:
        """Carry a role set on the Staff page over to the profile's employee
        record, so the two never drift. Management roles are left alone."""
        manager = profile_role_rank("Manager")
        profile = connection.execute(
            "SELECT cid FROM profiles WHERE discord_id = ?", (discord_id,)
        ).fetchone()
        if profile is None or profile_role_rank(role) >= manager:
            return
        record = self._profile_record(connection, discord_id, profile["cid"])
        if (
            record is None
            or record["position"] == role
            or profile_role_rank(record["position"]) >= manager
        ):
            return
        connection.execute(
            "UPDATE employee_records SET position = ?, updated_by = ?, updated_at = ? WHERE id = ?",
            (role, actor_id, now, record["id"]),
        )

    def _record_profile(self, connection: sqlite3.Connection, record) -> sqlite3.Row | None:
        """The login profile behind an employee record: Discord ID, else CID."""
        return connection.execute(
            """
            SELECT discord_id, role FROM profiles
            WHERE (? <> '' AND discord_id = ?)
               OR (TRIM(?) <> '' AND TRIM(cid) = TRIM(?))
            ORDER BY (discord_id = ?) DESC LIMIT 1
            """,
            (
                record["discord_id"] or "",
                record["discord_id"] or "",
                record["character_id"] or "",
                record["character_id"] or "",
                record["discord_id"] or "",
            ),
        ).fetchone()

    def _sync_profile_role(
        self,
        connection: sqlite3.Connection,
        record,
        position: str,
        actor_id: str,
        now: str,
    ) -> bool:
        """Carry a record's position over to its profile's role, which is what
        the commission panel and permissions read. Management roles (Manager and
        up) are only ever set by hand, in either direction, so they are left
        alone. Returns whether the profile changed."""
        profile = self._record_profile(connection, record)
        manager = profile_role_rank("Manager")
        if (
            profile is None
            or profile["role"] == position
            or profile_role_rank(profile["role"]) >= manager
            or profile_role_rank(position) >= manager
        ):
            return False
        connection.execute(
            "UPDATE profiles SET role = ?, updated_at = ? WHERE discord_id = ?",
            (position, now, profile["discord_id"]),
        )
        self._audit(
            connection,
            event_type="profile_role_changed",
            actor_id=actor_id,
            receipt_id=None,
            period_id=None,
            details={
                "discord_id": profile["discord_id"],
                "from_role": profile["role"],
                "to_role": position,
                "source": "employee_record",
            },
            created_at=now,
        )
        return True

    def role_mismatches(self) -> list[dict[str, str]]:
        """Active records whose position differs from their profile's role."""
        found = []
        for record in self.list_employee_records(status="Active"):
            if not record["position"]:
                continue
            profile = self._record_profile(self._connection, record)
            if (
                profile is not None
                and profile["role"] != record["position"]
                and profile_role_rank(profile["role"]) < profile_role_rank("Manager")
                and profile_role_rank(record["position"]) < profile_role_rank("Manager")
            ):
                found.append(
                    {
                        "name": record["character_name"],
                        "from_role": profile["role"],
                        "to_role": record["position"],
                    }
                )
        return found

    def sync_profile_roles_from_records(self, *, actor_id: str) -> list[dict[str, str]]:
        """Backfill: set every mismatched profile's role to its record's position."""
        now = datetime.now().astimezone().isoformat()
        changed = self.role_mismatches()
        with self._transaction() as connection:
            for record in self.list_employee_records(status="Active"):
                if record["position"]:
                    self._sync_profile_role(connection, record, record["position"], actor_id, now)
        return changed

    def delete_employee_record(self, record_id: int, *, actor_id: str) -> None:
        now = datetime.now().astimezone().isoformat()
        with self._transaction() as connection:
            row = connection.execute(
                "SELECT * FROM employee_records WHERE id = ?", (record_id,)
            ).fetchone()
            if row is None:
                raise ValueError("Employee record not found")
            connection.execute(
                "DELETE FROM employee_events WHERE employee_record_id = ?", (record_id,)
            )
            connection.execute("DELETE FROM employee_records WHERE id = ?", (record_id,))
            self._audit(
                connection,
                event_type="employee_record_deleted",
                actor_id=actor_id,
                receipt_id=None,
                period_id=None,
                details={
                    "employee_record_id": record_id,
                    "character_name": row["character_name"],
                    "character_id": row["character_id"],
                },
                created_at=now,
            )

    def add_employee_event(
        self,
        record_id: int,
        *,
        event_type: str,
        event_date: str,
        reason: str = "",
        to_position: str = "",
        leave_status: str = "Left",
        actor_id: str,
        record_only: bool = False,
        from_position: str | None = None,
    ) -> int:
        """Log a dated event on an employee's history.

        Left marks the record as gone (`leave_status` says how: Left, Resigned,
        Fired or Terminated), stamps its leave date and puts the NOC back to
        Pending; Rejoined makes them Active again and clears the leave date.

        Promoted/Demoted record the old and new position and move the record's
        current `position` to match. A strike needs a reason, and nobody goes
        past `MAX_STRIKES`.

        Rejoined with a position reinstates them in that role. `record_only`
        just logs the event on the timeline (for back-filling something that
        already happened) without touching the record's status or position;
        `from_position` then names the rank they moved from, since the record
        already shows the new one.
        """
        if event_type not in EMPLOYEE_EVENT_TYPES:
            raise ValueError(f"Unknown event type: {event_type!r}")
        try:
            datetime.strptime(event_date, "%Y-%m-%d")
        except ValueError:
            raise ValueError("Event date must be a valid date") from None
        reason = reason.strip()
        to_position = to_position.strip()
        if event_type in ("Strike", "Warning") and not reason:
            raise ValueError(f"A {event_type.lower()} needs a reason")
        if event_type == "Left" and leave_status not in EMPLOYEE_STATUSES[1:]:
            raise ValueError("Choose how they left")
        moves = event_type in ("Promoted", "Demoted") or (
            event_type == "Rejoined" and bool(to_position)
        )
        if moves and (not to_position or to_position not in PROFILE_ROLES):
            raise ValueError("Choose the position they moved to")
        now = datetime.now().astimezone().isoformat()
        with self._transaction() as connection:
            record = connection.execute(
                "SELECT * FROM employee_records WHERE id = ?", (record_id,)
            ).fetchone()
            if record is None:
                raise ValueError("Employee record not found")
            if from_position is None:
                from_position = record["position"] or ""
            if not record_only and event_type == "Left" and record["status"] != "Active":
                raise ValueError("They have already left")
            if not record_only and event_type == "Rejoined" and record["status"] == "Active":
                raise ValueError("They are already active")
            if record_only:
                pass
            elif event_type == "Left":
                connection.execute(
                    "UPDATE employee_records SET status = ?, date_left = ?, "
                    "noc_status = 'Pending', noc_cleared = 0, updated_by = ?, updated_at = ? "
                    "WHERE id = ?",
                    (leave_status, event_date, actor_id, now, record_id),
                )
            elif event_type == "Rejoined":
                connection.execute(
                    "UPDATE employee_records SET status = 'Active', date_left = NULL, "
                    "noc_status = 'Pending', noc_cleared = 0, updated_by = ?, updated_at = ? "
                    "WHERE id = ?",
                    (actor_id, now, record_id),
                )
            if (
                event_type == "Strike"
                and self._strike_count(connection, record_id, today=event_date) >= MAX_STRIKES
            ):
                raise ValueError(f"Already at {MAX_STRIKES} strikes")
            if moves and not record_only:
                connection.execute(
                    "UPDATE employee_records SET position = ?, updated_by = ?, updated_at = ? "
                    "WHERE id = ?",
                    (to_position, actor_id, now, record_id),
                )
                self._sync_profile_role(connection, record, to_position, actor_id, now)
            cursor = connection.execute(
                """
                INSERT INTO employee_events (
                    employee_record_id, event_type, event_date, from_position,
                    to_position, reason, created_by, created_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    record_id,
                    event_type,
                    event_date,
                    from_position if moves else None,
                    to_position if moves else None,
                    reason or None,
                    actor_id,
                    now,
                ),
            )
            event_id = int(cursor.lastrowid)
            self._audit(
                connection,
                event_type="employee_event_added",
                actor_id=actor_id,
                receipt_id=None,
                period_id=None,
                details={
                    "employee_event_id": event_id,
                    "employee_record_id": record_id,
                    "character_name": record["character_name"],
                    "type": event_type,
                    "event_date": event_date,
                    "reason": reason,
                    "from_position": from_position if moves else "",
                    "to_position": to_position if moves else "",
                    "leave_status": leave_status if event_type == "Left" else "",
                },
                created_at=now,
            )
            return event_id

    def delete_employee_event(self, event_id: int, *, actor_id: str) -> None:
        now = datetime.now().astimezone().isoformat()
        with self._transaction() as connection:
            row = connection.execute(
                "SELECT * FROM employee_events WHERE id = ?", (event_id,)
            ).fetchone()
            if row is None:
                raise ValueError("Event not found")
            doomed = [event_id]
            if row["event_type"] in ("LOA Start", "LOA End"):
                # An LOA is one pair on the site, so removing either half removes both.
                events = [
                    e
                    for e in self.list_employee_events(row["employee_record_id"])
                    if e["event_type"] in ("LOA Start", "LOA End")
                ]
                for start, end in self.loa_pairs(events):
                    if event_id in (start["id"], end["id"] if end else None):
                        doomed = [start["id"], *([end["id"]] if end else [])]
            for gone in doomed:
                connection.execute("DELETE FROM employee_events WHERE id = ?", (gone,))
            self._audit(
                connection,
                event_type="employee_event_deleted",
                actor_id=actor_id,
                receipt_id=None,
                period_id=None,
                details={
                    "employee_event_id": event_id,
                    "employee_record_id": row["employee_record_id"],
                    "type": row["event_type"],
                    "event_date": row["event_date"],
                    "reason": row["reason"] or "",
                },
                created_at=now,
            )

    def list_employee_events(self, record_id: int | None = None) -> list[sqlite3.Row]:
        """Events oldest-first, each with its person's name and CID attached."""
        where = "WHERE employee_events.employee_record_id = ?" if record_id is not None else ""
        params = (record_id,) if record_id is not None else ()
        return self._connection.execute(
            f"""
            SELECT employee_events.*, employee_records.character_name,
                   employee_records.character_id
            FROM employee_events
            JOIN employee_records ON employee_records.id = employee_events.employee_record_id
            {where}
            ORDER BY employee_events.event_date, employee_events.id
            """,
            params,
        ).fetchall()

    def add_employee_leave(
        self, record_id: int, *, start_date: str, end_date: str, reason: str, actor_id: str
    ) -> None:
        """Log a leave of absence as a dated LOA Start / LOA End pair.

        The reason rides on the start event (the site shows it; the sheets
        only get the dates). While today falls inside the window the person
        counts as being on LOA -- see `on_leave_record_ids`.
        """
        reason = reason.strip()
        for day in (start_date, end_date):
            try:
                datetime.strptime(day, "%Y-%m-%d")
            except ValueError:
                raise ValueError("LOA start and end must be valid dates") from None
        if end_date < start_date:
            raise ValueError("LOA can't end before it starts")
        if not reason:
            raise ValueError("An LOA needs a reason")
        record = self.get_employee_record(record_id)
        if record is None:
            raise ValueError("Employee record not found")
        if record["status"] != "Active":
            raise ValueError("Only active staff can go on LOA")
        # Windows must not overlap (even by a day): the events are paired in
        # date order, so interleaved windows would leave one open-ended.
        existing = [
            e
            for e in self.list_employee_events(record_id)
            if e["event_type"] in ("LOA Start", "LOA End")
        ]
        for old_start, old_end in self.loa_pairs(existing):
            old_last = old_end["event_date"] if old_end else "9999-12-31"
            if start_date <= old_last and old_start["event_date"] <= end_date:
                raise ValueError("That overlaps an LOA already logged for them")
        for kind, day, why in (("LOA Start", start_date, reason), ("LOA End", end_date, "")):
            self.add_employee_event(
                record_id, event_type=kind, event_date=day, reason=why, actor_id=actor_id
            )

    @staticmethod
    def loa_pairs(events: Iterable[sqlite3.Row]) -> list[tuple[sqlite3.Row, sqlite3.Row | None]]:
        """Pair each LOA Start with the LOA End after it (None while open-ended)."""
        pairs: list[tuple[sqlite3.Row, sqlite3.Row | None]] = []
        open_start: sqlite3.Row | None = None
        for event in events:
            if event["event_type"] == "LOA Start":
                if open_start is not None:
                    pairs.append((open_start, None))
                open_start = event
            elif event["event_type"] == "LOA End" and open_start is not None:
                pairs.append((open_start, event))
                open_start = None
        if open_start is not None:
            pairs.append((open_start, None))
        return pairs

    def _leave_windows(self) -> dict[int, list[tuple[str, str]]]:
        """employee_record_id -> [(first day, last day)]; last day "" if open-ended."""
        by_record: dict[int, list[sqlite3.Row]] = {}
        for event in self.list_employee_events():
            if event["event_type"] in ("LOA Start", "LOA End"):
                by_record.setdefault(event["employee_record_id"], []).append(event)
        return {
            record_id: [
                (start["event_date"], end["event_date"] if end else "")
                for start, end in self.loa_pairs(events)
            ]
            for record_id, events in by_record.items()
        }

    def on_leave_record_ids(self, today: str) -> set[int]:
        """Active staff whose LOA window covers `today` (YYYY-MM-DD)."""
        active = {r["id"] for r in self.list_employee_records(status="Active")}
        return {
            record_id
            for record_id, windows in self._leave_windows().items()
            if record_id in active and any(s <= today and (not e or today <= e) for s, e in windows)
        }

    def leave_days_by_discord_id(self, starts_on: str, ends_on: str) -> dict[str, int]:
        """Days of LOA falling inside a week (inclusive), keyed by Discord ID."""
        first = datetime.strptime(starts_on, "%Y-%m-%d").date()
        last = datetime.strptime(ends_on, "%Y-%m-%d").date()
        windows = self._leave_windows()
        days: dict[str, int] = {}
        for record in self.list_employee_records():
            discord_id = (record["discord_id"] or "").strip()
            if not discord_id or record["id"] not in windows:
                continue
            counted: set = set()
            for start, end in windows[record["id"]]:
                low = max(first, datetime.strptime(start, "%Y-%m-%d").date())
                high = min(last, datetime.strptime(end, "%Y-%m-%d").date()) if end else last
                counted.update(low + timedelta(days=n) for n in range((high - low).days + 1))
            if counted:
                days[discord_id] = days.get(discord_id, 0) + len(counted)
        return days

    def employee_overview(self, record_id: int) -> dict[str, object]:
        """Everything the timeline page summarises for one person.

        `stints` are the spells of employment: the first starts on the first
        Joined event (or the record's join date), each Rejoined opens a new
        one, and each Left closes the open one. `commission_items` are the
        weeks they were fined or had their commission waived, taken straight
        from the commission dues so the two pages can't disagree.
        """
        record = self.get_employee_record(record_id)
        if record is None:
            raise ValueError("Employee record not found")
        events = self.list_employee_events(record_id)
        stints: list[dict[str, str]] = []
        for event in events:
            kind, day = event["event_type"], event["event_date"]
            if kind in ("Joined", "Rejoined") and (not stints or stints[-1]["end"]):
                stints.append({"start": day, "end": "", "reason": ""})
            elif kind == "Left":
                if not stints:
                    stints.append({"start": record["date_joined"] or "", "end": "", "reason": ""})
                if not stints[-1]["end"]:
                    stints[-1]["end"] = day
                    stints[-1]["reason"] = event["reason"] or ""
        if not stints and record["date_joined"]:
            stints.append({"start": record["date_joined"], "end": "", "reason": ""})
        commission_items: list[sqlite3.Row] = []
        if (record["discord_id"] or "").strip():
            commission_items = self._connection.execute(
                """
                SELECT commission_payments.*, periods.starts_on, periods.ends_on
                FROM commission_payments
                JOIN periods ON periods.id = commission_payments.period_id
                WHERE commission_payments.discord_id = ?
                  AND (commission_payments.fine_cents > 0 OR commission_payments.waived = 1)
                ORDER BY periods.starts_on
                """,
                (record["discord_id"].strip(),),
            ).fetchall()
        return {
            "strikes": self._strike_count(self._connection, record_id),
            "warnings": sum(1 for e in events if e["event_type"] == "Warning"),
            "stints": stints,
            "times_joined": len(stints),
            "total_fined_cents": sum(int(i["fine_cents"]) for i in commission_items),
            "commission_items": commission_items,
        }

    def strike_count(self, record_id: int, *, today: str | None = None) -> int:
        return self._strike_count(self._connection, record_id, today=today)

    def strike_expiry(self, record_id: int, *, today: str | None = None) -> str:
        """The day the current run of strikes lapses, or "" with none active."""
        return self._strike_state(self._connection, record_id, today)[1]

    @staticmethod
    def strike_end(event_date: str) -> str:
        """The last day a strike issued on `event_date` stays on the record."""
        day = datetime.strptime(event_date, "%Y-%m-%d").date()
        return (day + timedelta(days=STRIKE_DAYS)).isoformat()

    @classmethod
    def _strike_count(
        cls, connection: sqlite3.Connection, record_id: int, *, today: str | None = None
    ) -> int:
        return cls._strike_state(connection, record_id, today)[0]

    @classmethod
    def _strike_state(
        cls, connection: sqlite3.Connection, record_id: int, today: str | None
    ) -> tuple[int, str]:
        """(active strikes, lapse date). Each strike lasts STRIKE_DAYS from its
        own date; one issued while the last is still running makes the next
        number and restarts the clock from its date. Once the clock runs out
        everything resets, so the next strike is number 1 again."""
        rows = connection.execute(
            """
            SELECT event_type, event_date FROM employee_events
            WHERE employee_record_id = ? AND event_type IN ('Strike', 'Strike Removed')
            ORDER BY event_date, id
            """,
            (record_id,),
        ).fetchall()
        level, lapse = 0, ""
        for row in rows:
            if row["event_type"] == "Strike":
                level = level + 1 if lapse and row["event_date"] < lapse else 1
                lapse = cls.strike_end(row["event_date"])
            else:
                level = max(0, level - 1)
        now = today or datetime.now().astimezone().date().isoformat()
        if not lapse or now >= lapse:
            return 0, ""
        return level, lapse if level else ""

    def create_form_submission(
        self,
        *,
        form_type: str,
        answers: list[dict[str, str]],
        files: list[dict[str, object]],
        submitted_at: str,
    ) -> tuple[int, bool]:
        """Store one Google Form response; returns (id, created).

        Apps Script retries a failed POST, so a response with the same form,
        submission time and email as one already stored comes back as that
        row (created=False) instead of a duplicate.
        """
        if form_type not in FORM_TYPES:
            raise ValueError(f"Unknown form type: {form_type!r}")
        fields = _form_fields(answers)
        now = datetime.now().astimezone().isoformat()
        with self._transaction() as connection:
            existing = connection.execute(
                """
                SELECT id FROM form_submissions
                WHERE form_type = ? AND submitted_at = ? AND COALESCE(email, '') = ?
                """,
                (form_type, submitted_at, fields["email"]),
            ).fetchone()
            if existing is not None:
                return int(existing["id"]), False
            # The same person submitting again while their earlier response is
            # still undecided replaces it (the newest wins) instead of piling up.
            earlier = (
                connection.execute(
                    """
                    SELECT id, submitted_at FROM form_submissions
                    WHERE form_type = ? AND character_id = ? AND status = 'New'
                    ORDER BY submitted_at DESC, id DESC LIMIT 1
                    """,
                    (form_type, fields["character_id"]),
                ).fetchone()
                if fields["character_id"]
                else None
            )
            if earlier is not None:
                if submitted_at <= earlier["submitted_at"]:
                    return int(earlier["id"]), False
                connection.execute(
                    """
                    UPDATE form_submissions
                    SET answers_json = ?, email = ?, discord_username = ?,
                        character_name = ?, phone_number = ?, submitted_at = ?,
                        received_at = ?
                    WHERE id = ?
                    """,
                    (
                        json.dumps(answers),
                        fields["email"],
                        fields["discord_username"],
                        fields["character_name"],
                        fields["phone_number"],
                        submitted_at,
                        now,
                        earlier["id"],
                    ),
                )
                connection.execute(
                    "DELETE FROM form_files WHERE submission_id = ?", (earlier["id"],)
                )
                self._insert_form_files(connection, int(earlier["id"]), files)
                return int(earlier["id"]), False
            cursor = connection.execute(
                """
                INSERT INTO form_submissions (
                    form_type, answers_json, email, discord_username, character_name,
                    character_id, phone_number, submitted_at, received_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    form_type,
                    json.dumps(answers),
                    fields["email"],
                    fields["discord_username"],
                    fields["character_name"],
                    fields["character_id"],
                    fields["phone_number"],
                    submitted_at,
                    now,
                ),
            )
            submission_id = int(cursor.lastrowid)
            self._insert_form_files(connection, submission_id, files)
            self._audit(
                connection,
                event_type="form_submission_received",
                actor_id=None,
                receipt_id=None,
                period_id=None,
                details={
                    "form_submission_id": submission_id,
                    "form_type": form_type,
                    "character_name": fields["character_name"],
                    "character_id": fields["character_id"],
                },
                created_at=now,
            )
            return submission_id, True

    @staticmethod
    def _insert_form_files(
        connection: sqlite3.Connection, submission_id: int, files: list[dict[str, object]]
    ) -> None:
        for file in files:
            connection.execute(
                """
                INSERT INTO form_files (submission_id, question, filename, mime_type, data)
                VALUES (?, ?, ?, ?, ?)
                """,
                (
                    submission_id,
                    str(file["question"]),
                    str(file["filename"]),
                    str(file["mime_type"]),
                    file["data"],
                ),
            )

    def remove_duplicate_form_submissions(self, form_type: str, *, actor_id: str) -> int:
        """Delete older undecided responses from someone who has a newer
        undecided one on the same form (matched by CID); returns how many."""
        now = datetime.now().astimezone().isoformat()
        with self._transaction() as connection:
            rows = connection.execute(
                """
                SELECT id, character_id, character_name FROM form_submissions
                WHERE form_type = ? AND status = 'New' AND character_id != ''
                ORDER BY submitted_at DESC, id DESC
                """,
                (form_type,),
            ).fetchall()
            seen: set[str] = set()
            removed = 0
            for row in rows:
                if row["character_id"] not in seen:
                    seen.add(row["character_id"])
                    continue
                connection.execute("DELETE FROM form_submissions WHERE id = ?", (row["id"],))
                removed += 1
                self._audit(
                    connection,
                    event_type="form_submission_duplicate_removed",
                    actor_id=actor_id,
                    receipt_id=None,
                    period_id=None,
                    details={
                        "form_submission_id": row["id"],
                        "form_type": form_type,
                        "character_name": row["character_name"],
                        "character_id": row["character_id"],
                    },
                    created_at=now,
                )
            return removed

    def list_form_submissions(
        self, form_type: str, *, status: str | None = None, search: str | None = None
    ) -> list[sqlite3.Row]:
        clauses = ["form_type = ?"]
        params: list[str] = [form_type]
        if status:
            clauses.append("status = ?")
            params.append(status)
        if search:
            like = f"%{search.strip()}%"
            clauses.append(
                "(character_name LIKE ? OR character_id LIKE ? OR discord_username LIKE ? "
                "OR email LIKE ?)"
            )
            params.extend([like, like, like, like])
        return self._connection.execute(
            f"SELECT * FROM form_submissions WHERE {' AND '.join(clauses)} "
            "ORDER BY (status = 'New') DESC, submitted_at DESC, id DESC",
            params,
        ).fetchall()

    def count_new_form_submissions(self) -> dict[str, int]:
        rows = self._connection.execute(
            "SELECT form_type, COUNT(*) AS n FROM form_submissions "
            "WHERE status = 'New' GROUP BY form_type"
        ).fetchall()
        return {row["form_type"]: int(row["n"]) for row in rows}

    def get_form_submission(self, submission_id: int) -> sqlite3.Row | None:
        return self._connection.execute(
            "SELECT * FROM form_submissions WHERE id = ?", (submission_id,)
        ).fetchone()

    def list_form_files(self, submission_id: int) -> list[sqlite3.Row]:
        return self._connection.execute(
            "SELECT id, question, filename, mime_type FROM form_files "
            "WHERE submission_id = ? ORDER BY id",
            (submission_id,),
        ).fetchall()

    def get_form_file(self, file_id: int) -> sqlite3.Row | None:
        return self._connection.execute(
            "SELECT * FROM form_files WHERE id = ?", (file_id,)
        ).fetchone()

    def decide_form_submission(
        self, submission_id: int, *, status: str, note: str, actor_id: str
    ) -> None:
        """Accept or reject a New submission; a decided one can't be re-decided."""
        if status not in ("Accepted", "Rejected"):
            raise ValueError(f"Unknown decision: {status!r}")
        now = datetime.now().astimezone().isoformat()
        with self._transaction() as connection:
            row = connection.execute(
                "SELECT * FROM form_submissions WHERE id = ?", (submission_id,)
            ).fetchone()
            if row is None:
                raise ValueError("Submission not found")
            if row["status"] != "New":
                raise ValueError(f"Already {row['status'].lower()}")
            connection.execute(
                "UPDATE form_submissions SET status = ?, note = ?, decided_by = ?, "
                "decided_at = ? WHERE id = ?",
                (status, note.strip() or row["note"], actor_id, now, submission_id),
            )
            self._audit(
                connection,
                event_type=f"form_submission_{status.lower()}",
                actor_id=actor_id,
                receipt_id=None,
                period_id=None,
                details={
                    "form_submission_id": submission_id,
                    "form_type": row["form_type"],
                    "character_name": row["character_name"],
                    "character_id": row["character_id"],
                },
                created_at=now,
            )

    def record_form_dm(
        self, submission_id: int, *, status: str, detail: str, actor_id: str | None
    ) -> None:
        """Remember the outcome of DMing the applicant ('sent' or 'failed')."""
        now = datetime.now().astimezone().isoformat()
        with self._transaction() as connection:
            connection.execute(
                "UPDATE form_submissions SET dm_status = ?, dm_detail = ?, dm_at = ? "
                "WHERE id = ?",
                (status, detail, now, submission_id),
            )
            self._audit(
                connection,
                event_type=f"form_submission_dm_{status}",
                actor_id=actor_id,
                receipt_id=None,
                period_id=None,
                details={"form_submission_id": submission_id, "detail": detail},
                created_at=now,
            )

    def set_form_submission_note(self, submission_id: int, note: str, *, actor_id: str) -> None:
        now = datetime.now().astimezone().isoformat()
        with self._transaction() as connection:
            row = connection.execute(
                "SELECT id FROM form_submissions WHERE id = ?", (submission_id,)
            ).fetchone()
            if row is None:
                raise ValueError("Submission not found")
            connection.execute(
                "UPDATE form_submissions SET note = ? WHERE id = ?",
                (note.strip() or None, submission_id),
            )
            self._audit(
                connection,
                event_type="form_submission_noted",
                actor_id=actor_id,
                receipt_id=None,
                period_id=None,
                details={"form_submission_id": submission_id},
                created_at=now,
            )

    def record_noc_issued(
        self, submission_id: int, *, position: str, noc_date: str, actor_id: str
    ) -> None:
        """Record that a NOC was issued for an accepted resignation, and mark
        the matching roster record's NOC as Cleared (by CID, if it exists)."""
        now = datetime.now().astimezone().isoformat()
        with self._transaction() as connection:
            row = connection.execute(
                "SELECT * FROM form_submissions WHERE id = ?", (submission_id,)
            ).fetchone()
            if row is None or row["form_type"] != "resignation":
                raise ValueError("Resignation not found")
            if row["status"] != "Accepted":
                raise ValueError("Accept the resignation before issuing a NOC")
            connection.execute(
                "UPDATE form_submissions SET noc_issued_at = ?, noc_issued_by = ?, "
                "noc_position = ?, noc_date = ? WHERE id = ?",
                (now, actor_id, position.strip(), noc_date, submission_id),
            )
            connection.execute(
                "UPDATE employee_records SET noc_status = 'Cleared', noc_cleared = 1, "
                "updated_by = ?, updated_at = ? WHERE character_id = ? AND status != 'Active'",
                (actor_id, now, row["character_id"] or ""),
            )
            self._audit(
                connection,
                event_type="noc_issued",
                actor_id=actor_id,
                receipt_id=None,
                period_id=None,
                details={
                    "form_submission_id": submission_id,
                    "character_name": row["character_name"],
                    "character_id": row["character_id"],
                    "position": position.strip(),
                    "noc_date": noc_date,
                },
                created_at=now,
            )

    def find_employee_record_by_character_id(self, character_id: str) -> sqlite3.Row | None:
        return self._connection.execute(
            "SELECT * FROM employee_records WHERE character_id = ? ORDER BY id DESC LIMIT 1",
            (character_id.strip(),),
        ).fetchone()

    def create_pending_change(
        self,
        *,
        area: str,
        action: str,
        target_id: int | None,
        payload: dict[str, object],
        summary: str,
        requested_by: str,
    ) -> int:
        """Queue a Manager-initiated Commission/Tow Truck change for approval.

        The underlying row is left untouched -- `payload` is only applied
        once a Boss or the hardcoded Sarkaar admin approves it (see
        `resolve_pending_change`). Logged as its own audit event so the
        request itself is traceable even before anyone acts on it.
        """
        now = datetime.now().astimezone().isoformat()
        with self._transaction() as connection:
            cursor = connection.execute(
                """
                INSERT INTO pending_changes (
                    area, action, target_id, payload_json, summary,
                    requested_by, requested_at, status
                ) VALUES (?, ?, ?, ?, ?, ?, ?, 'pending')
                """,
                (
                    area,
                    action,
                    target_id,
                    json.dumps(payload, sort_keys=True),
                    summary,
                    requested_by,
                    now,
                ),
            )
            pending_id = int(cursor.lastrowid)
            self._audit(
                connection,
                event_type="change_requested",
                actor_id=requested_by,
                receipt_id=None,
                period_id=None,
                details={
                    "pending_change_id": pending_id,
                    "area": area,
                    "action": action,
                    "target_id": target_id,
                    "summary": summary,
                },
                created_at=now,
            )
            return pending_id

    def get_pending_change(self, pending_id: int) -> sqlite3.Row | None:
        return self._connection.execute(
            "SELECT * FROM pending_changes WHERE id = ?", (pending_id,)
        ).fetchone()

    def pending_change_for_target(self, area: str, target_id: int) -> sqlite3.Row | None:
        """The one open request for a specific row, if any.

        Used both to show the "waiting for approval" badge on that row and
        to stop a second, conflicting request from queuing on top of it.
        """
        return self._connection.execute(
            """
            SELECT * FROM pending_changes
            WHERE area = ? AND target_id = ? AND status = 'pending'
            ORDER BY id DESC LIMIT 1
            """,
            (area, target_id),
        ).fetchone()

    def list_pending_changes(self, area: str) -> list[sqlite3.Row]:
        """Every open request for an area, oldest first.

        Includes `action = 'create'` rows (`target_id IS NULL` -- there's no
        existing row yet to attach a badge to).
        """
        return self._connection.execute(
            "SELECT * FROM pending_changes WHERE area = ? AND status = 'pending' ORDER BY id",
            (area,),
        ).fetchall()

    def reopen_pending_change(self, pending_id: int, *, actor_id: str, reason: str) -> None:
        """Put an approved change back to pending after applying it failed."""
        now = datetime.now().astimezone().isoformat()
        with self._transaction() as connection:
            connection.execute(
                "UPDATE pending_changes SET status = 'pending', resolved_by = NULL, "
                "resolved_at = NULL WHERE id = ? AND status = 'approved'",
                (pending_id,),
            )
            self._audit(
                connection,
                event_type="change_approval_reverted",
                actor_id=actor_id,
                receipt_id=None,
                period_id=None,
                details={"pending_change_id": pending_id, "reason": reason},
                created_at=now,
            )

    def resolve_pending_change(self, pending_id: int, *, approved: bool, actor_id: str) -> None:
        """Mark a pending change approved or rejected.

        Only ever updates `pending_changes` itself -- it never performs the
        underlying mutation. The check-and-update runs in one transaction, so
        of two concurrent approvals only one gets through; callers approve
        first, then apply the change's `payload_json`, and call
        `reopen_pending_change` if that apply fails.
        """
        now = datetime.now().astimezone().isoformat()
        with self._transaction() as connection:
            row = connection.execute(
                "SELECT * FROM pending_changes WHERE id = ?", (pending_id,)
            ).fetchone()
            if row is None:
                raise ValueError("Pending change not found")
            if row["status"] != "pending":
                raise ValueError("This change has already been resolved")
            status = "approved" if approved else "rejected"
            connection.execute(
                "UPDATE pending_changes SET status = ?, resolved_by = ?, resolved_at = ? "
                "WHERE id = ?",
                (status, actor_id, now, pending_id),
            )
            self._audit(
                connection,
                event_type="change_approved" if approved else "change_rejected",
                actor_id=actor_id,
                receipt_id=None,
                period_id=None,
                details={
                    "pending_change_id": pending_id,
                    "area": row["area"],
                    "action": row["action"],
                    "target_id": row["target_id"],
                    "summary": row["summary"],
                    "requested_by": row["requested_by"],
                },
                created_at=now,
            )

    def list_audit_events(self, *, limit: int, offset: int = 0) -> list[sqlite3.Row]:
        return self._connection.execute(
            "SELECT * FROM audit_events ORDER BY id DESC LIMIT ? OFFSET ?",
            (limit, offset),
        ).fetchall()

    def count_audit_events(self) -> int:
        row = self._connection.execute("SELECT COUNT(*) AS total FROM audit_events").fetchone()
        assert row is not None
        return int(row["total"])

    @contextmanager
    def _transaction(self) -> Iterator[sqlite3.Connection]:
        """One write transaction on the shared connection.

        IMMEDIATE takes the write lock at BEGIN, so a transaction that reads
        and then writes (e.g. `record_payout`) waits on busy_timeout for
        another gunicorn worker instead of failing with SQLITE_BUSY when it
        upgrades from a now-stale read snapshot. The lock keeps two threads
        sharing this connection from nesting BEGINs.
        """
        with self._lock:
            self._connection.execute("BEGIN IMMEDIATE")
            try:
                yield self._connection
            except Exception:
                self._connection.rollback()
                raise
            else:
                self._connection.commit()

    @staticmethod
    def _audit(
        connection: sqlite3.Connection,
        *,
        event_type: str,
        actor_id: str | None,
        receipt_id: int | None,
        period_id: int | None,
        details: dict[str, object],
        created_at: str,
    ) -> None:
        connection.execute(
            """
            INSERT INTO audit_events (
                event_type, actor_id, receipt_id, period_id, details_json, created_at
            ) VALUES (?, ?, ?, ?, ?, ?)
            """,
            (
                event_type,
                actor_id,
                receipt_id,
                period_id,
                json.dumps(details, sort_keys=True),
                created_at,
            ),
        )


def _parsed_to_dict(parsed: ParsedReceipt) -> dict[str, object]:
    return {
        "reimbursement_percentage": (
            str(parsed.reimbursement_percentage)
            if parsed.reimbursement_percentage is not None
            else None
        ),
        "percentage_error": parsed.percentage_error,
        "repair_lines": [
            {
                "repair_type": line.repair_type.value,
                "severity": line.severity.value if line.severity is not None else None,
                "quantity": line.quantity,
                "customer_price_cents": line.customer_price_cents,
            }
            for line in parsed.repair_lines
        ],
    }


def _calculation_to_dict(calculation: CalculationResult) -> dict[str, object]:
    return {
        "status": calculation.status.value,
        "contribution_cents": calculation.contribution_cents,
        "reason": calculation.reason,
        "ruleset_version": calculation.ruleset_version,
        "line_calculations": [
            {
                "line_total_cents": line.line_total_cents,
                "explanation": line.explanation,
                "material_usage": [
                    {
                        "material": usage.material,
                        "units": usage.units,
                        "unit_price_cents": usage.unit_price_cents,
                        "total_cents": usage.total_cents,
                    }
                    for usage in line.material_usage
                ],
            }
            for line in calculation.line_calculations
        ],
    }