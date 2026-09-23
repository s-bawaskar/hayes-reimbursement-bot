"""Small transactional SQLite repository for auditable receipt processing."""

from __future__ import annotations

import hashlib
import json
import sqlite3
from collections.abc import Iterator
from contextlib import contextmanager
from datetime import datetime, timedelta
from pathlib import Path
from uuid import uuid4

from hayes_bot.calculation.engine import calculate_receipt
from hayes_bot.calculation.models import CalculationResult, ParsedReceipt
from hayes_bot.storage.migrations import run_migrations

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


# Employee Records' own sort order -- deliberately different from
# `profile_role_rank`'s Staff Management hierarchy (where Sarkaar outranks
# Boss): here Boss sorts first on its own, Sarkaar and Manager tie for
# second (each tuple below is a tie-group, broken only by name), and the
# remaining positions keep their usual seniority below that.
_EMPLOYEE_RECORD_POSITION_TIERS: tuple[tuple[str, ...], ...] = (
    ("Boss",),
    ("Sarkaar", "Manager"),
    ("Veteran Mechanic",),
    ("Expert Mechanic",),
    ("Lead Mechanic",),
    ("Mechanic",),
    ("Intern Mechanic",),
    ("",),
)


def _employee_record_position_rank(position: str) -> int:
    """Sort key for a position under Employee Records' own hierarchy above."""
    for tier_index, positions in enumerate(_EMPLOYEE_RECORD_POSITION_TIERS):
        if position in positions:
            return tier_index
    return len(_EMPLOYEE_RECORD_POSITION_TIERS)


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

# An employee_records row's status -- "Active" is everyone currently on
# staff; the rest are the distinct ways someone stops being on staff, kept
# separate (not merged into one "inactive" bucket) because the reason and
# record-keeping expectations differ for each.
EMPLOYEE_STATUSES: tuple[str, ...] = ("Active", "Left", "Resigned", "Fired", "Terminated")

# An employee_records row's NOC (No Objection Certificate) clearance state.
# Meaningless while someone is still Active (there's nothing to clear yet),
# so the web layer displays "--" for Active rows regardless of this value.
NOC_STATUSES: tuple[str, ...] = ("Pending", "On Hold", "Cleared")


class ReceiptStore:
    """Persistence boundary; callers provide already parsed and calculated data."""

    def __init__(self, path: str | Path) -> None:
        self.path = str(path)
        if self.path != ":memory:":
            Path(self.path).parent.mkdir(parents=True, exist_ok=True)
        # check_same_thread=False: the Discord bot only ever touches this from its
        # single asyncio event-loop thread, but Flask's dev server (and any real
        # WSGI server) dispatches requests across multiple threads while sharing
        # one ReceiptStore/connection built once at app startup. SQLite's default
        # build is thread-safe at the C level ("serialized" mode); Python's
        # check_same_thread is an extra guard on top of that, not a safety
        # requirement, and our own `_transaction()` already serializes writes
        # with explicit BEGIN/COMMIT/ROLLBACK.
        self._connection = sqlite3.connect(self.path, check_same_thread=False)
        self._connection.row_factory = sqlite3.Row
        self._connection.execute("PRAGMA foreign_keys = ON")
        self._connection.execute("PRAGMA journal_mode = WAL")
        self._connection.execute("PRAGMA busy_timeout = 5000")
        run_migrations(self._connection)

    def close(self) -> None:
        self._connection.close()

    def register_ticket(
        self,
        *,
        channel_id: str,
        guild_id: str,
        employee_name: str = "Unknown employee",
        cid: str,
        registered_by: str,
    ) -> None:
        employee_name = employee_name.strip()
        cid = cid.strip()
        if not employee_name:
            raise ValueError("Employee name is required")
        if not cid:
            raise ValueError("CID is required")
        now = datetime.now().astimezone().isoformat()
        with self._transaction() as connection:
            connection.execute(
                """
                INSERT INTO reimbursement_tickets (
                    channel_id, guild_id, employee_name, cid,
                    registered_by, registered_at, active
                ) VALUES (?, ?, ?, ?, ?, ?, 1)
                ON CONFLICT(channel_id) DO UPDATE SET
                    guild_id = excluded.guild_id,
                    employee_name = excluded.employee_name,
                    cid = excluded.cid,
                    registered_by = excluded.registered_by,
                    registered_at = excluded.registered_at,
                    active = 1
                """,
                (channel_id, guild_id, employee_name, cid, registered_by, now),
            )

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

    def create_ticket(
        self,
        *,
        employee_name: str,
        cid: str,
        created_by: str,
        guild_id: str,
    ) -> int:
        """Create a ticket independent of any Discord channel_id.

        This is additive alongside `register_ticket`/`reimbursement_tickets`, which
        the live Discord bot still uses -- it is not yet the bot's source of truth.
        `guild_id` is required (unlike the nullable column migration 5 added) so every
        ticket created from here on has a real guild to scope admin permission
        against; only pre-migration rows are left without one.
        """
        employee_name = employee_name.strip()
        cid = cid.strip()
        guild_id = guild_id.strip()
        if not employee_name:
            raise ValueError("Employee name is required")
        if not cid:
            raise ValueError("CID is required")
        if not guild_id:
            raise ValueError("Guild ID is required")
        now = datetime.now().astimezone().isoformat()
        with self._transaction() as connection:
            cursor = connection.execute(
                """
                INSERT INTO tickets (employee_name, cid, created_by, created_at, active, guild_id)
                VALUES (?, ?, ?, ?, 1, ?)
                """,
                (employee_name, cid, created_by, now, guild_id),
            )
            return int(cursor.lastrowid)

    def get_ticket(self, ticket_id: int) -> sqlite3.Row | None:
        return self._connection.execute(
            "SELECT * FROM tickets WHERE id = ?", (ticket_id,)
        ).fetchone()

    def list_tickets(self, *, active_only: bool = True) -> list[sqlite3.Row]:
        if active_only:
            return self._connection.execute(
                "SELECT * FROM tickets WHERE active = 1 ORDER BY id"
            ).fetchall()
        return self._connection.execute("SELECT * FROM tickets ORDER BY id").fetchall()

    def get_ticket_id_for_channel(self, channel_id: str) -> int | None:
        """Look up the migrated `tickets.id` for a legacy Discord channel_id, if any."""
        row = self._connection.execute(
            "SELECT ticket_id FROM ticket_channel_map WHERE channel_id = ?",
            (channel_id,),
        ).fetchone()
        return int(row["ticket_id"]) if row is not None else None

    def set_guild_settings(
        self,
        *,
        guild_id: str,
        admin_role_id: str,
        reminder_user_id: str | None,
        configured_by: str,
    ) -> None:
        now = datetime.now().astimezone().isoformat()
        with self._transaction() as connection:
            connection.execute(
                """
                INSERT INTO guild_settings (
                    guild_id, admin_role_id, reminder_user_id, configured_by, configured_at
                ) VALUES (?, ?, ?, ?, ?)
                ON CONFLICT(guild_id) DO UPDATE SET
                    admin_role_id = excluded.admin_role_id,
                    reminder_user_id = excluded.reminder_user_id,
                    configured_by = excluded.configured_by,
                    configured_at = excluded.configured_at
                """,
                (guild_id, admin_role_id, reminder_user_id, configured_by, now),
            )

    def get_guild_settings(self, guild_id: str) -> sqlite3.Row | None:
        return self._connection.execute(
            "SELECT * FROM guild_settings WHERE guild_id = ?",
            (guild_id,),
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
        ingame_name = ingame_name.strip()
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
        return self._connection.execute(
            f"SELECT * FROM profiles {where} ORDER BY created_at DESC", params
        ).fetchall()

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

    def has_receipt_history(self, discord_id: str) -> bool:
        row = self._connection.execute(
            "SELECT EXISTS(SELECT 1 FROM receipts WHERE author_id = ?) AS has_history",
            (discord_id,),
        ).fetchone()
        return bool(row["has_history"])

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
            "SELECT EXISTS(SELECT 1 FROM commission_payments WHERE discord_id = ? AND paid = 0) "
            "AS has_unpaid",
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

    def get_period(self, period_id: int) -> sqlite3.Row | None:
        return self._connection.execute(
            "SELECT * FROM periods WHERE id = ?", (period_id,)
        ).fetchone()

    def get_ticket_finalization(self, channel_id: str) -> sqlite3.Row | None:
        return self._connection.execute(
            "SELECT * FROM ticket_finalizations WHERE channel_id = ?",
            (channel_id,),
        ).fetchone()

    def finalize_ticket(self, channel_id: str, actor_id: str, *, paid: bool) -> int:
        """Finalize a ticket (channel) whenever it is ready, independent of the calendar week.

        Considers every receipt ever posted in the channel, not just the current period,
        since a ticket may stay open across a period boundary before it is paid out.
        Returns the finalized total in cents.
        """
        now = datetime.now().astimezone().isoformat()
        with self._transaction() as connection:
            finalization = self._get_or_create_ticket_finalization(connection, channel_id)
            if finalization["status"] != "OPEN":
                raise ValueError("This ticket has already been finalized")
            unresolved = connection.execute(
                """
                SELECT COUNT(*) AS count FROM receipts
                WHERE channel_id = ? AND status IN (
                    'approval_pending', 'review_required', 'duplicate_review',
                    'POST_FINALIZATION_REVIEW'
                )
                """,
                (channel_id,),
            ).fetchone()
            assert unresolved is not None
            if unresolved["count"]:
                raise ValueError("Resolve all receipt review items before finalization")
            total_cents = self.ticket_total_cents(channel_id)
            connection.execute(
                """
                UPDATE ticket_finalizations
                SET status = 'FINALIZED', paid = ?, total_cents = ?,
                    finalized_by = ?, finalized_at = ?
                WHERE channel_id = ?
                """,
                (int(paid), total_cents, actor_id, now, channel_id),
            )
            self._audit(
                connection,
                event_type="ticket_finalized",
                actor_id=actor_id,
                receipt_id=None,
                period_id=None,
                details={"channel_id": channel_id, "paid": paid, "total_cents": total_cents},
                created_at=now,
            )
            return total_cents

    def _get_or_create_ticket_finalization(
        self, connection: sqlite3.Connection, channel_id: str
    ) -> sqlite3.Row:
        connection.execute(
            "INSERT OR IGNORE INTO ticket_finalizations (channel_id) VALUES (?)",
            (channel_id,),
        )
        row = connection.execute(
            "SELECT * FROM ticket_finalizations WHERE channel_id = ?",
            (channel_id,),
        ).fetchone()
        assert row is not None
        return row

    def save_receipt(
        self,
        *,
        message_id: str,
        channel_id: str,
        author_id: str,
        message_created_at: str,
        content: str,
        period_id: int,
        parsed: ParsedReceipt,
        calculation: CalculationResult | None = None,
        actor_id: str | None = None,
    ) -> int:
        """Insert or replace the current message state and append one history version."""
        calculation = calculation or calculate_receipt(parsed)
        stored_status = calculation.status.value
        stored_contribution_cents = calculation.contribution_cents
        if calculation.status.value == "eligible":
            stored_status = "approval_pending"
            stored_contribution_cents = 0
        now = datetime.now().astimezone().isoformat()
        content_hash = hashlib.sha256(content.encode("utf-8")).hexdigest()
        parsed_json = json.dumps(_parsed_to_dict(parsed), sort_keys=True)
        calculation_json = json.dumps(_calculation_to_dict(calculation), sort_keys=True)
        event_type = "created"

        with self._transaction() as connection:
            period = connection.execute(
                "SELECT id FROM periods WHERE id = ?", (period_id,)
            ).fetchone()
            if period is None:
                raise ValueError(f"Unknown reimbursement period: {period_id}")
            finalization = self._get_or_create_ticket_finalization(connection, channel_id)
            existing = connection.execute(
                "SELECT id FROM receipts WHERE message_id = ?", (message_id,)
            ).fetchone()
            if finalization["status"] == "FINALIZED":
                if existing is None:
                    cursor = connection.execute(
                        """
                        INSERT INTO receipts (
                            message_id, channel_id, author_id, message_created_at,
                            current_content, content_hash, period_id, status,
                            contribution_cents, parsed_json, calculation_json,
                            created_at, updated_at
                        ) VALUES (?, ?, ?, ?, ?, ?, ?, 'POST_FINALIZATION_REVIEW', 0, ?, ?, ?, ?)
                        """,
                        (
                            message_id,
                            channel_id,
                            author_id,
                            message_created_at,
                            content,
                            content_hash,
                            period_id,
                            parsed_json,
                            calculation_json,
                            now,
                            now,
                        ),
                    )
                    receipt_id = int(cursor.lastrowid)
                else:
                    receipt_id = int(existing["id"])
                connection.execute(
                    """
                    INSERT INTO receipt_versions (
                        receipt_id, event_type, content, content_hash,
                        parsed_json, calculation_json, observed_at
                    ) VALUES (?, 'post_finalization_review', ?, ?, ?, ?, ?)
                    """,
                    (receipt_id, content, content_hash, parsed_json, calculation_json, now),
                )
                self._audit(
                    connection,
                    event_type="post_finalization_receipt",
                    actor_id=actor_id,
                    receipt_id=receipt_id,
                    period_id=period_id,
                    details={"message_id": message_id, "content_hash": content_hash},
                    created_at=now,
                )
                return receipt_id
            if existing is None:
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
                        message_created_at,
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
            else:
                receipt_id = int(existing["id"])
                event_type = "edited"
                connection.execute(
                    """
                    UPDATE receipts
                    SET channel_id = ?, author_id = ?, message_created_at = ?,
                        current_content = ?, content_hash = ?, period_id = ?,
                        status = ?, contribution_cents = ?, parsed_json = ?,
                        calculation_json = ?, deleted_at = NULL, updated_at = ?
                    WHERE id = ?
                    """,
                    (
                        channel_id,
                        author_id,
                        message_created_at,
                        content,
                        content_hash,
                        period_id,
                        stored_status,
                        stored_contribution_cents,
                        parsed_json,
                        calculation_json,
                        now,
                        receipt_id,
                    ),
                )

            connection.execute(
                """
                INSERT INTO receipt_versions (
                    receipt_id, event_type, content, content_hash,
                    parsed_json, calculation_json, observed_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    receipt_id,
                    event_type,
                    content,
                    content_hash,
                    parsed_json,
                    calculation_json,
                    now,
                ),
            )
            self._audit(
                connection,
                event_type=f"receipt_{event_type}",
                actor_id=actor_id,
                receipt_id=receipt_id,
                period_id=period_id,
                details={"message_id": message_id, "content_hash": content_hash},
                created_at=now,
            )
            return receipt_id

    def save_web_receipt(
        self,
        *,
        author_id: str,
        submitted_at: str,
        content: str,
        period_id: int,
        parsed: ParsedReceipt,
        calculation: CalculationResult | None = None,
        ticket_id: int | None = None,
    ) -> tuple[int, str, int]:
        """Store a receipt submitted through the website, linked to `author_id`.

        `ticket_id` is optional and legacy at this point -- receipts are now tied
        to the submitter's Discord account (and its `profiles` row) directly, not
        to a per-submission ticket the user picks or creates; `admin_dashboard`
        resolves a submitter's display identity via `profiles` first, falling
        back to `ticket_id`/`channel_id` only for older rows that predate profiles.

        There is no Discord message behind this, so `message_id` is a synthetic
        `web:<uuid>` value (still unique, still satisfies the existing NOT NULL
        UNIQUE constraint) and `channel_id` is a synthetic placeholder -- neither
        is a real Discord identifier, and neither is read by the Discord-era
        `channel_id`-keyed queries (`ticket_finalizations`, `unresolved_receipts`,
        etc.), which this method does not touch.

        Unlike `save_receipt`, a clean 100%-eligible result is approved
        immediately instead of left `approval_pending` for manual admin review --
        review-required and ineligible-percentage results still queue at $0,
        exactly like the Discord path. Returns (receipt_id, stored_status,
        stored_contribution_cents) so the caller can show the outcome without a
        second read.
        """
        calculation = calculation or calculate_receipt(parsed)
        stored_status = calculation.status.value
        stored_contribution_cents = calculation.contribution_cents
        if calculation.status.value == "eligible":
            stored_status = "approved"
        message_id = f"web:{uuid4().hex}"
        channel_id = f"web:ticket:{ticket_id}" if ticket_id is not None else f"web:{author_id}"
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
            if ticket_id is not None:
                ticket = connection.execute(
                    "SELECT id FROM tickets WHERE id = ?", (ticket_id,)
                ).fetchone()
                if ticket is None:
                    raise ValueError(f"Unknown ticket: {ticket_id}")
            cursor = connection.execute(
                """
                INSERT INTO receipts (
                    message_id, channel_id, author_id, message_created_at,
                    current_content, content_hash, period_id, status,
                    contribution_cents, parsed_json, calculation_json, ticket_id,
                    created_at, updated_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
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
                    ticket_id,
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
                    "ticket_id": ticket_id,
                    "status": stored_status,
                    "contribution_cents": stored_contribution_cents,
                },
                created_at=now,
            )
            return receipt_id, stored_status, stored_contribution_cents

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
        if since is not None:
            return self._connection.execute(
                """
                SELECT author_id, COALESCE(SUM(total_cents), 0) AS total_cents
                FROM payouts
                WHERE paid_at >= ?
                GROUP BY author_id
                ORDER BY total_cents DESC
                """,
                (since,),
            ).fetchall()
        return self._connection.execute(
            """
            SELECT author_id, COALESCE(SUM(total_cents), 0) AS total_cents
            FROM payouts
            GROUP BY author_id
            ORDER BY total_cents DESC
            """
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

    def undo_payout(self, payout_id: int, actor_id: str) -> None:
        """Reverse a payout: unmark its receipts as paid and delete the record.

        Deliberately narrow, as a misclick safety net rather than a general
        "edit history" feature: only the *most recent* payout for that
        submitter can be undone (an older one can't be pulled out from under
        later ones without the ordering getting confusing), and only within
        `UNDO_PAYOUT_WINDOW` of when it was recorded -- past that, the
        submitter may already be relying on it, and reversing it should be a
        manual adjustment with its own explanation, not a silent undo.
        """
        now_dt = datetime.now().astimezone()
        with self._transaction() as connection:
            payout = connection.execute(
                "SELECT * FROM payouts WHERE id = ?", (payout_id,)
            ).fetchone()
            if payout is None:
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

    def mark_deleted(self, message_id: str, actor_id: str | None = None) -> bool:
        now = datetime.now().astimezone().isoformat()
        with self._transaction() as connection:
            row = connection.execute(
                "SELECT id, period_id FROM receipts WHERE message_id = ?", (message_id,)
            ).fetchone()
            if row is None:
                return False
            connection.execute(
                """
                UPDATE receipts
                SET status = 'DELETED', contribution_cents = 0, deleted_at = ?, updated_at = ?
                WHERE id = ?
                """,
                (now, now, row["id"]),
            )
            self._audit(
                connection,
                event_type="receipt_deleted",
                actor_id=actor_id,
                receipt_id=row["id"],
                period_id=row["period_id"],
                details={"message_id": message_id},
                created_at=now,
            )
            return True

    def approve_receipt(self, message_id: str, actor_id: str) -> int:
        """Approve a calculated receipt and return its material contribution."""
        now = datetime.now().astimezone().isoformat()
        with self._transaction() as connection:
            row = connection.execute(
                """
                SELECT id, period_id, channel_id, status, calculation_json
                FROM receipts WHERE message_id = ?
                """,
                (message_id,),
            ).fetchone()
            if row is None:
                raise ValueError("Receipt message was not found")
            if row["status"] != "approval_pending":
                raise ValueError("Only an approval-pending receipt can be approved")
            finalization = connection.execute(
                "SELECT status FROM ticket_finalizations WHERE channel_id = ?",
                (row["channel_id"],),
            ).fetchone()
            if finalization is not None and finalization["status"] != "OPEN":
                raise ValueError("Only receipts in an open ticket can be approved")
            calculation = json.loads(row["calculation_json"])
            contribution_cents = int(calculation["contribution_cents"])
            connection.execute(
                """
                UPDATE receipts
                SET status = 'approved', contribution_cents = ?, updated_at = ?
                WHERE id = ?
                """,
                (contribution_cents, now, row["id"]),
            )
            self._audit(
                connection,
                event_type="receipt_approved",
                actor_id=actor_id,
                receipt_id=row["id"],
                period_id=row["period_id"],
                details={"message_id": message_id, "contribution_cents": contribution_cents},
                created_at=now,
            )
            return contribution_cents

    def reject_receipt(self, message_id: str, actor_id: str, reason: str) -> None:
        """Reject a receipt, or reverse one that was already approved.

        Both `approval_pending` (the original Discord admin-review case) and
        `approved` (an already-decided receipt, including one Phase 4a
        auto-approved -- the web dashboard's "undo" case) are valid starting
        states; any other status (already rejected, deleted, review-required,
        ineligible-percentage, post-finalization-review) is not, since none of
        those are currently contributing money to reverse. Also blocked if the
        receipt's own `payout_id` is set (the profile-based `payouts` flow --
        see `record_payout`) or, for the older Discord-era path, if its
        ticket has already been finalized (`ticket_finalizations`) -- either
        way, money that's already been handed out must not be silently
        un-counted from under a payout total that already included it. The
        receipt's own `channel_id`/`ticket_id` columns are used to find that
        ticket's finalization row (Discord-sourced receipts via `channel_id`,
        web-sourced ones via `ticket_id`).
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
            if row["status"] not in ("approval_pending", "approved"):
                raise ValueError(
                    "Only an approval-pending or approved receipt can be rejected"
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

    def get_receipt(self, message_id: str) -> sqlite3.Row | None:
        return self._connection.execute(
            "SELECT * FROM receipts WHERE message_id = ?", (message_id,)
        ).fetchone()

    def unresolved_receipts(self, guild_id: str) -> list[sqlite3.Row]:
        return self._connection.execute(
            """
            SELECT
                receipts.message_id,
                receipts.channel_id,
                receipts.status,
                receipts.period_id,
                periods.starts_on,
                periods.ends_on,
                reimbursement_tickets.employee_name,
                reimbursement_tickets.cid
            FROM receipts
            JOIN periods ON periods.id = receipts.period_id
            JOIN reimbursement_tickets
                ON reimbursement_tickets.channel_id = receipts.channel_id
            WHERE reimbursement_tickets.guild_id = ?
                AND receipts.status IN (
                    'approval_pending', 'review_required', 'duplicate_review',
                    'POST_FINALIZATION_REVIEW'
                )
            ORDER BY periods.starts_on, receipts.id
            """,
            (guild_id,),
        ).fetchall()

    def unresolved_guild_ids(self) -> set[str]:
        rows = self._connection.execute(
            """
            SELECT DISTINCT reimbursement_tickets.guild_id AS guild_id
            FROM receipts
            JOIN reimbursement_tickets
                ON reimbursement_tickets.channel_id = receipts.channel_id
            WHERE receipts.status IN (
                'approval_pending', 'review_required', 'duplicate_review',
                'POST_FINALIZATION_REVIEW'
            )
            """
        ).fetchall()
        return {str(row["guild_id"]) for row in rows}

    def reset_receipt_data(self, guild_id: str) -> None:
        """Delete this guild's receipt history while preserving Ticket King registrations.

        Scoped to the calling guild's channels only -- `periods` is left untouched since it
        only holds shared calendar week boundaries, not guild-specific data.
        """
        with self._transaction() as connection:
            channel_rows = connection.execute(
                "SELECT channel_id FROM reimbursement_tickets WHERE guild_id = ?",
                (guild_id,),
            ).fetchall()
            channel_ids = [str(row["channel_id"]) for row in channel_rows]
            if not channel_ids:
                return
            placeholders = ",".join("?" for _ in channel_ids)
            receipt_rows = connection.execute(
                f"SELECT id FROM receipts WHERE channel_id IN ({placeholders})",
                channel_ids,
            ).fetchall()
            receipt_ids = [int(row["id"]) for row in receipt_rows]
            if receipt_ids:
                receipt_placeholders = ",".join("?" for _ in receipt_ids)
                connection.execute(
                    f"DELETE FROM audit_events WHERE receipt_id IN ({receipt_placeholders})",
                    receipt_ids,
                )
                connection.execute(
                    f"DELETE FROM receipt_versions WHERE receipt_id IN ({receipt_placeholders})",
                    receipt_ids,
                )
            connection.execute(
                "DELETE FROM audit_events "
                f"WHERE receipt_id IS NULL "
                f"AND json_extract(details_json, '$.channel_id') IN ({placeholders})",
                channel_ids,
            )
            connection.execute(
                f"DELETE FROM receipts WHERE channel_id IN ({placeholders})", channel_ids
            )
            connection.execute(
                f"DELETE FROM ticket_finalizations WHERE channel_id IN ({placeholders})",
                channel_ids,
            )
            connection.execute(
                f"DELETE FROM ticket_adjustments WHERE channel_id IN ({placeholders})",
                channel_ids,
            )

    def period_total_cents(self, period_id: int) -> int:
        row = self._connection.execute(
            """
            SELECT COALESCE(SUM(contribution_cents), 0) AS total
            FROM receipts
            WHERE period_id = ? AND status = 'approved'
            """,
            (period_id,),
        ).fetchone()
        assert row is not None
        return int(row["total"])

    def period_receipt_count(self, period_id: int) -> int:
        row = self._connection.execute(
            "SELECT COUNT(*) AS count FROM receipts WHERE period_id = ?",
            (period_id,),
        ).fetchone()
        assert row is not None
        return int(row["count"])

    def ticket_total_cents(self, channel_id: str) -> int:
        row = self._connection.execute(
            """
            SELECT COALESCE(SUM(contribution_cents), 0) AS total
            FROM receipts
            WHERE channel_id = ? AND status = 'approved'
            """,
            (channel_id,),
        ).fetchone()
        assert row is not None
        return int(row["total"]) + self.ticket_adjustments_total_cents(channel_id)

    def ticket_receipt_count(self, channel_id: str) -> int:
        row = self._connection.execute(
            "SELECT COUNT(*) AS count FROM receipts WHERE channel_id = ?",
            (channel_id,),
        ).fetchone()
        assert row is not None
        return int(row["count"])

    def add_adjustment(
        self, channel_id: str, amount_cents: int, reason: str, actor_id: str
    ) -> int:
        """Manually add (positive) or subtract (negative) cents from a ticket's total."""
        reason = reason.strip()
        if not reason:
            raise ValueError("A reason is required for a manual adjustment")
        if amount_cents == 0:
            raise ValueError("Adjustment amount must not be zero")
        now = datetime.now().astimezone().isoformat()
        with self._transaction() as connection:
            finalization = connection.execute(
                "SELECT status FROM ticket_finalizations WHERE channel_id = ?",
                (channel_id,),
            ).fetchone()
            if finalization is not None and finalization["status"] != "OPEN":
                raise ValueError("Cannot adjust a finalized ticket")
            cursor = connection.execute(
                """
                INSERT INTO ticket_adjustments (
                    channel_id, amount_cents, reason, actor_id, created_at
                ) VALUES (?, ?, ?, ?, ?)
                """,
                (channel_id, amount_cents, reason, actor_id, now),
            )
            adjustment_id = int(cursor.lastrowid)
            self._audit(
                connection,
                event_type="ticket_adjusted",
                actor_id=actor_id,
                receipt_id=None,
                period_id=None,
                details={
                    "channel_id": channel_id,
                    "amount_cents": amount_cents,
                    "reason": reason,
                },
                created_at=now,
            )
            return adjustment_id

    def ticket_adjustments(self, channel_id: str) -> list[sqlite3.Row]:
        return self._connection.execute(
            "SELECT * FROM ticket_adjustments WHERE channel_id = ? ORDER BY id",
            (channel_id,),
        ).fetchall()

    def ticket_adjustments_total_cents(self, channel_id: str) -> int:
        row = self._connection.execute(
            "SELECT COALESCE(SUM(amount_cents), 0) AS total FROM ticket_adjustments "
            "WHERE channel_id = ?",
            (channel_id,),
        ).fetchone()
        assert row is not None
        return int(row["total"])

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
        with self._transaction() as connection:
            profiles = connection.execute(
                "SELECT discord_id, role FROM profiles WHERE status = 'approved'"
            ).fetchall()
            for profile in profiles:
                exempt = profile["role"] in COMMISSION_EXEMPT_ROLES
                connection.execute(
                    """
                    INSERT OR IGNORE INTO commission_payments (
                        period_id, discord_id, amount_due_cents, paid, paid_at,
                        marked_by, created_at, updated_at
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?)
                    """,
                    (
                        period_id,
                        profile["discord_id"],
                        0 if exempt else amount_due_cents,
                        1 if exempt else 0,
                        now if exempt else None,
                        "system" if exempt else None,
                        now,
                        now,
                    ),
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
            WHERE {where}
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
                0 if row["paid"] else 1,
                -profile_role_rank(row["role"]),
                row["ingame_name"].lower(),
            ),
        )

    def pending_commission_total_cents(self) -> int:
        """All-time sum of unpaid commission dues, across every period."""
        row = self._connection.execute(
            "SELECT COALESCE(SUM(amount_due_cents), 0) AS total FROM commission_payments "
            "WHERE paid = 0"
        ).fetchone()
        assert row is not None
        return int(row["total"])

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

    def set_commission_fine(self, commission_id: int, imposed: bool, *, actor_id: str) -> None:
        """Record an admin's fine decision for a late commission due.

        Doesn't check eligibility (unpaid + week ended) itself -- that's a UI
        nudge for when to surface the Impose/Waive buttons, not a hard rule
        this layer enforces, the same way `set_commission_paid` doesn't
        second-guess an admin marking something paid early.
        """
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
                SET fine_imposed = ?, fine_decided_by = ?, fine_decided_at = ?, updated_at = ?
                WHERE id = ?
                """,
                (1 if imposed else 0, actor_id, now, now, commission_id),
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
        character_name = character_name.strip()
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
        # as `profile_role_rank` -- see `_employee_record_position_rank`),
        # then alphabetical within a tier.
        return sorted(
            rows,
            key=lambda row: (
                _employee_record_status_rank(row["status"]),
                _employee_record_position_rank(row["position"] or ""),
                row["character_name"].lower(),
            ),
        )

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

    def delete_employee_record(self, record_id: int, *, actor_id: str) -> None:
        now = datetime.now().astimezone().isoformat()
        with self._transaction() as connection:
            row = connection.execute(
                "SELECT * FROM employee_records WHERE id = ?", (record_id,)
            ).fetchone()
            if row is None:
                raise ValueError("Employee record not found")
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

    def resolve_pending_change(self, pending_id: int, *, approved: bool, actor_id: str) -> None:
        """Mark a pending change approved or rejected.

        Only ever updates `pending_changes` itself -- it never performs the
        underlying mutation. Callers apply an approved change's
        `payload_json` first, through the same store methods a Boss/Sarkaar's
        own immediate edit would use, and only call this once that's
        succeeded (so a failed apply leaves the request pending rather than
        marked approved but never actually acted on).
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
        try:
            self._connection.execute("BEGIN")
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