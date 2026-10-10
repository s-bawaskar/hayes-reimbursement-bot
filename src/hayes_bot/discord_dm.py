"""Direct messages to form applicants through the Discord bot.

Unlike `discord_webhook` (which can only post into one channel), a DM needs a
bot token. The form collects a Discord username, and Discord only accepts a
numeric user ID, so `resolve_user_id` either takes an ID the applicant typed or
looks the username up among the server's members.

Uses `urllib` like the rest of the app. Every function here raises
`DiscordDMError` with a short human-readable reason, which the caller stores
next to the submission instead of failing the accept/reject itself.
"""

from __future__ import annotations

import json
import re
import urllib.error
import urllib.parse
import urllib.request

_API = "https://discord.com/api/v10"
_TIMEOUT_SECONDS = 8
# Discord's edge rejects urllib's default User-Agent.
_USER_AGENT = "DiscordBot (https://www.hayesvip.shop, 1.0)"

_SNOWFLAKE = re.compile(r"\d{15,21}")

# Discord error codes worth explaining in plain words.
_ERROR_MEANINGS = {
    50007: "they don't accept DMs from this server's members",
    10013: "that Discord user doesn't exist",
    50001: "the bot can't see that user",
}


class DiscordDMError(Exception):
    """A DM couldn't be sent; the message says why."""


def _call(token: str, method: str, path: str, body: dict | None = None):
    request = urllib.request.Request(
        f"{_API}{path}",
        data=json.dumps(body).encode("utf-8") if body is not None else None,
        method=method,
        headers={
            "Authorization": f"Bot {token}",
            "Content-Type": "application/json",
            "User-Agent": _USER_AGENT,
        },
    )
    try:
        with urllib.request.urlopen(request, timeout=_TIMEOUT_SECONDS) as response:
            raw = response.read()
            return json.loads(raw) if raw else None
    except urllib.error.HTTPError as error:
        try:
            code = json.loads(error.read()).get("code")
        except (ValueError, AttributeError):
            code = None
        reason = _ERROR_MEANINGS.get(code) or f"Discord returned HTTP {error.code}"
        if error.code == 401:
            reason = "the bot token was rejected"
        raise DiscordDMError(reason) from error
    except (urllib.error.URLError, TimeoutError) as error:
        raise DiscordDMError("couldn't reach Discord") from error


def normalise_username(value: str) -> str:
    """The bare username: no leading @, no legacy #0000, lower-cased."""
    value = value.strip().lstrip("@")
    value = re.sub(r"#\d{4}$", "", value)
    return value.lower()


def resolve_user_id(token: str, guild_id: str, *, user_id: str, username: str) -> str:
    """The numeric ID to DM: the typed one if it looks like one, else the
    server member whose username matches exactly."""
    user_id = user_id.strip()
    if user_id:
        if _SNOWFLAKE.fullmatch(user_id):
            return user_id
        raise DiscordDMError("the Discord User ID on the form isn't a valid number")
    wanted = normalise_username(username)
    if not wanted:
        raise DiscordDMError("the form has no Discord username or ID")
    if not guild_id:
        raise DiscordDMError("no Discord server is configured to look the username up in")
    query = urllib.parse.urlencode({"query": wanted, "limit": 10})
    members = _call(token, "GET", f"/guilds/{guild_id}/members/search?{query}") or []
    for member in members:
        if normalise_username(member.get("user", {}).get("username", "")) == wanted:
            return str(member["user"]["id"])
    raise DiscordDMError(f"no member named {wanted!r} found in the server")


def send_dm(token: str, user_id: str, content: str) -> None:
    channel = _call(token, "POST", "/users/@me/channels", {"recipient_id": user_id})
    _call(token, "POST", f"/channels/{channel['id']}/messages", {"content": content})


def decision_message(form_type: str, decision: str, name: str, note: str) -> str | None:
    """What the applicant is told, or None when there's nothing to say
    (a rejected contract, for instance, isn't something applicants are told)."""
    name = name.strip() or "there"
    reason = f"\n\nNote from management: {note.strip()}" if note.strip() else ""
    messages = {
        ("application", "Accepted"): (
            f"Hi {name}, your application to **Hayes Auto Body Shop** has been "
            "**accepted**. Welcome to the team! Management will reach out shortly "
            f"with the next steps.{reason}"
        ),
        ("application", "Rejected"): (
            f"Hi {name}, thank you for applying to **Hayes Auto Body Shop**. "
            "Unfortunately your application has been **declined** this time."
            f"{reason}"
        ),
        ("resignation", "Accepted"): (
            f"Hi {name}, your resignation from **Hayes Auto Body Shop** has been "
            f"**accepted**. Thank you for your time with us.{reason}"
        ),
        ("resignation", "Rejected"): (
            f"Hi {name}, your resignation from **Hayes Auto Body Shop** has **not "
            f"been accepted** at this time. Please speak to management.{reason}"
        ),
        ("contract", "Accepted"): (
            f"Hi {name}, your contract with **Hayes Auto Body Shop** has been "
            f"**accepted** and recorded.{reason}"
        ),
        ("contract", "Rejected"): (
            f"Hi {name}, your contract submission for **Hayes Auto Body Shop** "
            f"was **not accepted**. Please speak to management.{reason}"
        ),
    }
    return messages.get((form_type, decision))
