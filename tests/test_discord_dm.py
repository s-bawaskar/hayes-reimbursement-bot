import pytest

from hayes_bot import discord_dm
from hayes_bot.discord_dm import DiscordDMError, decision_message, resolve_user_id


def test_a_typed_user_id_is_used_as_is() -> None:
    assert resolve_user_id("t", "g", user_id="706477292737527829", username="x") == "706477292737527829"


def test_a_malformed_user_id_is_refused() -> None:
    with pytest.raises(DiscordDMError, match="isn't a valid number"):
        resolve_user_id("t", "g", user_id="soonami4147", username="")


def test_username_is_looked_up_by_exact_match(monkeypatch) -> None:
    seen = {}

    def fake_call(token, method, path, body=None):
        seen["path"] = path
        return [
            {"user": {"id": "1", "username": "soonami41470"}},
            {"user": {"id": "2", "username": "Soonami4147"}},
        ]

    monkeypatch.setattr(discord_dm, "_call", fake_call)

    assert resolve_user_id("t", "99", user_id="", username="@soonami4147") == "2"
    assert "/guilds/99/members/search?query=soonami4147" in seen["path"]


def test_unknown_username_explains_itself(monkeypatch) -> None:
    monkeypatch.setattr(discord_dm, "_call", lambda *a, **k: [])
    with pytest.raises(DiscordDMError, match="no member named 'ghost'"):
        resolve_user_id("t", "99", user_id="", username="ghost")


def test_username_lookup_needs_a_server() -> None:
    with pytest.raises(DiscordDMError, match="no Discord server"):
        resolve_user_id("t", "", user_id="", username="someone")


def test_messages_carry_the_note_as_the_reason() -> None:
    text = decision_message("application", "Rejected", "Mujtaba Khan", "Need more playtime")
    assert "Mujtaba Khan" in text and "declined" in text and "Need more playtime" in text
    assert "Note from management" not in decision_message("application", "Accepted", "A", "")
