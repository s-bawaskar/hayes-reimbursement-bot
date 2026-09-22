import sqlite3
import sys
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "scripts"))

from backup_database import create_backup  # noqa: E402

from hayes_bot.storage import ReceiptStore  # noqa: E402


def real_database(path: Path) -> None:
    """A real, migrated database with at least one row, not an empty file."""
    store = ReceiptStore(path)
    store.create_profile(
        "user-1", username="Sarkaar", ingame_name="Dmitri Sarkaar", cid="2501", status="approved"
    )
    store.close()


def test_create_backup_produces_a_verified_copy_with_the_same_data(tmp_path) -> None:
    source = tmp_path / "hayes.sqlite3"
    real_database(source)
    destination_dir = tmp_path / "backups"

    backup_path = create_backup(source, destination_dir, keep=14)

    assert backup_path.exists()
    connection = sqlite3.connect(backup_path)
    connection.row_factory = sqlite3.Row
    row = connection.execute(
        "SELECT ingame_name FROM profiles WHERE discord_id = ?", ("user-1",)
    ).fetchone()
    assert row["ingame_name"] == "Dmitri Sarkaar"
    connection.close()


def test_create_backup_raises_when_the_source_database_is_missing(tmp_path) -> None:
    source = tmp_path / "does-not-exist.sqlite3"
    destination_dir = tmp_path / "backups"

    try:
        create_backup(source, destination_dir, keep=14)
    except FileNotFoundError as error:
        assert "does-not-exist" in str(error)
    else:
        raise AssertionError("Expected a FileNotFoundError for a missing source database")


def test_create_backup_prunes_backups_beyond_the_keep_count(tmp_path) -> None:
    source = tmp_path / "hayes.sqlite3"
    real_database(source)
    destination_dir = tmp_path / "backups"

    for _ in range(5):
        create_backup(source, destination_dir, keep=3)
        time.sleep(1.1)  # backup filenames are second-resolution timestamps

    remaining = sorted(destination_dir.glob("hayes-*.sqlite3"))
    assert len(remaining) == 3


def test_create_backup_creates_the_destination_directory_if_missing(tmp_path) -> None:
    source = tmp_path / "hayes.sqlite3"
    real_database(source)
    destination_dir = tmp_path / "nested" / "backups"

    backup_path = create_backup(source, destination_dir, keep=14)

    assert backup_path.parent == destination_dir
    assert backup_path.exists()
