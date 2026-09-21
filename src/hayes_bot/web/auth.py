"""Framework-neutral OAuth-login identity and authorization core.

Mirrors `discord/processor.py`: plain dataclasses plus a thin function over
storage, with no Flask/requests/discord.py imports. The adapter that actually
builds a Discord OAuth2 authorization URL, exchanges a code for a token, calls
Discord's API for the user's identity, and signs a session cookie belongs to a
later phase -- this module only describes the shapes that adapter will produce
and consume, and how "is this person an admin" is answered without a live bot.
"""

from __future__ import annotations

from dataclasses import dataclass

from hayes_bot.storage import ReceiptStore


@dataclass(frozen=True)
class AuthenticatedUser:
    """What a successful Discord OAuth2 callback produces.

    `discord_id` is the same bare Discord snowflake already stored throughout
    the schema (`author_id`, `actor_id`, ...) -- there is no separate internal
    user id.
    """

    discord_id: str
    username: str


@dataclass(frozen=True)
class SessionUser:
    """Who's logged in right now; the minimal shape a signed session cookie holds.

    Kept separate from `AuthenticatedUser` even though the fields are identical
    today: `AuthenticatedUser` is the one-time result of an OAuth callback,
    while `SessionUser` is read back on every later request. Keeping them
    distinct lets a session gain its own concerns later (expiry, last-seen)
    without changing what an OAuth callback produces.
    """

    discord_id: str
    username: str

    @classmethod
    def from_authenticated_user(cls, user: AuthenticatedUser) -> SessionUser:
        return cls(discord_id=user.discord_id, username=user.username)


def is_admin(store: ReceiptStore, discord_id: str, guild_id: str) -> bool:
    """Whether `discord_id` is a granted admin for `guild_id`.

    The query itself lives on `ReceiptStore.is_admin`, matching every other
    authorization-relevant lookup (`get_guild_settings`, `get_registered_ticket`);
    this is a thin wrapper so callers in the web layer depend on `hayes_bot.web`
    rather than reaching into storage directly.
    """
    return store.is_admin(discord_id, guild_id)


def admin_guild_ids(store: ReceiptStore, discord_id: str) -> frozenset[str]:
    """Every guild_id `discord_id` is a granted admin for.

    Used for "does this person administer anything at all" page-level gating
    (the admin dashboard has no single guild in its URL); a specific action on a
    specific receipt still goes through `is_admin` with that receipt's own
    resolved guild, not this set.
    """
    return frozenset(store.list_admin_guild_ids(discord_id))
