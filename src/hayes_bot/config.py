"""Environment-backed application configuration."""

from pydantic import Field
from pydantic_settings import BaseSettings, SettingsConfigDict


class Settings(BaseSettings):
    discord_bot_token: str = Field(min_length=1)
    discord_guild_id: int
    discord_admin_role_id: int
    hayes_database_path: str = "data/hayes.sqlite3"
    hayes_timezone: str = "Asia/Kolkata"
    hayes_registered_channel_ids: str = ""
    hayes_reconcile_limit: int = Field(default=500, ge=1, le=5000)
    hayes_log_level: str = "INFO"
    hayes_reminder_user_id: int = 706477292737527829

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