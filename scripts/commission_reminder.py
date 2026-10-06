"""Post the Sunday-evening commission reminder to Discord.

Runs as the hayes-web-reminder systemd timer at 6 PM IST every Sunday. Tags the
staff role through `HAYES_REMINDER_WEBHOOK_URL` and lists who still hasn't paid
this week's commission, or says everyone has. Uses the same rules as the
site's Sunday banner: approved staff only, no Manager/Boss/Sarkaar, and none of
the hardcoded Sarkaar admins.

Posts at most once per week (the week it last posted for is kept in
`--state-file`), and only on Sunday from 6 PM IST. So a retry, or a missed run
caught up on Monday after a reboot, can't post a stale or duplicate reminder.
"""

from __future__ import annotations

import argparse
import os
from datetime import datetime
from pathlib import Path

from hayes_bot.config import (
    DEFAULT_REMINDER_ROLE_ID,
    DEFAULT_WEBHOOK_AVATAR_URL,
    DEFAULT_WEBHOOK_USERNAME,
)
from hayes_bot.discord_webhook import post_message, reminder_message, unpaid_staff_names
from hayes_bot.storage import ReceiptStore
from hayes_bot.workflow import IST, period_for_timestamp

REMINDER_HOUR_IST = 18


def run(
    *,
    database: Path,
    state_file: Path,
    webhook_url: str,
    role_id: str,
    exclude_discord_ids: set[str],
    now_ist: datetime,
    force: bool = False,
) -> str:
    """Post this week's reminder if it's due; returns what happened, for the log."""
    if not force and (now_ist.weekday() != 6 or now_ist.hour < REMINDER_HOUR_IST):
        return f"not Sunday {REMINDER_HOUR_IST}:00+ IST ({now_ist:%a %H:%M}); nothing to post"
    week = period_for_timestamp(now_ist).starts_on.isoformat()
    if not force and state_file.exists() and state_file.read_text().strip() == week:
        return f"already posted for week of {week}"

    store = ReceiptStore(database)
    try:
        names = unpaid_staff_names(store, now_ist, exclude_discord_ids=exclude_discord_ids)
    finally:
        store.close()
    content = reminder_message(role_id, names)

    if not webhook_url:
        return f"HAYES_REMINDER_WEBHOOK_URL not set; would have posted:\n{content}"
    post_message(
        webhook_url,
        content,
        role_ids=[role_id],
        username=os.environ.get("HAYES_WEBHOOK_USERNAME", "").strip() or DEFAULT_WEBHOOK_USERNAME,
        avatar_url=os.environ.get("HAYES_WEBHOOK_AVATAR_URL", "").strip()
        or DEFAULT_WEBHOOK_AVATAR_URL,
    )
    state_file.parent.mkdir(parents=True, exist_ok=True)
    state_file.write_text(week)
    return f"posted reminder for week of {week} ({len(names)} unpaid)"


def main() -> None:
    parser = argparse.ArgumentParser(description="Post the weekly commission reminder")
    parser.add_argument(
        "--database", default=os.environ.get("HAYES_DATABASE_PATH", "data/hayes.sqlite3")
    )
    parser.add_argument("--state-file", default="/var/lib/hayes-bot/commission_reminder_last_week")
    parser.add_argument(
        "--force",
        action="store_true",
        help="post now regardless of day/time or whether this week was already posted",
    )
    args = parser.parse_args()
    exclude = {
        discord_id.strip()
        for discord_id in os.environ.get("HAYES_SARKAAR_DISCORD_IDS", "").split(",")
        if discord_id.strip()
    }
    print(
        run(
            database=Path(args.database),
            state_file=Path(args.state_file),
            webhook_url=os.environ.get("HAYES_REMINDER_WEBHOOK_URL", "").strip(),
            role_id=os.environ.get("HAYES_REMINDER_ROLE_ID", "").strip()
            or DEFAULT_REMINDER_ROLE_ID,
            exclude_discord_ids=exclude,
            now_ist=datetime.now().astimezone(IST),
            force=args.force,
        )
    )


if __name__ == "__main__":
    main()
