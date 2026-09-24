"""Create and verify a SQLite backup without copying a live database file.

If `HAYES_BACKUP_SAS_URL` is set -- an Azure Blob container URL with a SAS token,
``https://<account>.blob.core.windows.net/<container>?sv=...&sig=...`` -- the new
backup is also uploaded there. The SAS should grant only Create/Write, so this
server can add backups but never read or delete the off-site copies. Unset,
backups stay on this server only.
"""

from __future__ import annotations

import argparse
import os
import sqlite3
import urllib.parse
import urllib.request
from datetime import UTC, datetime
from pathlib import Path

_BLOB_API_VERSION = "2021-08-06"
_UPLOAD_TIMEOUT_SECONDS = 120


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


def blob_url_for(backup: Path, sas_container_url: str) -> str:
    """The container URL with the backup's file name added before the SAS query."""
    parts = urllib.parse.urlsplit(sas_container_url.strip())
    if parts.scheme != "https" or not parts.query:
        raise ValueError("HAYES_BACKUP_SAS_URL must be an https container URL with a SAS token")
    path = f"{parts.path.rstrip('/')}/{urllib.parse.quote(backup.name)}"
    return urllib.parse.urlunsplit((parts.scheme, parts.netloc, path, parts.query, ""))


def upload_backup(backup: Path, sas_container_url: str) -> str:
    """Upload one backup as a block blob; returns its URL without the SAS token."""
    blob_url = blob_url_for(backup, sas_container_url)
    data = backup.read_bytes()
    request = urllib.request.Request(
        blob_url,
        data=data,
        method="PUT",
        headers={
            "x-ms-version": _BLOB_API_VERSION,
            "x-ms-blob-type": "BlockBlob",
            "Content-Type": "application/octet-stream",
            "Content-Length": str(len(data)),
        },
    )
    with urllib.request.urlopen(request, timeout=_UPLOAD_TIMEOUT_SECONDS) as response:
        if response.status not in (200, 201):
            raise RuntimeError(f"Backup upload failed with HTTP {response.status}")
    # Never print the SAS token into the journal.
    return blob_url.split("?", 1)[0]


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
    sas_container_url = os.environ.get("HAYES_BACKUP_SAS_URL", "").strip()
    if sas_container_url:
        print(f"Uploaded backup off-site: {upload_backup(backup, sas_container_url)}")
    else:
        print("HAYES_BACKUP_SAS_URL not set; backup kept on this server only")


if __name__ == "__main__":
    main()