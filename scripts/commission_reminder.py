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
import json
import os
import urllib.request
from datetime import datetime
from pathlib import Path

from hayes_bot.storage import (
    COMMISSION_EXEMPT_ROLES,
    DEFAULT_WEEKLY_COMMISSION_CENTS,
    ReceiptStore,
)
from hayes_bot.workflow import IST, period_for_timestamp

REMINDER_HOUR_IST = 18
DEFAULT_ROLE_ID = "998649460705988688"
_DISCORD_MESSAGE_LIMIT = 2000
_POST_TIMEOUT_SECONDS = 15


def unpaid_staff_names(
    store: ReceiptStore, now_ist: datetime, *, exclude_discord_ids: set[str]
) -> list[str]:
    """In-game names of approved, non-exempt staff with this week's due unpaid."""
    window = period_for_timestamp(now_ist)
    period_id = store.create_period(window.starts_on.isoformat(), window.ends_on.isoformat())
    # Dues are otherwise only created when someone opens the site this week.
    store.ensure_commission_payments_for_period(
        period_id, amount_due_cents=DEFAULT_WEEKLY_COMMISSION_CENTS
    )
    names = []
    for row in store.list_commission_payments(period_id):
        if row["paid"] or row["waived"] or row["role"] in COMMISSION_EXEMPT_ROLES:
            continue
        if row["discord_id"] in exclude_discord_ids:
            continue
        profile = store.get_profile(row["discord_id"])
        if profile is None or profile["status"] != "approved":
            continue
        names.append(row["ingame_name"])
    return names


def build_message(role_id: str, unpaid_names: list[str]) -> str:
    mention = f"<@&{role_id}>"
    if not unpaid_names:
        return f"{mention} ✅ All commissions for this week are paid. Thank you!"
    header = (
        f"{mention} ⏰ Weekly commission is due **tonight by midnight IST**. "
        "Anything unpaid becomes fine-eligible from Monday 00:00.\n"
        f"Still pending ({len(unpaid_names)}):"
    )
    lines = [header]
    for index, name in enumerate(unpaid_names):
        line = f"• {name}"
        remaining = len(unpaid_names) - index
        # Leave room for the "...and N more" line inside Discord's limit.
        if len("\n".join([*lines, line])) > _DISCORD_MESSAGE_LIMIT - 30:
            lines.append(f"…and {remaining} more")
            break
        lines.append(line)
    return "\n".join(lines)


def post_to_discord(webhook_url: str, content: str, role_id: str) -> None:
    payload = {
        "content": content,
        # Only this one role may be pinged, whatever ends up in the message.
        "allowed_mentions": {"parse": [], "roles": [role_id]},
    }
    request = urllib.request.Request(
        webhook_url,
        data=json.dumps(payload).encode("utf-8"),
        method="POST",
        headers={
            "Content-Type": "application/json",
            # Discord's edge rejects urllib's default User-Agent.
            "User-Agent": "hayes-commission-reminder (https://www.hayesvip.shop, 1.0)",
        },
    )
    with urllib.request.urlopen(request, timeout=_POST_TIMEOUT_SECONDS) as response:
        if response.status not in (200, 204):
            raise RuntimeError(f"Discord webhook returned HTTP {response.status}")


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
    content = build_message(role_id, names)

    if not webhook_url:
        return f"HAYES_REMINDER_WEBHOOK_URL not set; would have posted:\n{content}"
    post_to_discord(webhook_url, content, role_id)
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
            role_id=os.environ.get("HAYES_REMINDER_ROLE_ID", "").strip() or DEFAULT_ROLE_ID,
            exclude_discord_ids=exclude,
            now_ist=datetime.now().astimezone(IST),
            force=args.force,
        )
    )


if __name__ == "__main__":
    main()
