from hayes_bot.storage import ReceiptStore
from hayes_bot.web import AuthenticatedUser, SessionUser, is_admin


def test_is_admin_is_true_only_for_a_granted_discord_id_and_guild(tmp_path) -> None:
    store = ReceiptStore(tmp_path / "hayes.sqlite3")
    store.add_admin("user-1", "guild-1", granted_by="owner-1")

    assert is_admin(store, "user-1", "guild-1") is True
    assert is_admin(store, "user-1", "guild-2") is False
    assert is_admin(store, "user-2", "guild-1") is False
    store.close()


def test_is_admin_is_false_with_no_admins_table_rows_at_all(tmp_path) -> None:
    store = ReceiptStore(tmp_path / "hayes.sqlite3")

    assert is_admin(store, "user-1", "guild-1") is False
    store.close()


def test_session_user_carries_the_authenticated_users_identity() -> None:
    authenticated = AuthenticatedUser(discord_id="user-1", username="Sarkaar")

    session = SessionUser.from_authenticated_user(authenticated)

    assert session.discord_id == "user-1"
    assert session.username == "Sarkaar"
