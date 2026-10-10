from hayes_bot.config import Settings


def test_bot_settings_accept_either_env_name(monkeypatch) -> None:
    monkeypatch.setenv("DISCORD_BOT_TOKEN", "tok-plain")
    monkeypatch.setenv("DISCORD_GUILD_ID", "111")
    plain = Settings(_env_file=None)
    assert (plain.hayes_discord_bot_token, plain.hayes_discord_guild_id) == ("tok-plain", "111")

    monkeypatch.setenv("HAYES_DISCORD_BOT_TOKEN", "tok-prefixed")
    assert Settings(_env_file=None).hayes_discord_bot_token == "tok-prefixed"
    assert Settings(hayes_discord_bot_token="kw", _env_file=None).hayes_discord_bot_token == "kw"
