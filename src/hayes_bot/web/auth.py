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

from hayes_bot.config import Settings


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


def is_admin(settings: Settings, discord_id: str) -> bool:
    """Whether `discord_id` is an administrator of the web app.

    Deliberately not stored anywhere, and not per-guild (the app is
    single-tenant now, not one bot instance serving many independent Discord
    servers): admin identity is a hardcoded allowlist in config
    (`Settings.sarkaar_discord_ids`), since something has to bootstrap the very
    first approver before there's anyone else to grant them access. Everyone
    else's access is gated by their `profiles` row's `status` instead (see
    `ReceiptStore.get_profile`), not by this function.
    """
    return discord_id in settings.sarkaar_discord_ids
