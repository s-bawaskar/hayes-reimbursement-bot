"""Numbered schema migrations, tracked in `schema_migrations` and applied in order.

Each migration runs inside its own transaction together with the row that records
it as applied, so a failure leaves `schema_migrations` untouched and the migration
can be retried; a migration already recorded there is never re-run. `run_migrations`
assumes `connection.row_factory` is `sqlite3.Row`, matching `ReceiptStore.__init__`.
"""

from __future__ import annotations

import sqlite3
from collections.abc import Callable
from dataclasses import dataclass
from datetime import datetime

from hayes_bot.names import proper_name

_BASELINE_SCHEMA = """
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

_TICKET_DECOUPLING_SCHEMA = """
CREATE TABLE IF NOT EXISTS tickets (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    employee_name TEXT NOT NULL,
    cid TEXT NOT NULL,
    created_by TEXT NOT NULL,
    created_at TEXT NOT NULL,
    active INTEGER NOT NULL DEFAULT 1
);

CREATE TABLE IF NOT EXISTS ticket_channel_map (
    channel_id TEXT PRIMARY KEY REFERENCES reimbursement_tickets(channel_id),
    ticket_id INTEGER NOT NULL REFERENCES tickets(id)
);
"""


def _execute_script_in_transaction(connection: sqlite3.Connection, script: str) -> None:
    """Run each statement via `execute`, since `executescript` implicitly commits.

    An implicit commit would end the transaction `run_migrations` opened for this
    migration, breaking the "schema change and its applied-row commit together"
    guarantee. The statements here contain no embedded semicolons, so a plain split
    is safe.
    """
    for statement in script.split(";"):
        statement = statement.strip()
        if statement:
            connection.execute(statement)


def _apply_baseline_schema(connection: sqlite3.Connection) -> None:
    _execute_script_in_transaction(connection, _BASELINE_SCHEMA)


def _apply_ticket_decoupling(connection: sqlite3.Connection) -> None:
    """Introduce a `tickets` entity independent of Discord channel_id.

    `reimbursement_tickets` (channel-keyed) is left in place -- older code paths
    still read and write it. This adds `tickets` plus a channel_id ->
    ticket_id map so existing rows get a stable new identity without being orphaned,
    and backfills that id onto `ticket_finalizations`/`ticket_adjustments`. Their
    channel_id columns are intentionally left in place for this phase.
    """
    _execute_script_in_transaction(connection, _TICKET_DECOUPLING_SCHEMA)
    connection.execute(
        "ALTER TABLE ticket_finalizations ADD COLUMN ticket_id INTEGER REFERENCES tickets(id)"
    )
    connection.execute(
        "ALTER TABLE ticket_adjustments ADD COLUMN ticket_id INTEGER REFERENCES tickets(id)"
    )
    connection.execute(
        "CREATE INDEX IF NOT EXISTS idx_ticket_finalizations_ticket "
        "ON ticket_finalizations(ticket_id)"
    )
    connection.execute(
        "CREATE INDEX IF NOT EXISTS idx_ticket_adjustments_ticket "
        "ON ticket_adjustments(ticket_id)"
    )

    existing_tickets = connection.execute(
        "SELECT channel_id, employee_name, cid, registered_by, registered_at, active "
        "FROM reimbursement_tickets ORDER BY channel_id"
    ).fetchall()
    for row in existing_tickets:
        cursor = connection.execute(
            """
            INSERT INTO tickets (employee_name, cid, created_by, created_at, active)
            VALUES (?, ?, ?, ?, ?)
            """,
            (
                row["employee_name"],
                row["cid"],
                row["registered_by"],
                row["registered_at"],
                row["active"],
            ),
        )
        connection.execute(
            "INSERT INTO ticket_channel_map (channel_id, ticket_id) VALUES (?, ?)",
            (row["channel_id"], int(cursor.lastrowid)),
        )

    connection.execute(
        """
        UPDATE ticket_finalizations
        SET ticket_id = (
            SELECT ticket_id FROM ticket_channel_map
            WHERE ticket_channel_map.channel_id = ticket_finalizations.channel_id
        )
        """
    )
    connection.execute(
        """
        UPDATE ticket_adjustments
        SET ticket_id = (
            SELECT ticket_id FROM ticket_channel_map
            WHERE ticket_channel_map.channel_id = ticket_adjustments.channel_id
        )
        """
    )


_ADMINS_SCHEMA = """
CREATE TABLE IF NOT EXISTS admins (
    discord_user_id TEXT NOT NULL,
    guild_id TEXT NOT NULL,
    granted_by TEXT NOT NULL,
    granted_at TEXT NOT NULL,
    PRIMARY KEY (discord_user_id, guild_id)
);
"""


def _apply_admins_table(connection: sqlite3.Connection) -> None:
    """Add the admins table backing OAuth-era authorization.

    Starts empty -- there is no live `discord.Member.roles` to read from once the
    bot is no longer required, so authorization becomes a plain per-guild grant
    instead of a role lookup. Populating it (bootstrapping the first admin per
    guild) is a later phase's concern, not this migration's.
    """
    _execute_script_in_transaction(connection, _ADMINS_SCHEMA)


def _apply_web_receipt_support(connection: sqlite3.Connection) -> None:
    """Let a receipt reference `tickets` instead of requiring a Discord channel_id.

    A web submission (Phase 4a) has no Discord channel; `ReceiptStore.save_web_receipt`
    populates the existing NOT NULL `channel_id` with a synthetic `web:ticket:<id>`
    placeholder so that constraint still holds, and relies on this real, nullable
    `ticket_id` FK for actual lookups. Discord-sourced rows simply leave it NULL.
    """
    connection.execute(
        "ALTER TABLE receipts ADD COLUMN ticket_id INTEGER REFERENCES tickets(id)"
    )
    connection.execute("CREATE INDEX IF NOT EXISTS idx_receipts_ticket ON receipts(ticket_id)")


def _apply_ticket_guild_id(connection: sqlite3.Connection) -> None:
    """Add guild_id to tickets so admin permission (guild-scoped) can cover them.

    `tickets` (migration 2) had no guild affiliation at all -- there was no way to
    check "is this admin allowed to act on this ticket" for a purely web-native
    ticket, since `admins` (migration 3) is keyed by guild_id. Nullable at the SQL
    level: existing pre-migration rows have no knowable guild and are left NULL
    rather than guessed at (an admin can't act on those until backfilled by hand).
    `ReceiptStore.create_ticket` requires a non-blank guild_id for every new ticket
    from this point on.
    """
    connection.execute("ALTER TABLE tickets ADD COLUMN guild_id TEXT")
    connection.execute("CREATE INDEX IF NOT EXISTS idx_tickets_guild ON tickets(guild_id)")


_PROFILES_SCHEMA = """
CREATE TABLE IF NOT EXISTS profiles (
    discord_id TEXT PRIMARY KEY,
    username TEXT NOT NULL,
    ingame_name TEXT NOT NULL,
    cid TEXT NOT NULL,
    role TEXT NOT NULL DEFAULT '',
    status TEXT NOT NULL DEFAULT 'pending',
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL,
    approved_by TEXT,
    approved_at TEXT
);

CREATE INDEX IF NOT EXISTS idx_profiles_status ON profiles(status);
"""


def _apply_profiles_table(connection: sqlite3.Connection) -> None:
    """Add per-Discord-account profiles: one persistent identity (in-game name +
    CID), captured once at first login and reused for every receipt that account
    submits, replacing the old per-submission "pick or create a ticket" step for
    the web flow. `status` ('pending'/'approved'/'disabled') gates real access --
    a brand new account can't do anything until an admin approves it.

    This supersedes the guild-scoped `admins` table as the web app's whole
    authorization model: an admin is now just a Discord ID hardcoded in config
    (`Settings.sarkaar_discord_ids`), not a per-guild grant. `admins` and its
    guild-scoped queries are left in place (unused) rather than dropped, matching
    how every other superseded piece in this schema has been handled so far.
    """
    _execute_script_in_transaction(connection, _PROFILES_SCHEMA)


_PAYOUTS_SCHEMA = """
CREATE TABLE IF NOT EXISTS payouts (
    id INTEGER PRIMARY KEY,
    author_id TEXT NOT NULL,
    total_cents INTEGER NOT NULL,
    note TEXT,
    paid_by TEXT NOT NULL,
    paid_at TEXT NOT NULL
);

CREATE INDEX IF NOT EXISTS idx_payouts_author ON payouts(author_id);
"""


def _apply_payouts_table(connection: sqlite3.Connection) -> None:
    """Record actual money paid out, separate from `status = 'approved'`.

    `ticket_finalizations` (the Discord-bot-era mechanism) doesn't fit the
    profile-based web model: it locks a channel_id's entire lifetime total
    once and never again, but a web submitter's channel_id is a permanent
    per-account placeholder (`web:<author_id>`), not a one-off job that gets
    closed out -- the same person needs to be paid repeatedly over time.

    `receipts.payout_id` (added below) is nullable and set once a receipt is
    swept into a payout; `ReceiptStore.unpaid_total_cents` sums every
    approved receipt for an author with `payout_id IS NULL`, so each new
    payout only covers what's been approved since the last one.
    """
    _execute_script_in_transaction(connection, _PAYOUTS_SCHEMA)
    connection.execute(
        "ALTER TABLE receipts ADD COLUMN payout_id INTEGER REFERENCES payouts(id)"
    )
    connection.execute("CREATE INDEX IF NOT EXISTS idx_receipts_payout ON receipts(payout_id)")


_TOW_TRUCKS_SCHEMA = """
CREATE TABLE IF NOT EXISTS tow_trucks (
    id INTEGER PRIMARY KEY,
    discord_id TEXT NOT NULL REFERENCES profiles(discord_id),
    deposit_cents INTEGER NOT NULL DEFAULT 0,
    paid INTEGER NOT NULL DEFAULT 0,
    date_assigned TEXT NOT NULL,
    truck_model TEXT NOT NULL,
    truck_number TEXT NOT NULL,
    assigned_by TEXT NOT NULL,
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL
);

CREATE INDEX IF NOT EXISTS idx_tow_trucks_discord ON tow_trucks(discord_id);
"""


def _apply_tow_trucks_table(connection: sqlite3.Connection) -> None:
    """Add tow truck assignments, one row per truck handed to a staff member.

    `discord_id` reuses an existing `profiles` row for identity (name/CID/Discord
    ID), the same way receipts do -- Management picks a staff member rather than
    retyping their details. The rest (deposit, paid state, date assigned, truck
    model/number) is operational data entered by hand, since none of it exists
    anywhere else in this schema.
    """
    _execute_script_in_transaction(connection, _TOW_TRUCKS_SCHEMA)


_COMMISSION_PAYMENTS_SCHEMA = """
CREATE TABLE IF NOT EXISTS commission_payments (
    id INTEGER PRIMARY KEY,
    period_id INTEGER NOT NULL REFERENCES periods(id),
    discord_id TEXT NOT NULL REFERENCES profiles(discord_id),
    amount_due_cents INTEGER NOT NULL,
    paid INTEGER NOT NULL DEFAULT 0,
    paid_at TEXT,
    marked_by TEXT,
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL,
    UNIQUE(period_id, discord_id)
);

CREATE INDEX IF NOT EXISTS idx_commission_payments_period ON commission_payments(period_id);
CREATE INDEX IF NOT EXISTS idx_commission_payments_discord ON commission_payments(discord_id);
"""


def _apply_commission_payments_table(connection: sqlite3.Connection) -> None:
    """Add weekly commission dues, one row per (period, staff member).

    Reuses the existing `periods` table (already the Monday-Sunday IST week
    used for reimbursement) rather than inventing a second week concept --
    a commission week and a reimbursement week are the same calendar week.
    `UNIQUE(period_id, discord_id)` is what makes generating this week's dues
    idempotent (`INSERT OR IGNORE`): re-visiting the page never duplicates a
    row, and a row once created keeps whatever amount it was given even if
    the default changes later or the page is revisited many times that week.
    """
    _execute_script_in_transaction(connection, _COMMISSION_PAYMENTS_SCHEMA)


@dataclass(frozen=True)
class Migration:
    version: int
    description: str
    apply: Callable[[sqlite3.Connection], None]


def _apply_commission_fine_columns(connection: sqlite3.Connection) -> None:
    """Track whether a late commission due was fined.

    Three-state, not a plain boolean: `fine_imposed` is NULL until an admin
    actually decides (a due can sit "eligible for a fine" -- unpaid past the
    end of its week -- without anyone having acted on it yet), then 0 (waived)
    or 1 (imposed). Eligibility itself isn't stored -- it's just "unpaid and
    this week has ended", computed at render time from columns that already
    exist, not a fact that needs persisting.
    """
    connection.execute("ALTER TABLE commission_payments ADD COLUMN fine_imposed INTEGER")
    connection.execute("ALTER TABLE commission_payments ADD COLUMN fine_decided_by TEXT")
    connection.execute("ALTER TABLE commission_payments ADD COLUMN fine_decided_at TEXT")


_EMPLOYEE_RECORDS_SCHEMA = """
CREATE TABLE IF NOT EXISTS employee_records (
    id INTEGER PRIMARY KEY,
    character_name TEXT NOT NULL,
    character_id TEXT NOT NULL,
    phone_number TEXT,
    rockstar_license TEXT,
    discord_id TEXT,
    status TEXT NOT NULL DEFAULT 'Active',
    reason TEXT,
    date_joined TEXT,
    date_left TEXT,
    noc_cleared INTEGER NOT NULL DEFAULT 0,
    created_by TEXT NOT NULL,
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL,
    updated_by TEXT
);

CREATE INDEX IF NOT EXISTS idx_employee_records_status ON employee_records(status);
CREATE INDEX IF NOT EXISTS idx_employee_records_character_id ON employee_records(character_id);
"""

_PENDING_CHANGES_SCHEMA = """
CREATE TABLE IF NOT EXISTS pending_changes (
    id INTEGER PRIMARY KEY,
    area TEXT NOT NULL,
    action TEXT NOT NULL,
    target_id INTEGER,
    payload_json TEXT NOT NULL,
    summary TEXT NOT NULL,
    requested_by TEXT NOT NULL,
    requested_at TEXT NOT NULL,
    status TEXT NOT NULL DEFAULT 'pending',
    resolved_by TEXT,
    resolved_at TEXT
);

CREATE INDEX IF NOT EXISTS idx_pending_changes_area_target
    ON pending_changes(area, target_id, status);
"""


def _apply_employee_records_table(connection: sqlite3.Connection) -> None:
    """Add the HR roster: who's joined, left, resigned, been fired or
    terminated, why, and whether their NOC has been cleared.

    Deliberately standalone from `profiles` -- unlike Tow Trucks/Commissions
    (which fetch identity from an existing approved profile), this needs to
    cover people who never had platform access at all, and carries fields
    (phone number, Rockstar license) that `profiles` doesn't. Created from a
    pasted "Label : value" block (`parse_employee_record`); status, reason,
    dates and NOC are then set separately through the page itself.
    """
    _execute_script_in_transaction(connection, _EMPLOYEE_RECORDS_SCHEMA)


def _apply_employee_records_position_column(connection: sqlite3.Connection) -> None:
    """Track an employee's position, using the same rank list Staff
    Management grants roles from (`PROFILE_ROLES`) -- not stored at creation
    time (the paste format doesn't include it), set afterward on the page.
    """
    connection.execute("ALTER TABLE employee_records ADD COLUMN position TEXT")


def _apply_employee_records_noc_status_column(connection: sqlite3.Connection) -> None:
    """Replace the boolean noc_cleared with a three-state noc_status
    (Pending/On Hold/Cleared) -- a departing employee's NOC can be actively
    on hold, not just cleared-or-not. `noc_cleared` is left in place unused
    rather than dropped, matching how every other superseded column in this
    schema has been handled; existing rows default to 'Pending' either way.
    """
    connection.execute(
        "ALTER TABLE employee_records ADD COLUMN noc_status TEXT NOT NULL DEFAULT 'Pending'"
    )


def _apply_pending_changes_table(connection: sqlite3.Connection) -> None:
    """Add the approval queue for Manager-initiated Commission/Tow Truck edits.

    A Manager's change to Commissions or Tow Trucks no longer applies right
    away -- it's stored here instead, and only takes effect once a Boss or
    the hardcoded Sarkaar admin approves it. Boss/Sarkaar's own changes to
    those pages still apply immediately and never go through this table.
    """
    _execute_script_in_transaction(connection, _PENDING_CHANGES_SCHEMA)


def _apply_commission_waive_columns(connection: sqlite3.Connection) -> None:
    """Let an admin waive one week's commission due, with a reason.

    Separate from `paid` on purpose: a waived due was never collected, so it
    mustn't count towards "Collected So Far" or get a `paid_at`. It's settled
    all the same -- nothing owed, nothing to fine. `waive_reason` is one of
    `COMMISSION_WAIVE_REASONS`; `waive_note` is free text (required for Other).
    """
    connection.execute(
        "ALTER TABLE commission_payments ADD COLUMN waived INTEGER NOT NULL DEFAULT 0"
    )
    connection.execute("ALTER TABLE commission_payments ADD COLUMN waive_reason TEXT")
    connection.execute("ALTER TABLE commission_payments ADD COLUMN waive_note TEXT")
    connection.execute("ALTER TABLE commission_payments ADD COLUMN waived_by TEXT")
    connection.execute("ALTER TABLE commission_payments ADD COLUMN waived_at TEXT")


def _apply_commission_fine_amount_column(connection: sqlite3.Connection) -> None:
    """Fines become an amount, not just a yes/no: each "Impose Fine" adds a
    fixed sum (`COMMISSION_FINE_CENTS`) on top of that week's due, and Mark
    Paid settles both. Fines already imposed before this become one fine.
    """
    connection.execute(
        "ALTER TABLE commission_payments ADD COLUMN fine_cents INTEGER NOT NULL DEFAULT 0"
    )
    connection.execute(
        "UPDATE commission_payments SET fine_cents = 200000 WHERE fine_imposed = 1"
    )


_FORM_SUBMISSIONS_SCHEMA = """
CREATE TABLE IF NOT EXISTS form_submissions (
    id INTEGER PRIMARY KEY,
    form_type TEXT NOT NULL,
    answers_json TEXT NOT NULL,
    email TEXT,
    discord_username TEXT,
    character_name TEXT,
    character_id TEXT,
    phone_number TEXT,
    submitted_at TEXT NOT NULL,
    received_at TEXT NOT NULL,
    status TEXT NOT NULL DEFAULT 'New',
    note TEXT,
    decided_by TEXT,
    decided_at TEXT,
    noc_issued_at TEXT,
    noc_issued_by TEXT,
    noc_position TEXT,
    noc_date TEXT
);

CREATE INDEX IF NOT EXISTS idx_form_submissions_type_status
    ON form_submissions(form_type, status);

CREATE TABLE IF NOT EXISTS form_files (
    id INTEGER PRIMARY KEY,
    submission_id INTEGER NOT NULL REFERENCES form_submissions(id) ON DELETE CASCADE,
    question TEXT NOT NULL,
    filename TEXT NOT NULL,
    mime_type TEXT NOT NULL,
    data BLOB NOT NULL
);

CREATE INDEX IF NOT EXISTS idx_form_files_submission ON form_files(submission_id);
"""


def _apply_form_submissions_tables(connection: sqlite3.Connection) -> None:
    """Add Google Form responses (applications, resignations, contracts).

    Answers are kept as an ordered question/answer list rather than one column
    per question, so a Google Form can be reworded or extended without a
    schema change; the handful of fields the pages sort and match on (CID,
    name, ...) are copied out into their own columns. Uploaded files live in
    `form_files` as blobs so they're covered by the database backup and never
    depend on a Google Drive link the viewer may not have access to.
    """
    _execute_script_in_transaction(connection, _FORM_SUBMISSIONS_SCHEMA)


def _apply_form_submission_dm_columns(connection: sqlite3.Connection) -> None:
    """Track whether the applicant was DMed their result: dm_status is
    'sent', 'failed' or NULL (never attempted), with the reason in dm_detail."""
    connection.execute("ALTER TABLE form_submissions ADD COLUMN dm_status TEXT")
    connection.execute("ALTER TABLE form_submissions ADD COLUMN dm_detail TEXT")
    connection.execute("ALTER TABLE form_submissions ADD COLUMN dm_at TEXT")


_EMPLOYEE_EVENTS_SCHEMA = """
CREATE TABLE IF NOT EXISTS employee_events (
    id INTEGER PRIMARY KEY,
    employee_record_id INTEGER NOT NULL REFERENCES employee_records(id),
    event_type TEXT NOT NULL,
    event_date TEXT NOT NULL,
    from_position TEXT,
    to_position TEXT,
    reason TEXT,
    created_by TEXT NOT NULL,
    created_at TEXT NOT NULL
);

CREATE INDEX IF NOT EXISTS idx_employee_events_record ON employee_events(employee_record_id)
"""


def _apply_employee_events_table(connection: sqlite3.Connection) -> None:
    """Add the dated history behind an employee record: promotions, strikes,
    LOA, leaving and rejoining. `employee_records` only holds the current
    state (one status, one join date), so this is what answers "when was
    X promoted" or "how many strikes do they have".
    """
    _execute_script_in_transaction(connection, _EMPLOYEE_EVENTS_SCHEMA)


def _apply_proper_case_names(connection: sqlite3.Connection) -> None:
    """Rewrite stored names that were typed in capitals (or all lowercase) into
    'First Last' form, matching what the write paths now do."""
    for table, key, column in (
        ("profiles", "discord_id", "ingame_name"),
        ("employee_records", "id", "character_name"),
        ("form_submissions", "id", "character_name"),
    ):
        rows = connection.execute(
            f"SELECT {key} AS key, {column} AS name FROM {table}"  # noqa: S608
        ).fetchall()
        for row in rows:
            fixed = proper_name(row["name"] or "")
            if fixed != row["name"]:
                connection.execute(
                    f"UPDATE {table} SET {column} = ? WHERE {key} = ?",  # noqa: S608
                    (fixed, row["key"]),
                )


MIGRATIONS: tuple[Migration, ...] = (
    Migration(1, "baseline schema", _apply_baseline_schema),
    Migration(2, "decouple ticket from channel_id", _apply_ticket_decoupling),
    Migration(3, "add admins table for OAuth-based authorization", _apply_admins_table),
    Migration(4, "add ticket_id to receipts for web submissions", _apply_web_receipt_support),
    Migration(5, "add guild_id to tickets for admin permission scoping", _apply_ticket_guild_id),
    Migration(6, "add profiles table for per-account identity and approval", _apply_profiles_table),
    Migration(7, "add payouts table for recording actual money paid out", _apply_payouts_table),
    Migration(8, "add tow_trucks table for tow truck assignments", _apply_tow_trucks_table),
    Migration(
        9,
        "add commission_payments table for weekly commission dues",
        _apply_commission_payments_table,
    ),
    Migration(
        10,
        "add fine_imposed/fine_decided_by/fine_decided_at to commission_payments",
        _apply_commission_fine_columns,
    ),
    Migration(11, "add employee_records table for the HR roster", _apply_employee_records_table),
    Migration(
        12,
        "add position column to employee_records",
        _apply_employee_records_position_column,
    ),
    Migration(
        13,
        "add three-state noc_status column to employee_records",
        _apply_employee_records_noc_status_column,
    ),
    Migration(
        14,
        "add pending_changes table for the Manager approval queue",
        _apply_pending_changes_table,
    ),
    Migration(
        15,
        "add waived/waive_reason/waive_note/waived_by/waived_at to commission_payments",
        _apply_commission_waive_columns,
    ),
    Migration(
        16,
        "add fine_cents to commission_payments so fines stack by amount",
        _apply_commission_fine_amount_column,
    ),
    Migration(
        17,
        "add form_submissions and form_files for Google Form responses",
        _apply_form_submissions_tables,
    ),
    Migration(
        18,
        "add dm_status/dm_detail/dm_at to form_submissions for applicant DMs",
        _apply_form_submission_dm_columns,
    ),
    Migration(
        19,
        "add employee_events for promotions, strikes, LOA and other dated history",
        _apply_employee_events_table,
    ),
    Migration(20, "put stored names in First Last form", _apply_proper_case_names),
)


def run_migrations(connection: sqlite3.Connection) -> None:
    """Apply every migration newer than the highest recorded version, in order.

    Safe against multiple processes opening the same database file at once
    (e.g. gunicorn's worker processes each constructing their own ReceiptStore
    on startup): the version check happens fresh inside each migration's own
    `BEGIN IMMEDIATE` transaction, not once before the loop, and IMMEDIATE
    acquires SQLite's write lock at BEGIN time rather than deferring it to the
    first write. A second process's BEGIN IMMEDIATE simply blocks (up to
    busy_timeout) until the first one commits, then re-reads the now-current
    version and finds nothing left to apply -- a plain `BEGIN` (deferred locking)
    doesn't provide that: two processes can each read the same stale "current
    version" before either has taken the lock, and both then try to apply the
    same migration, the second failing on schema_migrations' own UNIQUE
    constraint rather than skipping cleanly.
    """
    connection.execute(
        """
        CREATE TABLE IF NOT EXISTS schema_migrations (
            version INTEGER PRIMARY KEY,
            applied_at TEXT NOT NULL
        )
        """
    )
    connection.commit()
    for migration in MIGRATIONS:
        connection.execute("BEGIN IMMEDIATE")
        try:
            row = connection.execute(
                "SELECT COALESCE(MAX(version), 0) AS version FROM schema_migrations"
            ).fetchone()
            current_version = int(row["version"])
            if migration.version <= current_version:
                connection.rollback()
                continue
            migration.apply(connection)
            connection.execute(
                "INSERT INTO schema_migrations (version, applied_at) VALUES (?, ?)",
                (migration.version, datetime.now().astimezone().isoformat()),
            )
        except Exception:
            connection.rollback()
            raise
        else:
            connection.commit()
