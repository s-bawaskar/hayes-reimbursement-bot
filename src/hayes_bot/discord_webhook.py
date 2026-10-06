"""Messages posted to the staff Discord channel through its webhook.

Shared by the Sunday reminder timer (`scripts/commission_reminder.py`) and the
site's Discord Hook panel, so the automatic and the manual reminder say the
same thing and follow the same rules about who still owes.
"""

from __future__ import annotations

import json
import urllib.request
from collections.abc import Iterable
from datetime import date, datetime, timedelta

from hayes_bot.config import DEFAULT_WEBHOOK_AVATAR_URL, DEFAULT_WEBHOOK_USERNAME
from hayes_bot.storage import (
    COMMISSION_EXEMPT_ROLES,
    DEFAULT_WEEKLY_COMMISSION_CENTS,
    ReceiptStore,
)
from hayes_bot.workflow import period_for_timestamp

DISCORD_MESSAGE_LIMIT = 2000
_POST_TIMEOUT_SECONDS = 15


def post_message(
    webhook_url: str,
    content: str,
    *,
    role_ids: Iterable[str] = (),
    user_ids: Iterable[str] = (),
    username: str = DEFAULT_WEBHOOK_USERNAME,
    avatar_url: str = DEFAULT_WEBHOOK_AVATAR_URL,
) -> None:
    """Post one message. Only the given roles/users can be pinged by it,
    whatever else ends up in the text (no @everyone, no stray mentions)."""
    payload = {
        "content": content,
        "username": username,
        "avatar_url": avatar_url,
        "allowed_mentions": {
            "parse": [],
            "roles": list(role_ids),
            # Discord accepts at most 100 user IDs here.
            "users": list(user_ids)[:100],
        },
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


def split_lines(lines: list[str], limit: int = DISCORD_MESSAGE_LIMIT) -> list[str]:
    """Join lines into as few messages as fit Discord's length limit."""
    messages: list[str] = []
    current = ""
    for line in lines:
        candidate = f"{current}\n{line}" if current else line
        if len(candidate) > limit and current:
            messages.append(current)
            current = line[:limit]
        else:
            current = candidate[:limit]
    if current:
        messages.append(current)
    return messages


def _ensure_this_weeks_dues(store: ReceiptStore, now_ist: datetime) -> int:
    """This week's period id, with its dues created. They're otherwise only
    created when someone opens the site that week."""
    window = period_for_timestamp(now_ist)
    period_id = store.create_period(window.starts_on.isoformat(), window.ends_on.isoformat())
    store.ensure_commission_payments_for_period(
        period_id, amount_due_cents=DEFAULT_WEEKLY_COMMISSION_CENTS
    )
    return period_id


def unpaid_staff_names(
    store: ReceiptStore, now_ist: datetime, *, exclude_discord_ids: set[str]
) -> list[str]:
    """In-game names of approved, non-exempt staff with this week's due
    neither paid nor waived."""
    period_id = _ensure_this_weeks_dues(store, now_ist)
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


def reminder_message(role_id: str, unpaid_names: list[str]) -> str:
    """The Sunday reminder: tags the staff role, lists who hasn't paid."""
    # The role tag goes on its own line at the end, after a blank line.
    footer = f"\n\n<@&{role_id}>"
    if not unpaid_names:
        return f"✅ All commissions for this week are paid. Thank you!{footer}"
    header = (
        "⏰ Weekly commission is due **tonight by midnight IST**. "
        "Anything unpaid becomes fine-eligible from Monday 00:00.\n"
        f"Still pending ({len(unpaid_names)}):"
    )
    lines = [header]
    for index, name in enumerate(unpaid_names):
        line = f"• {name}"
        remaining = len(unpaid_names) - index
        # Leave room for the "...and N more" line inside Discord's limit.
        if len("\n".join([*lines, line])) > DISCORD_MESSAGE_LIMIT - 30 - len(footer):
            lines.append(f"…and {remaining} more")
            break
        lines.append(line)
    return "\n".join(lines) + footer


def _money(cents: int) -> str:
    return f"${cents / 100:,.0f}" if cents % 100 == 0 else f"${cents / 100:,.2f}"


def _week_label(starts_on: date, current_start: date) -> str:
    if starts_on == current_start:
        return "this week"
    if starts_on == current_start - timedelta(days=7):
        return "last week"
    return f"week of {starts_on.day} {starts_on:%b}"


def outstanding_by_staff(
    store: ReceiptStore, now_ist: datetime, *, exclude_discord_ids: set[str]
) -> list[dict[str, object]]:
    """Everyone who owes anything up to this week, with what for.

    One entry per staff member: `discord_id`, `name`, `total_cents`, and
    `parts` -- (week label, due cents, fine cents) per unpaid week, oldest
    first. Sorted by who owes the most.
    """
    _ensure_this_weeks_dues(store, now_ist)
    current_start = period_for_timestamp(now_ist).starts_on
    entries: dict[str, dict[str, object]] = {}
    for row in store.outstanding_commissions(
        through_starts_on=current_start.isoformat(), exclude_discord_ids=exclude_discord_ids
    ):
        entry = entries.setdefault(
            row["discord_id"],
            {
                "discord_id": row["discord_id"],
                "name": row["ingame_name"],
                "total_cents": 0,
                "parts": [],
            },
        )
        entry["total_cents"] += row["amount_due_cents"] + row["fine_cents"]
        entry["parts"].append(
            (
                _week_label(date.fromisoformat(row["starts_on"]), current_start),
                row["amount_due_cents"],
                row["fine_cents"],
            )
        )
    return sorted(entries.values(), key=lambda e: (-e["total_cents"], e["name"].lower()))


def unpaid_tag_messages(entries: list[dict[str, object]]) -> list[str]:
    """Messages tagging each person who owes, with their amount."""
    if not entries:
        return []
    lines = ["💰 **Commission still pending.** Please pay what you owe:"]
    for entry in entries:
        parts = []
        for label, due_cents, fine_cents in entry["parts"]:
            part = f"{label} {_money(due_cents)}"
            if fine_cents:
                part += f" + {_money(fine_cents)} fine"
            parts.append(part)
        lines.append(
            f"<@{entry['discord_id']}> — **{_money(entry['total_cents'])}** ({' · '.join(parts)})"
        )
    lines.append("Already paid? Ping a manager so it gets marked.")
    return split_lines(lines)
