import json
import urllib.error
from unittest.mock import MagicMock, patch

import pytest

from hayes_bot.config import Settings
from hayes_bot.web.discord_oauth import (
    CURRENT_USER_URL,
    TOKEN_URL,
    USER_AGENT,
    DiscordOAuthError,
    build_authorization_url,
    exchange_code_for_token,
    fetch_discord_user,
)


def settings(**overrides) -> Settings:
    """Build a Settings instance isolated from the developer's local .env file."""
    defaults = {
        "discord_client_id": "client-123",
        "discord_client_secret": "secret-456",
        "discord_redirect_uri": "http://localhost:5000/callback",
        "flask_secret_key": "test-secret",
    }
    defaults.update(overrides)
    return Settings(_env_file=None, **defaults)


def mock_json_response(payload: dict) -> MagicMock:
    response = MagicMock()
    response.__enter__.return_value = response
    response.read.return_value = json.dumps(payload).encode("utf-8")
    return response


def test_build_authorization_url_requests_only_the_identify_scope() -> None:
    url = build_authorization_url(settings(), state="state-abc")

    assert url.startswith("https://discord.com/oauth2/authorize?")
    assert "client_id=client-123" in url
    assert "scope=identify" in url
    assert "state=state-abc" in url
    assert "guilds" not in url


def test_build_authorization_url_url_encodes_the_redirect_uri() -> None:
    url = build_authorization_url(settings(discord_redirect_uri="https://example.com/callback"))

    assert "redirect_uri=https%3A%2F%2Fexample.com%2Fcallback" in url


def test_build_authorization_url_omits_state_when_not_given() -> None:
    url = build_authorization_url(settings())

    assert "state=" not in url


def test_exchange_code_for_token_posts_form_encoded_body_with_basic_auth() -> None:
    mock_response = mock_json_response({"access_token": "token-abc", "token_type": "Bearer"})

    with patch(
        "hayes_bot.web.discord_oauth.urllib.request.urlopen", return_value=mock_response
    ) as urlopen:
        token = exchange_code_for_token("auth-code-1", settings())

    assert token == "token-abc"
    sent_request = urlopen.call_args[0][0]
    assert sent_request.full_url == TOKEN_URL
    assert sent_request.get_method() == "POST"
    assert sent_request.get_header("Content-type") == "application/x-www-form-urlencoded"
    assert sent_request.get_header("Authorization", "").startswith("Basic ")
    body = sent_request.data.decode("utf-8")
    assert "grant_type=authorization_code" in body
    assert "code=auth-code-1" in body


def test_exchange_code_for_token_sends_a_non_default_user_agent() -> None:
    """Discord's edge blocks the default urllib User-Agent with a bare 403 --
    confirmed directly against the real token endpoint, not simulated -- before
    any credentials or the authorization code are even checked. Regression test
    for that: `_call` must always override it, on every request it sends."""
    mock_response = mock_json_response({"access_token": "token-abc"})

    with patch(
        "hayes_bot.web.discord_oauth.urllib.request.urlopen", return_value=mock_response
    ) as urlopen:
        exchange_code_for_token("auth-code-1", settings())

    sent_request = urlopen.call_args[0][0]
    assert sent_request.get_header("User-agent") == USER_AGENT
    assert not sent_request.get_header("User-agent").lower().startswith("python-urllib")


def test_exchange_code_for_token_raises_on_missing_access_token() -> None:
    mock_response = mock_json_response({"token_type": "Bearer"})

    with patch("hayes_bot.web.discord_oauth.urllib.request.urlopen", return_value=mock_response):
        with pytest.raises(DiscordOAuthError, match="access_token"):
            exchange_code_for_token("auth-code-1", settings())


def test_exchange_code_for_token_raises_on_http_error() -> None:
    error = urllib.error.HTTPError(url=TOKEN_URL, code=400, msg="Bad Request", hdrs=None, fp=None)

    with patch("hayes_bot.web.discord_oauth.urllib.request.urlopen", side_effect=error):
        with pytest.raises(DiscordOAuthError, match="400"):
            exchange_code_for_token("bad-code", settings())


def test_fetch_discord_user_parses_id_and_username() -> None:
    mock_response = mock_json_response(
        {"id": "999111", "username": "sarkaar", "discriminator": "0"}
    )

    with patch(
        "hayes_bot.web.discord_oauth.urllib.request.urlopen", return_value=mock_response
    ) as urlopen:
        user = fetch_discord_user("token-abc")

    assert user.discord_id == "999111"
    assert user.username == "sarkaar"
    assert user.avatar is None
    sent_request = urlopen.call_args[0][0]
    assert sent_request.full_url == CURRENT_USER_URL
    assert sent_request.get_header("Authorization") == "Bearer token-abc"
    assert sent_request.get_header("User-agent") == USER_AGENT


def test_fetch_discord_user_parses_the_avatar_hash() -> None:
    mock_response = mock_json_response(
        {"id": "999111", "username": "sarkaar", "avatar": "abc123hash"}
    )

    with patch("hayes_bot.web.discord_oauth.urllib.request.urlopen", return_value=mock_response):
        user = fetch_discord_user("token-abc")

    assert user.avatar == "abc123hash"


def test_fetch_discord_user_raises_when_username_is_missing() -> None:
    mock_response = mock_json_response({"id": "999111"})

    with patch("hayes_bot.web.discord_oauth.urllib.request.urlopen", return_value=mock_response):
        with pytest.raises(DiscordOAuthError, match="username"):
            fetch_discord_user("token-abc")


def test_discord_calls_use_a_timeout() -> None:
    mock_response = mock_json_response({"access_token": "token-1"})

    with patch(
        "hayes_bot.web.discord_oauth.urllib.request.urlopen", return_value=mock_response
    ) as urlopen:
        exchange_code_for_token("auth-code-1", settings())

    assert urlopen.call_args.kwargs["timeout"] > 0


@pytest.mark.parametrize(
    "error", [urllib.error.URLError("connection refused"), TimeoutError("timed out")]
)
def test_exchange_code_for_token_wraps_network_errors(error: Exception) -> None:
    with patch("hayes_bot.web.discord_oauth.urllib.request.urlopen", side_effect=error):
        with pytest.raises(DiscordOAuthError, match="token exchange failed"):
            exchange_code_for_token("auth-code-1", settings())


def test_fetch_discord_user_raises_on_a_non_json_body() -> None:
    response = MagicMock()
    response.__enter__.return_value = response
    response.read.return_value = b"<html>Cloudflare</html>"

    with patch("hayes_bot.web.discord_oauth.urllib.request.urlopen", return_value=response):
        with pytest.raises(DiscordOAuthError, match="user lookup failed"):
            fetch_discord_user("access-token-1")
