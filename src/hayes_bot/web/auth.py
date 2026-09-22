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
    user id. `avatar` is the raw hash Discord's API returns (None if they
    never set one), not a URL -- see `discord_avatar_url`.
    """

    discord_id: str
    username: str
    avatar: str | None = None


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
    avatar: str | None = None

    @classmethod
    def from_authenticated_user(cls, user: AuthenticatedUser) -> SessionUser:
        return cls(discord_id=user.discord_id, username=user.username, avatar=user.avatar)


def discord_avatar_url(discord_id: str, avatar_hash: str | None) -> str:
    """The CDN URL for a user's Discord avatar, or Discord's default if they
    never set one. Animated avatars (a hash starting with "a_") get the .gif
    extension so they still animate; everything else is .png.

    The default-avatar index formula is for the current (no-discriminator)
    username system, which is what every new Discord account uses now.
    """
    if avatar_hash:
        extension = "gif" if avatar_hash.startswith("a_") else "png"
        return f"https://cdn.discordapp.com/avatars/{discord_id}/{avatar_hash}.{extension}"
    try:
        default_index = (int(discord_id) >> 22) % 6
    except ValueError:
        # Real Discord IDs are always numeric snowflakes; this only guards
        # against non-numeric IDs in tests/fixtures.
        default_index = 0
    return f"https://cdn.discordapp.com/embed/avatars/{default_index}.png"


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
