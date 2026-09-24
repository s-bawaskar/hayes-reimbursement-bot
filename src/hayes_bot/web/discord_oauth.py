"""Thin adapter that makes real HTTP calls to Discord's OAuth2 API.

This is where real network calls belong. The framework-neutral identity shape
it produces (`AuthenticatedUser`) lives in `web/auth.py` and is not redefined
here.

Uses the standard library's `urllib` rather than adding `requests`: two calls
(one Basic-Auth'd form POST, one Bearer-authenticated GET) don't need a
third-party HTTP client, and the rest of this codebase already avoids
dependencies beyond what a task strictly needs (no ORM, no async SQLite driver).

Endpoint shapes confirmed against Discord's OAuth2 docs as of this writing:
authorization lives at discord.com/oauth2/authorize; the token exchange at
discord.com/api/oauth2/token expects client credentials as HTTP Basic Auth
(not as body fields) alongside a form-encoded body; and /users/@me returns
`id`/`username`/`avatar` among other fields once authorized with the
`identify` scope.
"""

from __future__ import annotations

import json
import urllib.error
import urllib.parse
import urllib.request
from base64 import b64encode

from hayes_bot.config import Settings
from hayes_bot.web.auth import AuthenticatedUser

AUTHORIZE_URL = "https://discord.com/oauth2/authorize"
TOKEN_URL = "https://discord.com/api/oauth2/token"
CURRENT_USER_URL = "https://discord.com/api/users/@me"

# identify-only: user id + username, nothing about guild membership.
SCOPE = "identify"

# `urllib`'s default User-Agent ("Python-urllib/x.y") is blocked outright by
# Discord's edge (Cloudflare returns 403 before any of our credentials or the
# authorization code are even checked) -- confirmed directly against the real
# token endpoint, not a guess. Any descriptive, non-default value clears it.
USER_AGENT = "hayes-vip-reimbursement (web OAuth2 client)"

REQUEST_TIMEOUT_SECONDS = 10


class DiscordOAuthError(RuntimeError):
    """Raised when Discord's OAuth2 API returns something we can't use."""


def build_authorization_url(settings: Settings | None = None, *, state: str | None = None) -> str:
    """Build Discord's OAuth2 authorization URL for the `identify` scope only."""
    settings = settings or Settings()
    params = {
        "response_type": "code",
        "client_id": settings.discord_client_id,
        "redirect_uri": settings.discord_redirect_uri,
        "scope": SCOPE,
    }
    if state is not None:
        params["state"] = state
    return f"{AUTHORIZE_URL}?{urllib.parse.urlencode(params)}"


def exchange_code_for_token(code: str, settings: Settings | None = None) -> str:
    """POST an authorization code to Discord's token endpoint; return the access token."""
    settings = settings or Settings()
    body = urllib.parse.urlencode(
        {
            "grant_type": "authorization_code",
            "code": code,
            "redirect_uri": settings.discord_redirect_uri,
        }
    ).encode("utf-8")
    credentials = b64encode(
        f"{settings.discord_client_id}:{settings.discord_client_secret}".encode()
    ).decode("ascii")
    request = urllib.request.Request(
        TOKEN_URL,
        data=body,
        method="POST",
        headers={
            "Content-Type": "application/x-www-form-urlencoded",
            "Authorization": f"Basic {credentials}",
        },
    )
    payload = _call(request, what="token exchange")
    access_token = payload.get("access_token")
    if not access_token:
        raise DiscordOAuthError("Discord token response did not include an access_token")
    return str(access_token)


def fetch_discord_user(access_token: str) -> AuthenticatedUser:
    """GET Discord's /users/@me with a Bearer token; return an AuthenticatedUser."""
    request = urllib.request.Request(
        CURRENT_USER_URL,
        headers={"Authorization": f"Bearer {access_token}"},
    )
    payload = _call(request, what="user lookup")
    discord_id = payload.get("id")
    username = payload.get("username")
    if not discord_id or not username:
        raise DiscordOAuthError("Discord user response was missing id or username")
    avatar = payload.get("avatar")
    return AuthenticatedUser(
        discord_id=str(discord_id), username=str(username), avatar=str(avatar) if avatar else None
    )


def _call(request: urllib.request.Request, *, what: str) -> dict[str, object]:
    request.add_header("User-Agent", USER_AGENT)
    try:
        # Without a timeout a stalled Discord connection pins a gunicorn worker forever.
        with urllib.request.urlopen(request, timeout=REQUEST_TIMEOUT_SECONDS) as response:
            payload = json.loads(response.read())
    except urllib.error.HTTPError as error:
        raise DiscordOAuthError(f"Discord {what} failed with status {error.code}") from error
    except (urllib.error.URLError, TimeoutError, ValueError) as error:
        raise DiscordOAuthError(f"Discord {what} failed: {error}") from error
    if not isinstance(payload, dict):
        raise DiscordOAuthError(f"Discord {what} returned an unexpected response")
    return payload
