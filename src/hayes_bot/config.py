"""Environment-backed application configuration."""

from pydantic import AliasChoices, Field
from pydantic_settings import BaseSettings, SettingsConfigDict

# The staff role the commission reminder tags.
DEFAULT_REMINDER_ROLE_ID = "998649460705988688"

# Name and picture the staff-channel webhook posts under (overriding the
# webhook's own name, which only a channel admin can change in Discord).
DEFAULT_WEBHOOK_USERNAME = "Hayes Auto Body Shop"
DEFAULT_WEBHOOK_AVATAR_URL = "https://www.hayesvip.shop/static/favicon.png"


class Settings(BaseSettings):
    hayes_database_path: str = "data/hayes.sqlite3"

    # Web/OAuth login. Default to empty/localhost rather than requiring these,
    # so Settings() keeps working without them configured; `create_app`
    # enforces that they're actually set.
    discord_client_id: str = ""
    discord_client_secret: str = ""
    discord_redirect_uri: str = "http://localhost:5000/callback"
    flask_secret_key: str = ""

    # Comma-separated Discord user IDs that are always administrators of the web
    # app, regardless of the profiles table -- deliberately hardcoded in config
    # rather than grantable through the UI, since something has to bootstrap the
    # very first approver (there's no one else to approve them).
    hayes_sarkaar_discord_ids: str = ""

    # Reject any POST without the session's CSRF token. Only ever turned off
    # by tests that aren't about CSRF, so they can post forms directly.
    hayes_csrf_enabled: bool = True

    # Discord webhook for the staff channel: the Sunday commission reminder and
    # the Discord Hook panel post through it. Unset, the panel can't send.
    hayes_reminder_webhook_url: str = ""
    hayes_reminder_role_id: str = DEFAULT_REMINDER_ROLE_ID
    hayes_webhook_username: str = DEFAULT_WEBHOOK_USERNAME
    hayes_webhook_avatar_url: str = DEFAULT_WEBHOOK_AVATAR_URL

    # Shared secret the Google Forms Apps Script sends with each response.
    # Unset, the intake endpoint refuses everything.
    hayes_forms_webhook_secret: str = ""

    # Bot for DMing form applicants their result. The guild is the server the
    # bot searches to turn a typed Discord username into a user ID. Unset, no
    # DMs are sent and each response just says so.
    # Either HAYES_DISCORD_* or the plain DISCORD_* name works in the env.
    hayes_discord_bot_token: str = Field(
        "", validation_alias=AliasChoices("hayes_discord_bot_token", "discord_bot_token")
    )
    hayes_discord_guild_id: str = Field(
        "", validation_alias=AliasChoices("hayes_discord_guild_id", "discord_guild_id")
    )

    # Google Sheets sync. The service account's JSON key file, and the
    # spreadsheets to write into (a bare ID or the full URL). The employee
    # records go in the roster workbook unless HAYES_SHEET_RECORDS_ID is set;
    # employee history and the audit log go in HAYES_SHEET_HISTORY_ID.
    # Unset, the Sheets page just says it isn't configured.
    hayes_google_service_account_file: str = ""
    hayes_sheet_roster_id: str = ""
    hayes_sheet_commission_id: str = ""
    hayes_sheet_tow_id: str = ""
    hayes_sheet_records_id: str = ""
    hayes_sheet_history_id: str = ""

    model_config = SettingsConfigDict(
        env_file=".env",
        env_file_encoding="utf-8",
        extra="ignore",
    )

    @property
    def sarkaar_discord_ids(self) -> set[str]:
        return {
            discord_id.strip()
            for discord_id in self.hayes_sarkaar_discord_ids.split(",")
            if discord_id.strip()
        }
