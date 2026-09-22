from hayes_bot.config import Settings
from hayes_bot.web import AuthenticatedUser, SessionUser, is_admin


def settings(**overrides) -> Settings:
    """Build a Settings instance isolated from the developer's local .env file."""
    defaults = {
        "discord_bot_token": "bot-token",
        "discord_client_id": "client-123",
        "discord_client_secret": "secret-456",
        "discord_redirect_uri": "http://localhost:5000/callback",
        "flask_secret_key": "test-secret",
    }
    defaults.update(overrides)
    return Settings(_env_file=None, **defaults)


def test_is_admin_is_true_only_for_a_hardcoded_sarkaar_discord_id() -> None:
    sarkaar_settings = settings(hayes_sarkaar_discord_ids="user-1")

    assert is_admin(sarkaar_settings, "user-1") is True
    assert is_admin(sarkaar_settings, "user-2") is False


def test_is_admin_supports_multiple_comma_separated_ids() -> None:
    sarkaar_settings = settings(hayes_sarkaar_discord_ids="user-1, user-2")

    assert is_admin(sarkaar_settings, "user-1") is True
    assert is_admin(sarkaar_settings, "user-2") is True
    assert is_admin(sarkaar_settings, "user-3") is False


def test_is_admin_is_false_when_no_sarkaar_ids_are_configured() -> None:
    assert is_admin(settings(), "user-1") is False


def test_session_user_carries_the_authenticated_users_identity() -> None:
    authenticated = AuthenticatedUser(discord_id="user-1", username="Sarkaar")

    session = SessionUser.from_authenticated_user(authenticated)

    assert session.discord_id == "user-1"
    assert session.username == "Sarkaar"
