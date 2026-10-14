"""Push the site's data to the Google Sheets.

Runs as the hayes-web-sheets-sync systemd timer, and by hand with --force.
Rewrites the "Site ..." tabs only (see hayes_bot.sheets_sync); the result is
kept in --state-file for the site's Google Sheets page to show.
"""

from __future__ import annotations

import argparse
import os
import sys
from pathlib import Path

from hayes_bot.config import Settings
from hayes_bot.sheets_sync import GspreadClient, SheetsConfig, sync_all, write_state
from hayes_bot.storage import ReceiptStore


def main() -> int:
    parser = argparse.ArgumentParser(description="Sync site data to Google Sheets")
    parser.add_argument(
        "--database", default=os.environ.get("HAYES_DATABASE_PATH", "data/hayes.sqlite3")
    )
    parser.add_argument("--state-file", default="/var/lib/hayes-bot/sheets_sync_state.json")
    args = parser.parse_args()

    config = SheetsConfig.from_settings(Settings())
    if not config.configured:
        print("Google Sheets sync is not configured (service account file / sheet IDs); skipping")
        return 0

    store = ReceiptStore(Path(args.database))
    try:
        result = sync_all(store, GspreadClient(config.service_account_file), config)
    finally:
        store.close()
    write_state(Path(args.state_file), result)
    for tab in result.tabs:
        print(f"synced {tab['sheet']} / {tab['tab']}: {tab['rows']} rows")
    for error in result.errors:
        print(f"FAILED {error}", file=sys.stderr)
    return 0 if result.ok else 1


if __name__ == "__main__":
    sys.exit(main())
