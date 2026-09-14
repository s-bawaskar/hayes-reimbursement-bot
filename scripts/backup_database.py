"""Create and verify a SQLite backup without copying a live database file."""

from __future__ import annotations

import argparse
import os
import sqlite3
from datetime import UTC, datetime
from pathlib import Path


def create_backup(source: Path, destination_dir: Path, keep: int) -> Path:
    if not source.exists():
        raise FileNotFoundError(f"Database does not exist: {source}")
    destination_dir.mkdir(parents=True, exist_ok=True)
    timestamp = datetime.now(UTC).strftime("%Y%m%dT%H%M%SZ")
    destination = destination_dir / f"hayes-{timestamp}.sqlite3"

    source_connection = sqlite3.connect(source)
    destination_connection = sqlite3.connect(destination)
    try:
        source_connection.backup(destination_connection)
        result = destination_connection.execute("PRAGMA integrity_check").fetchone()
        if result != ("ok",):
            raise RuntimeError(f"Backup integrity check failed: {result}")
    finally:
        destination_connection.close()
        source_connection.close()

    backups = sorted(destination_dir.glob("hayes-*.sqlite3"), reverse=True)
    for old_backup in backups[keep:]:
        old_backup.unlink()
    return destination


def main() -> None:
    parser = argparse.ArgumentParser(description="Back up the HAYES SQLite database")
    parser.add_argument(
        "--database", default=os.environ.get("HAYES_DATABASE_PATH", "data/hayes.sqlite3")
    )
    parser.add_argument("--destination", default="backups")
    parser.add_argument("--keep", type=int, default=14)
    args = parser.parse_args()
    if args.keep < 1:
        raise SystemExit("--keep must be at least 1")
    backup = create_backup(Path(args.database), Path(args.destination), args.keep)
    print(f"Created verified backup: {backup}")


if __name__ == "__main__":
    main()