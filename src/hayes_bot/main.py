"""Application entry point."""

from hayes_bot.config import Settings
from hayes_bot.discord.client import create_bot
from hayes_bot.logging_config import configure_logging


def main() -> None:
    settings = Settings()
    configure_logging(settings.hayes_log_level)
    bot = create_bot(settings)
    bot.run(settings.discord_bot_token, log_handler=None)


if __name__ == "__main__":
    main()