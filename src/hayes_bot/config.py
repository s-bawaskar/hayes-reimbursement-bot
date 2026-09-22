"""Environment-backed application configuration."""

from pydantic import Field
from pydantic_settings import BaseSettings, SettingsConfigDict


class Settings(BaseSettings):
    discord_bot_token: str = Field(min_length=1)
    hayes_database_path: str = "data/hayes.sqlite3"
    hayes_timezone: str = "Asia/Kolkata"
    hayes_registered_channel_ids: str = ""
    hayes_reconcile_limit: int = Field(default=500, ge=1, le=5000)
    hayes_log_level: str = "INFO"

    # Web/OAuth login (Phase 3). Default to empty/localhost rather than requiring
    # these, so the bot process (which never touches the web app) keeps starting
    # without them configured; `create_app` enforces that they're actually set.
    discord_client_id: str = ""
    discord_client_secret: str = ""
    discord_redirect_uri: str = "http://localhost:5000/callback"
    flask_secret_key: str = ""

    # Comma-separated Discord user IDs that are always administrators of the web
    # app, regardless of the profiles table -- deliberately hardcoded in config
    # rather than grantable through the UI, since something has to bootstrap the
    # very first approver (there's no one else to approve them).
    hayes_sarkaar_discord_ids: str = ""

    model_config = SettingsConfigDict(
        env_file=".env",
        env_file_encoding="utf-8",
        extra="ignore",
    )

    @property
    def registered_channel_ids(self) -> set[str]:
        return {
            channel_id.strip()
            for channel_id in self.hayes_registered_channel_ids.split(",")
            if channel_id.strip()
        }

    @property
    def sarkaar_discord_ids(self) -> set[str]:
        return {
            discord_id.strip()
            for discord_id in self.hayes_sarkaar_discord_ids.split(",")
            if discord_id.strip()
        }