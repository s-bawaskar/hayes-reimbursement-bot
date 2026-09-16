"""Small transactional SQLite repository for auditable receipt processing."""

from __future__ import annotations

import hashlib
import json
import sqlite3
from collections.abc import Iterator
from contextlib import contextmanager
from datetime import datetime
from pathlib import Path

from hayes_bot.calculation.engine import calculate_receipt
from hayes_bot.calculation.models import CalculationResult, ParsedReceipt

SCHEMA = """
PRAGMA foreign_keys = ON;
PRAGMA journal_mode = WAL;

CREATE TABLE IF NOT EXISTS periods (
    id INTEGER PRIMARY KEY,
    starts_on TEXT NOT NULL,
    ends_on TEXT NOT NULL,
    status TEXT NOT NULL DEFAULT 'OPEN',
    finalized_by TEXT,
    finalized_at TEXT,
    UNIQUE(starts_on, ends_on)
);

CREATE TABLE IF NOT EXISTS reimbursement_tickets (
    channel_id TEXT PRIMARY KEY,
    guild_id TEXT NOT NULL,
    employee_name TEXT NOT NULL,
    cid TEXT NOT NULL,
    registered_by TEXT NOT NULL,
    registered_at TEXT NOT NULL,
    active INTEGER NOT NULL DEFAULT 1
);

CREATE TABLE IF NOT EXISTS ticket_finalizations (
    channel_id TEXT PRIMARY KEY,
    status TEXT NOT NULL DEFAULT 'OPEN',
    paid INTEGER,
    total_cents INTEGER,
    finalized_by TEXT,
    finalized_at TEXT
);

CREATE TABLE IF NOT EXISTS ticket_adjustments (
    id INTEGER PRIMARY KEY,
    channel_id TEXT NOT NULL,
    amount_cents INTEGER NOT NULL,
    reason TEXT NOT NULL,
    actor_id TEXT NOT NULL,
    created_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS guild_settings (
    guild_id TEXT PRIMARY KEY,
    admin_role_id TEXT NOT NULL,
    reminder_user_id TEXT,
    configured_by TEXT NOT NULL,
    configured_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS receipts (
    id INTEGER PRIMARY KEY,
    message_id TEXT NOT NULL UNIQUE,
    channel_id TEXT NOT NULL,
    author_id TEXT NOT NULL,
    message_created_at TEXT NOT NULL,
    current_content TEXT NOT NULL,
    content_hash TEXT NOT NULL,
    period_id INTEGER NOT NULL REFERENCES periods(id),
    status TEXT NOT NULL,
    contribution_cents INTEGER NOT NULL DEFAULT 0,
    parsed_json TEXT NOT NULL,
    calculation_json TEXT NOT NULL,
    deleted_at TEXT,
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS receipt_versions (
    id INTEGER PRIMARY KEY,
    receipt_id INTEGER NOT NULL REFERENCES receipts(id),
    event_type TEXT NOT NULL,
    content TEXT NOT NULL,
    content_hash TEXT NOT NULL,
    parsed_json TEXT NOT NULL,
    calculation_json TEXT NOT NULL,
    observed_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS audit_events (
    id INTEGER PRIMARY KEY,
    event_type TEXT NOT NULL,
    actor_id TEXT,
    receipt_id INTEGER REFERENCES receipts(id),
    period_id INTEGER REFERENCES periods(id),
    details_json TEXT NOT NULL,
    created_at TEXT NOT NULL
);

CREATE INDEX IF NOT EXISTS idx_receipts_period ON receipts(period_id);
CREATE INDEX IF NOT EXISTS idx_receipts_channel ON receipts(channel_id);
CREATE INDEX IF NOT EXISTS idx_receipt_versions_receipt ON receipt_versions(receipt_id);
CREATE INDEX IF NOT EXISTS idx_audit_events_period ON audit_events(period_id);
CREATE INDEX IF NOT EXISTS idx_ticket_adjustments_channel ON ticket_adjustments(channel_id);
"""


class ReceiptStore:
    """Persistence boundary; callers provide already parsed and calculated data."""

    def __init__(self, path: str | Path) -> None:
        self.path = str(path)
        if self.path != ":memory:":
            Path(self.path).parent.mkdir(parents=True, exist_ok=True)
        self._connection = sqlite3.connect(self.path)
        self._connection.row_factory = sqlite3.Row
        self._connection.execute("PRAGMA foreign_keys = ON")
        self._connection.execute("PRAGMA busy_timeout = 5000")
        self._connection.executescript(SCHEMA)
        self._connection.commit()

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
        now = datetime.now().astimezone().isoformat()
        reason = reason.strip()
        if not reason:
            raise ValueError("A rejection reason is required")
        with self._transaction() as connection:
            row = connection.execute(
                "SELECT id, period_id, status FROM receipts WHERE message_id = ?",
                (message_id,),
            ).fetchone()
            if row is None:
                raise ValueError("Receipt message was not found")
            if row["status"] != "approval_pending":
                raise ValueError("Only an approval-pending receipt can be rejected")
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