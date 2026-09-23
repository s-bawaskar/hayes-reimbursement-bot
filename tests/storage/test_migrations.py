import multiprocessing
import sqlite3
import threading

from hayes_bot.storage import ReceiptStore
from hayes_bot.storage.migrations import MIGRATIONS, run_migrations


def _migrate_in_subprocess(db_path: str, barrier, error_queue) -> None:
    """Module-level so it's picklable for multiprocessing's spawn start method
    (the default on Windows and macOS) -- exercising a real, separate OS
    process here (not a thread) is what actually reproduces the bug: Python's
    GIL serializes two threads' SQLite calls closely enough that they never
    truly overlap in practice, unlike gunicorn's worker processes, which are
    independent OS processes genuinely scheduled in parallel.
    """
    connection = sqlite3.connect(db_path, timeout=5)
    connection.row_factory = sqlite3.Row
    connection.execute("PRAGMA busy_timeout = 5000")
    try:
        barrier.wait(timeout=5)
        run_migrations(connection)
    except BaseException as error:
        error_queue.put(repr(error))
    finally:
        connection.close()


def legacy_database(
    path,
    *,
    channel_id: str = "channel-1",
    employee_name: str = "Rizwan Ahmed Mirza",
    cid: str = "1874",
    registered_by: str = "admin-1",
    registered_at: str = "2026-09-01T00:00:00+05:30",
) -> None:
    """Create a database file shaped like a pre-migration production database.

    Only `reimbursement_tickets`, `ticket_finalizations`, and `ticket_adjustments`
    are created -- there is no `schema_migrations` table, matching every real
    database created before migration tooling existed.
    """
    connection = sqlite3.connect(path)
    connection.executescript(
        """
        CREATE TABLE reimbursement_tickets (
            channel_id TEXT PRIMARY KEY,
            guild_id TEXT NOT NULL,
            employee_name TEXT NOT NULL,
            cid TEXT NOT NULL,
            registered_by TEXT NOT NULL,
            registered_at TEXT NOT NULL,
            active INTEGER NOT NULL DEFAULT 1
        );

        CREATE TABLE ticket_finalizations (
            channel_id TEXT PRIMARY KEY,
            status TEXT NOT NULL DEFAULT 'OPEN',
            paid INTEGER,
            total_cents INTEGER,
            finalized_by TEXT,
            finalized_at TEXT
        );

        CREATE TABLE ticket_adjustments (
            id INTEGER PRIMARY KEY,
            channel_id TEXT NOT NULL,
            amount_cents INTEGER NOT NULL,
            reason TEXT NOT NULL,
            actor_id TEXT NOT NULL,
            created_at TEXT NOT NULL
        );
        """
    )
    connection.execute(
        """
        INSERT INTO reimbursement_tickets (
            channel_id, guild_id, employee_name, cid, registered_by, registered_at, active
        ) VALUES (?, 'guild-1', ?, ?, ?, ?, 1)
        """,
        (channel_id, employee_name, cid, registered_by, registered_at),
    )
    connection.execute(
        "INSERT INTO ticket_finalizations (channel_id) VALUES (?)",
        (channel_id,),
    )
    connection.execute(
        """
        INSERT INTO ticket_adjustments (channel_id, amount_cents, reason, actor_id, created_at)
        VALUES (?, 500, 'Missing labor receipt', ?, ?)
        """,
        (channel_id, registered_by, registered_at),
    )
    connection.commit()
    connection.close()


def test_fresh_database_applies_all_migrations_in_order(tmp_path) -> None:
    store = ReceiptStore(tmp_path / "hayes.sqlite3")

    rows = store._connection.execute(
        "SELECT version FROM schema_migrations ORDER BY version"
    ).fetchall()

    assert [row["version"] for row in rows] == [1, 2, 3, 4, 5, 6, 7, 8, 9, 10, 11, 12, 13, 14]
    tables = {
        row["name"]
        for row in store._connection.execute(
            "SELECT name FROM sqlite_master WHERE type = 'table'"
        ).fetchall()
    }
    assert {"tickets", "ticket_channel_map", "admins", "profiles", "schema_migrations"} <= tables
    store.close()


def test_reopening_the_database_does_not_reapply_or_duplicate_migrations(tmp_path) -> None:
    db_path = tmp_path / "hayes.sqlite3"
    legacy_database(db_path)

    first_open = ReceiptStore(db_path)
    first_open.close()

    second_open = ReceiptStore(db_path)

    versions = second_open._connection.execute(
        "SELECT version FROM schema_migrations ORDER BY version"
    ).fetchall()
    assert [row["version"] for row in versions] == [1, 2, 3, 4, 5, 6, 7, 8, 9, 10, 11, 12, 13, 14]

    ticket_count = second_open._connection.execute(
        "SELECT COUNT(*) AS count FROM tickets"
    ).fetchone()["count"]
    assert ticket_count == 1
    second_open.close()


def test_existing_reimbursement_tickets_are_migrated_into_tickets_table(tmp_path) -> None:
    db_path = tmp_path / "hayes.sqlite3"
    legacy_database(
        db_path,
        channel_id="channel-1",
        employee_name="Rizwan Ahmed Mirza",
        cid="1874",
        registered_by="admin-1",
    )

    store = ReceiptStore(db_path)

    ticket_id = store.get_ticket_id_for_channel("channel-1")
    assert ticket_id is not None
    ticket = store.get_ticket(ticket_id)
    assert ticket is not None
    assert ticket["employee_name"] == "Rizwan Ahmed Mirza"
    assert ticket["cid"] == "1874"
    assert ticket["created_by"] == "admin-1"
    assert ticket["active"] == 1
    store.close()


def test_ticket_finalizations_and_adjustments_are_backfilled_with_ticket_id(tmp_path) -> None:
    db_path = tmp_path / "hayes.sqlite3"
    legacy_database(db_path, channel_id="channel-2")

    store = ReceiptStore(db_path)

    ticket_id = store.get_ticket_id_for_channel("channel-2")
    finalization = store.get_ticket_finalization("channel-2")
    assert finalization is not None
    assert finalization["ticket_id"] == ticket_id

    adjustment = store._connection.execute(
        "SELECT ticket_id FROM ticket_adjustments WHERE channel_id = ?", ("channel-2",)
    ).fetchone()
    assert adjustment is not None
    assert adjustment["ticket_id"] == ticket_id
    store.close()


def test_multiple_legacy_tickets_get_distinct_ids_and_correct_mapping(tmp_path) -> None:
    db_path = tmp_path / "hayes.sqlite3"
    legacy_database(db_path, channel_id="channel-1", employee_name="Employee One", cid="100")
    connection = sqlite3.connect(db_path)
    connection.execute(
        """
        INSERT INTO reimbursement_tickets (
            channel_id, guild_id, employee_name, cid, registered_by, registered_at, active
        ) VALUES ('channel-2', 'guild-1', 'Employee Two', '200', 'admin-1',
                  '2026-09-02T00:00:00+05:30', 1)
        """
    )
    connection.commit()
    connection.close()

    store = ReceiptStore(db_path)

    first_id = store.get_ticket_id_for_channel("channel-1")
    second_id = store.get_ticket_id_for_channel("channel-2")
    assert first_id is not None
    assert second_id is not None
    assert first_id != second_id
    assert store.get_ticket(first_id)["cid"] == "100"
    assert store.get_ticket(second_id)["cid"] == "200"
    store.close()


def test_create_ticket_does_not_require_a_discord_channel(tmp_path) -> None:
    store = ReceiptStore(tmp_path / "hayes.sqlite3")

    ticket_id = store.create_ticket(
        employee_name="New Employee", cid="9001", created_by="admin-1", guild_id="guild-1"
    )

    ticket = store.get_ticket(ticket_id)
    assert ticket is not None
    assert ticket["employee_name"] == "New Employee"
    assert ticket["cid"] == "9001"
    assert ticket["created_by"] == "admin-1"
    assert ticket["active"] == 1
    assert store.get_ticket_id_for_channel("channel-1") is None
    store.close()


def test_list_tickets_only_returns_active_by_default(tmp_path) -> None:
    store = ReceiptStore(tmp_path / "hayes.sqlite3")
    active_id = store.create_ticket(
        employee_name="Active", cid="1", created_by="admin-1", guild_id="guild-1"
    )
    store._connection.execute(
        "INSERT INTO tickets (employee_name, cid, created_by, created_at, active, guild_id) "
        "VALUES ('Inactive', '2', 'admin-1', '2026-09-01T00:00:00+05:30', 0, 'guild-1')"
    )
    store._connection.commit()

    active_only = store.list_tickets()
    everyone = store.list_tickets(active_only=False)

    assert [row["id"] for row in active_only] == [active_id]
    assert len(everyone) == 2
    store.close()


def test_create_ticket_requires_employee_name_and_cid(tmp_path) -> None:
    store = ReceiptStore(tmp_path / "hayes.sqlite3")

    try:
        store.create_ticket(
            employee_name="  ", cid="1874", created_by="admin-1", guild_id="guild-1"
        )
    except ValueError as error:
        assert "Employee name" in str(error)
    else:
        raise AssertionError("Expected a ValueError for a blank employee name")

    try:
        store.create_ticket(
            employee_name="Someone", cid="  ", created_by="admin-1", guild_id="guild-1"
        )
    except ValueError as error:
        assert "CID" in str(error)
    else:
        raise AssertionError("Expected a ValueError for a blank CID")

    try:
        store.create_ticket(
            employee_name="Someone", cid="1874", created_by="admin-1", guild_id="  "
        )
    except ValueError as error:
        assert "Guild ID" in str(error)
    else:
        raise AssertionError("Expected a ValueError for a blank guild_id")
    store.close()


def test_run_migrations_is_safe_against_real_processes_racing_on_a_fresh_database(
    tmp_path,
) -> None:
    """Regression test for the production crash: gunicorn's worker processes
    each construct a ReceiptStore (and so call run_migrations) against the
    same file at close to the same instant on boot. A stale version read
    taken once before the loop, combined with a plain (deferred) BEGIN per
    migration, let two workers each decide the same migration still needed
    applying and both attempt to INSERT the same schema_migrations row,
    raising sqlite3.IntegrityError -- exactly the error seen in production.

    This uses real subprocesses (multiprocessing), not threads: an earlier
    threading-based version of this test, run dozens of times against the
    known-buggy code, essentially never caught the bug -- Python's GIL
    serializes two threads' SQLite calls closely enough (each migration's
    handful of fast local-disk statements complete well within one
    GIL-holding turn) that they never genuinely overlap. gunicorn's workers
    are independent OS processes with no such serialization, which is exactly
    why this surfaced in production but not in a threaded test. Four workers
    per trial (deploy/hayes-web.service actually runs gunicorn with 2, but a
    wider field raises the odds of two of them landing in the same race
    window) catch the known-buggy code roughly 1 trial in 8; repeating many
    trials against fresh database files gets a reliable cumulative catch rate.
    """
    trial_count = 25
    worker_count = 4
    for trial in range(trial_count):
        db_path = str(tmp_path / f"hayes-mp-{trial}.sqlite3")
        barrier = multiprocessing.Barrier(worker_count)
        error_queue: multiprocessing.Queue = multiprocessing.Queue()
        processes = [
            multiprocessing.Process(
                target=_migrate_in_subprocess, args=(db_path, barrier, error_queue)
            )
            for _ in range(worker_count)
        ]
        for process in processes:
            process.start()
        for process in processes:
            process.join(timeout=10)

        errors = []
        while not error_queue.empty():
            errors.append(error_queue.get())
        assert errors == [], f"trial {trial}: {errors}"

        verify_connection = sqlite3.connect(db_path)
        verify_connection.row_factory = sqlite3.Row
        rows = verify_connection.execute(
            "SELECT version FROM schema_migrations ORDER BY version"
        ).fetchall()
        versions = [row["version"] for row in rows]
        verify_connection.close()
        assert versions == [migration.version for migration in MIGRATIONS], f"trial {trial}"


def test_run_migrations_is_safe_against_many_processes_racing_on_a_fresh_database(
    tmp_path,
) -> None:
    """Real-world sanity check alongside the test above, with more workers:
    several threads genuinely racing to migrate the same fresh file must
    never error and must leave schema_migrations with exactly one row per
    migration."""
    db_path = tmp_path / "hayes.sqlite3"
    worker_count = 8
    barrier = threading.Barrier(worker_count)
    errors: list[BaseException] = []

    def worker() -> None:
        connection = sqlite3.connect(db_path, check_same_thread=False, timeout=5)
        connection.row_factory = sqlite3.Row
        connection.execute("PRAGMA busy_timeout = 5000")
        try:
            barrier.wait(timeout=5)
            run_migrations(connection)
        except BaseException as error:
            errors.append(error)
        finally:
            connection.close()

    threads = [threading.Thread(target=worker) for _ in range(worker_count)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join(timeout=10)

    assert errors == []

    verify_connection = sqlite3.connect(db_path)
    verify_connection.row_factory = sqlite3.Row
    rows = verify_connection.execute(
        "SELECT version FROM schema_migrations ORDER BY version"
    ).fetchall()
    versions = [row["version"] for row in rows]
    assert versions == [migration.version for migration in MIGRATIONS]
    verify_connection.close()
