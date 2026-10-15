import re
from datetime import datetime
from pathlib import Path
from unittest.mock import patch

import pytest

from hayes_bot.config import Settings
from hayes_bot.storage import ReceiptStore
from hayes_bot.web.app import _parse_dollars_to_cents, create_app
from hayes_bot.web.auth import AuthenticatedUser
from hayes_bot.web.discord_oauth import DiscordOAuthError
from hayes_bot.workflow import IST


def settings(**overrides) -> Settings:
    """Build a Settings instance isolated from the developer's local .env file."""
    defaults = {
        "discord_client_id": "client-123",
        "discord_client_secret": "secret-456",
        "discord_redirect_uri": "http://localhost:5000/callback",
        "flask_secret_key": "test-secret",
        # Tests post forms directly; the CSRF check has its own tests below.
        "hayes_csrf_enabled": False,
    }
    defaults.update(overrides)
    return Settings(_env_file=None, **defaults)


def make_store(tmp_path) -> ReceiptStore:
    return ReceiptStore(tmp_path / "hayes.sqlite3")


def approve_profile(
    store: ReceiptStore,
    discord_id: str = "user-1",
    *,
    username: str = "Sarkaar",
    ingame_name: str = "Test Character",
    cid: str = "1001",
) -> None:
    """Create an already-approved profile directly, for tests that aren't
    specifically exercising the sign-up/approval flow itself."""
    store.create_profile(
        discord_id, username=username, ingame_name=ingame_name, cid=cid, status="approved"
    )


def logged_in_client(client, discord_id: str = "user-1", username: str = "Sarkaar"):
    login_response = client.get("/login")
    with client.session_transaction() as flask_session:
        state = flask_session["oauth_state"]
    with (
        patch("hayes_bot.web.app.exchange_code_for_token", return_value="token-abc"),
        patch(
            "hayes_bot.web.app.fetch_discord_user",
            return_value=AuthenticatedUser(discord_id=discord_id, username=username),
        ),
    ):
        callback_response = client.get(f"/callback?code=auth-code-1&state={state}")
    return login_response, callback_response


def set_logged_in_session(client, discord_id: str = "user-1", username: str = "Sarkaar") -> None:
    """Put a SessionUser directly into the session cookie, skipping real OAuth."""
    with client.session_transaction() as flask_session:
        flask_session["user"] = {"discord_id": discord_id, "username": username}


def test_create_app_requires_a_flask_secret_key(tmp_path) -> None:
    try:
        create_app(settings(flask_secret_key=""), make_store(tmp_path))
    except ValueError as error:
        assert "FLASK_SECRET_KEY" in str(error)
    else:
        raise AssertionError("Expected create_app to reject a blank FLASK_SECRET_KEY")


def test_healthz_reports_ok_without_requiring_login(tmp_path) -> None:
    app = create_app(settings(), make_store(tmp_path))
    client = app.test_client()

    response = client.get("/healthz")

    assert response.status_code == 200
    assert response.get_json() == {"status": "ok"}


def test_healthz_reports_503_when_the_database_is_unreachable(tmp_path) -> None:
    store = make_store(tmp_path)
    app = create_app(settings(), store)
    client = app.test_client()
    store.close()  # simulate a broken/unreachable database connection

    response = client.get("/healthz")

    assert response.status_code == 503
    assert response.get_json()["status"] == "error"


def test_login_redirects_to_discords_authorization_url(tmp_path) -> None:
    app = create_app(settings(), make_store(tmp_path))
    client = app.test_client()

    response = client.get("/login")

    assert response.status_code == 302
    assert response.location.startswith("https://discord.com/oauth2/authorize?")


def test_login_stores_a_state_value_in_the_session(tmp_path) -> None:
    app = create_app(settings(), make_store(tmp_path))
    client = app.test_client()

    response = client.get("/login")

    with client.session_transaction() as flask_session:
        state = flask_session["oauth_state"]
    assert state is not None
    assert f"state={state}" in response.location


def test_callback_with_matching_state_logs_the_user_in(tmp_path) -> None:
    app = create_app(settings(), make_store(tmp_path))
    client = app.test_client()

    _, callback_response = logged_in_client(client)

    assert callback_response.status_code == 302
    assert callback_response.location == "/"
    with client.session_transaction() as flask_session:
        assert flask_session["user"] == {
            "discord_id": "user-1",
            "username": "Sarkaar",
            "avatar": None,
        }


def test_callback_makes_the_session_permanent_so_it_survives_browser_restarts(
    tmp_path,
) -> None:
    app = create_app(settings(), make_store(tmp_path))
    client = app.test_client()

    logged_in_client(client)

    with client.session_transaction() as flask_session:
        assert flask_session.permanent is True


def test_callback_rejects_a_missing_state(tmp_path) -> None:
    app = create_app(settings(), make_store(tmp_path))
    client = app.test_client()
    client.get("/login")

    response = client.get("/callback?code=auth-code-1")

    assert response.status_code == 400


def test_callback_rejects_a_mismatched_state(tmp_path) -> None:
    app = create_app(settings(), make_store(tmp_path))
    client = app.test_client()
    client.get("/login")

    response = client.get("/callback?code=auth-code-1&state=not-the-real-state")

    assert response.status_code == 400


def test_logout_clears_the_session(tmp_path) -> None:
    app = create_app(settings(), make_store(tmp_path))
    client = app.test_client()
    logged_in_client(client)

    assert client.get("/logout").status_code == 405
    logout_response = client.post("/logout")
    assert logout_response.status_code == 302

    protected_response = client.get("/")
    assert protected_response.status_code == 302
    assert protected_response.location == "/login"


def test_protected_route_redirects_to_login_when_not_authenticated(tmp_path) -> None:
    app = create_app(settings(), make_store(tmp_path))
    client = app.test_client()

    response = client.get("/")

    assert response.status_code == 302
    assert response.location == "/login"


def test_submit_form_requires_login(tmp_path) -> None:
    app = create_app(settings(), make_store(tmp_path))
    client = app.test_client()

    response = client.get("/submit")

    assert response.status_code == 302
    assert response.location == "/login"


def test_nav_shows_the_users_discord_avatar_and_profile_role(tmp_path) -> None:
    store = make_store(tmp_path)
    approve_profile(store, "user-1", ingame_name="Dmitri Sarkaar")
    store.set_profile_role("user-1", "Manager", actor_id="test-setup")
    app = create_app(settings(), store)
    client = app.test_client()
    with client.session_transaction() as flask_session:
        flask_session["user"] = {
            "discord_id": "user-1",
            "username": "the.sid",
            "avatar": "abc123hash",
        }

    response = client.get("/")

    assert response.status_code == 200
    assert b"https://cdn.discordapp.com/avatars/user-1/abc123hash.png" in response.data
    assert b"Manager" in response.data
    store.close()


def test_nav_falls_back_to_a_default_avatar_when_none_is_set(tmp_path) -> None:
    store = make_store(tmp_path)
    approve_profile(store, "999111", ingame_name="Dmitri Sarkaar")
    app = create_app(settings(), store)
    client = app.test_client()
    set_logged_in_session(client, discord_id="999111")

    response = client.get("/")

    assert response.status_code == 200
    assert b"https://cdn.discordapp.com/embed/avatars/" in response.data
    store.close()


# --- profile completion / approval gate -------------------------------------


def test_complete_profile_form_requires_login(tmp_path) -> None:
    app = create_app(settings(), make_store(tmp_path))
    client = app.test_client()

    response = client.get("/complete-profile")

    assert response.status_code == 302
    assert response.location == "/login"


def test_logged_in_user_with_no_profile_is_redirected_to_complete_it(tmp_path) -> None:
    app = create_app(settings(), make_store(tmp_path))
    client = app.test_client()
    set_logged_in_session(client)

    response = client.get("/")

    assert response.status_code == 302
    assert response.location == "/complete-profile"


def test_complete_profile_creates_a_pending_profile_by_default(tmp_path) -> None:
    store = make_store(tmp_path)
    app = create_app(settings(), store)
    client = app.test_client()
    set_logged_in_session(client, discord_id="user-1", username="Sarkaar")

    response = client.post(
        "/complete-profile", data={"ingame_name": "Dmitri Sarkaar", "cid": "2501"}
    )

    assert response.status_code == 302
    assert response.location == "/pending-approval"
    profile = store.get_profile("user-1")
    assert profile is not None
    assert profile["ingame_name"] == "Dmitri Sarkaar"
    assert profile["cid"] == "2501"
    assert profile["status"] == "pending"
    store.close()


def test_complete_profile_auto_approves_a_hardcoded_sarkaar_admin(tmp_path) -> None:
    store = make_store(tmp_path)
    app = create_app(settings(hayes_sarkaar_discord_ids="user-1"), store)
    client = app.test_client()
    set_logged_in_session(client, discord_id="user-1")

    response = client.post(
        "/complete-profile", data={"ingame_name": "Dmitri Sarkaar", "cid": "2501"}
    )

    assert response.status_code == 302
    assert response.location == "/"
    assert store.get_profile("user-1")["status"] == "approved"
    store.close()


def test_complete_profile_redirects_away_once_a_profile_already_exists(tmp_path) -> None:
    store = make_store(tmp_path)
    approve_profile(store, "user-1")
    app = create_app(settings(), store)
    client = app.test_client()
    set_logged_in_session(client)

    response = client.get("/complete-profile")

    assert response.status_code == 302
    assert response.location == "/"
    store.close()


def test_pending_profile_is_redirected_to_pending_approval(tmp_path) -> None:
    store = make_store(tmp_path)
    store.create_profile(
        "user-1", username="Sarkaar", ingame_name="Dmitri Sarkaar", cid="2501", status="pending"
    )
    app = create_app(settings(), store)
    client = app.test_client()
    set_logged_in_session(client)

    response = client.get("/submit")

    assert response.status_code == 302
    assert response.location == "/pending-approval"
    store.close()


def test_disabled_profile_is_also_redirected_to_pending_approval(tmp_path) -> None:
    store = make_store(tmp_path)
    store.create_profile(
        "user-1", username="Sarkaar", ingame_name="Dmitri Sarkaar", cid="2501", status="disabled"
    )
    app = create_app(settings(), store)
    client = app.test_client()
    set_logged_in_session(client)

    response = client.get("/my-submissions")

    assert response.status_code == 302
    assert response.location == "/pending-approval"
    store.close()


def test_pending_approval_page_shows_disabled_messaging_for_a_disabled_profile(tmp_path) -> None:
    store = make_store(tmp_path)
    store.create_profile(
        "user-1", username="Sarkaar", ingame_name="Dmitri Sarkaar", cid="2501", status="disabled"
    )
    app = create_app(settings(), store)
    client = app.test_client()
    set_logged_in_session(client)

    response = client.get("/pending-approval")

    assert response.status_code == 200
    assert b"Access Disabled" in response.data
    store.close()


def test_pending_approval_redirects_home_once_the_profile_is_approved(tmp_path) -> None:
    store = make_store(tmp_path)
    approve_profile(store, "user-1")
    app = create_app(settings(), store)
    client = app.test_client()
    set_logged_in_session(client)

    response = client.get("/pending-approval")

    assert response.status_code == 302
    assert response.location == "/"
    store.close()


def test_require_staff_access_does_not_require_an_approved_profile(tmp_path) -> None:
    """A hardcoded Sarkaar admin must be able to reach /staff to approve people
    (including themselves) even before their own profile is approved --
    otherwise the very first admin could never bootstrap anyone."""
    store = make_store(tmp_path)
    app = create_app(settings(hayes_sarkaar_discord_ids="admin-1"), store)
    client = app.test_client()
    set_logged_in_session(client, discord_id="admin-1")

    response = client.get("/staff")

    assert response.status_code == 200
    store.close()


# --- receipt submission -------------------------------------------------


def test_get_submit_form_renders_for_an_approved_user(tmp_path) -> None:
    store = make_store(tmp_path)
    approve_profile(store, "user-1")
    app = create_app(settings(), store)
    client = app.test_client()
    set_logged_in_session(client)

    response = client.get("/submit")

    assert response.status_code == 200
    store.close()


def test_post_submit_auto_approves_a_clean_eligible_receipt(tmp_path) -> None:
    store = make_store(tmp_path)
    approve_profile(store, "user-1")
    app = create_app(settings(), store)
    client = app.test_client()
    set_logged_in_session(client, discord_id="user-1", username="Sarkaar")

    response = client.post("/submit", data={"content": "Repairs: Door x1\nDiscount: -100%"})

    assert response.status_code == 302
    result = client.get(response.location)
    assert result.status_code == 200
    assert b"Approved" in result.data

    receipts = store.list_receipts_by_submitter("user-1")
    assert len(receipts) == 1
    assert receipts[0]["status"] == "approved"
    assert receipts[0]["contribution_cents"] > 0
    store.close()


def test_post_submit_queues_a_review_required_receipt_at_zero(tmp_path) -> None:
    store = make_store(tmp_path)
    approve_profile(store, "user-1")
    app = create_app(settings(), store)
    client = app.test_client()
    set_logged_in_session(client)

    response = client.post("/submit", data={"content": "no percentage or repairs line here"})

    assert response.status_code == 302
    result = client.get(response.location)
    assert result.status_code == 200
    assert b"Queued for Review" in result.data

    receipts = store.list_receipts_by_submitter("user-1")
    assert receipts[0]["status"] == "review_required"
    assert receipts[0]["contribution_cents"] == 0
    store.close()


def test_post_submit_requires_receipt_text(tmp_path) -> None:
    store = make_store(tmp_path)
    approve_profile(store, "user-1")
    app = create_app(settings(), store)
    client = app.test_client()
    set_logged_in_session(client)

    response = client.post("/submit", data={"content": "  "})

    assert response.status_code == 400
    assert store.list_receipts_by_submitter("user-1") == []
    store.close()


def test_my_submissions_only_shows_the_logged_in_users_receipts(tmp_path) -> None:
    store = make_store(tmp_path)
    approve_profile(store, "user-1", username="Sarkaar")
    approve_profile(store, "user-2", username="Someone Else")
    app = create_app(settings(), store)
    client = app.test_client()

    set_logged_in_session(client, discord_id="user-1", username="Sarkaar")
    client.post("/submit", data={"content": "Repairs: Door x1\nDiscount: -100%"})

    set_logged_in_session(client, discord_id="user-2", username="Someone Else")
    client.post("/submit", data={"content": "Repairs: Window x1\nDiscount: -100%"})

    response = client.get("/my-submissions")

    assert response.status_code == 200
    # header row + this user's one receipt row + its expandable detail row
    assert response.data.count(b"<tr") == 3
    assert len(store.list_receipts_by_submitter("user-1")) == 1
    assert len(store.list_receipts_by_submitter("user-2")) == 1
    store.close()


def test_my_submissions_shows_paid_badge_and_reimbursed_total_after_a_payout(
    tmp_path,
) -> None:
    store = make_store(tmp_path)
    approve_profile(store, "user-1")
    app = create_app(settings(hayes_sarkaar_discord_ids="admin-1"), store)
    client = app.test_client()

    set_logged_in_session(client, discord_id="user-1")
    client.post("/submit", data={"content": "Repairs: Door x1\nDiscount: -100%"})
    receipt = store.list_receipts_by_submitter("user-1")[0]

    set_logged_in_session(client, discord_id="admin-1")
    client.post("/admin/submitter/user-1/payout", data={"note": "Cash handoff"})

    set_logged_in_session(client, discord_id="user-1")
    response = client.get("/my-submissions")

    assert response.status_code == 200
    expected_total = f"${receipt['contribution_cents'] / 100:.2f}".encode()
    # Total Reimbursed card + the receipt's own Amount column + the payout history row
    assert response.data.count(expected_total) == 3
    assert b"Paid" in response.data
    assert b"Payout History" in response.data
    assert b"Cash handoff" in response.data
    store.close()


def test_my_submissions_moves_a_paid_receipt_out_of_the_unpaid_tab_count(tmp_path) -> None:
    store = make_store(tmp_path)
    approve_profile(store, "user-1")
    app = create_app(settings(hayes_sarkaar_discord_ids="admin-1"), store)
    client = app.test_client()

    set_logged_in_session(client, discord_id="user-1")
    client.post("/submit", data={"content": "Repairs: Door x1\nDiscount: -100%"})

    set_logged_in_session(client, discord_id="admin-1")
    client.post("/admin/submitter/user-1/payout", data={})

    set_logged_in_session(client, discord_id="user-1")
    response = client.get("/my-submissions")

    assert response.status_code == 200
    assert b"Unpaid (0)" in response.data
    assert b"Paid (1)" in response.data
    store.close()


def test_my_submissions_shows_the_rejection_reason_and_reviewer(tmp_path) -> None:
    store = make_store(tmp_path)
    approve_profile(store, "user-1")
    approve_profile(store, "admin-1", ingame_name="The Reviewer")
    app = create_app(settings(hayes_sarkaar_discord_ids="admin-1"), store)
    client = app.test_client()

    set_logged_in_session(client, discord_id="user-1")
    client.post("/submit", data={"content": "Repairs: Door x1\nDiscount: -100%"})
    receipt = store.list_receipts_by_submitter("user-1")[0]

    set_logged_in_session(client, discord_id="admin-1")
    client.post(f"/admin/reject/{receipt['id']}", data={"reason": "Duplicate submission"})

    set_logged_in_session(client, discord_id="user-1")
    response = client.get("/my-submissions")

    assert response.status_code == 200
    assert b"The Reviewer" in response.data
    assert b"Duplicate submission" in response.data
    store.close()


def test_my_submissions_shows_zero_reimbursed_before_any_payout(tmp_path) -> None:
    store = make_store(tmp_path)
    approve_profile(store, "user-1")
    app = create_app(settings(), store)
    client = app.test_client()
    set_logged_in_session(client, discord_id="user-1")
    client.post("/submit", data={"content": "Repairs: Door x1\nDiscount: -100%"})
    receipt = store.list_receipts_by_submitter("user-1")[0]

    response = client.get("/my-submissions")

    assert response.status_code == 200
    assert b"$0.00" in response.data  # Total Reimbursed, before any payout
    expected_outstanding = f"${receipt['contribution_cents'] / 100:.2f}".encode()
    assert expected_outstanding in response.data  # Outstanding card
    assert b"Payout History" not in response.data
    store.close()


def test_submission_result_hides_another_users_receipt(tmp_path) -> None:
    store = make_store(tmp_path)
    approve_profile(store, "user-1")
    approve_profile(store, "user-2", username="Someone Else")
    app = create_app(settings(), store)
    client = app.test_client()

    set_logged_in_session(client, discord_id="user-1", username="Sarkaar")
    submit_response = client.post(
        "/submit", data={"content": "Repairs: Door x1\nDiscount: -100%"}
    )
    confirmation_url = submit_response.location

    set_logged_in_session(client, discord_id="user-2", username="Someone Else")
    response = client.get(confirmation_url)

    assert response.status_code == 404
    store.close()


# --- admin: receipt review ------------------------------------------------


def test_admin_dashboard_requires_login(tmp_path) -> None:
    app = create_app(settings(), make_store(tmp_path))
    client = app.test_client()

    response = client.get("/admin")

    assert response.status_code == 302
    assert response.location == "/login"


def test_admin_dashboard_rejects_a_logged_in_non_admin(tmp_path) -> None:
    app = create_app(settings(), make_store(tmp_path))
    client = app.test_client()
    set_logged_in_session(client, discord_id="user-1")

    response = client.get("/admin")

    assert response.status_code == 403


def test_admin_dashboard_allows_a_manager_ranked_profile(tmp_path) -> None:
    store = make_store(tmp_path)
    approve_profile(store, "manager-1", ingame_name="A Manager")
    store.set_profile_role("manager-1", "Manager", actor_id="test-setup")
    app = create_app(settings(), store)
    client = app.test_client()
    set_logged_in_session(client, discord_id="manager-1")

    response = client.get("/admin")

    assert response.status_code == 200
    store.close()


def test_admin_dashboard_allows_a_boss_ranked_profile(tmp_path) -> None:
    store = make_store(tmp_path)
    approve_profile(store, "boss-1", ingame_name="A Boss")
    store.set_profile_role("boss-1", "Boss", actor_id="test-setup")
    app = create_app(settings(), store)
    client = app.test_client()
    set_logged_in_session(client, discord_id="boss-1")

    response = client.get("/admin")

    assert response.status_code == 200
    store.close()


def test_admin_dashboard_lists_every_submitter_with_a_receipt_count(tmp_path) -> None:
    store = make_store(tmp_path)
    approve_profile(store, "user-1", username="Sarkaar", ingame_name="First Person", cid="1001")
    approve_profile(
        store, "user-2", username="Someone Else", ingame_name="Second Person", cid="2002"
    )
    app = create_app(settings(hayes_sarkaar_discord_ids="admin-1"), store)
    client = app.test_client()

    set_logged_in_session(client, discord_id="user-1")
    client.post("/submit", data={"content": "Repairs: Door x1\nDiscount: -100%"})
    set_logged_in_session(client, discord_id="user-2")
    client.post("/submit", data={"content": "Repairs: Window x1\nDiscount: -100%"})

    set_logged_in_session(client, discord_id="admin-1")
    response = client.get("/admin")

    assert response.status_code == 200
    assert b"First Person" in response.data
    assert b"Second Person" in response.data
    assert b'/admin/submitter/user-1"' in response.data
    assert b'/admin/submitter/user-2"' in response.data
    store.close()


def test_admin_dashboard_shows_each_submitters_outstanding_amount(tmp_path) -> None:
    store = make_store(tmp_path)
    approve_profile(store, "user-1", ingame_name="First Person")
    app = create_app(settings(hayes_sarkaar_discord_ids="admin-1"), store)
    client = app.test_client()

    set_logged_in_session(client, discord_id="user-1")
    client.post("/submit", data={"content": "Repairs: Door x1\nDiscount: -100%"})
    receipt = store.list_receipts_by_submitter("user-1")[0]

    set_logged_in_session(client, discord_id="admin-1")
    response = client.get("/admin")

    assert response.status_code == 200
    expected = f"${receipt['contribution_cents'] / 100:.2f} outstanding".encode()
    assert expected in response.data
    store.close()


def test_admin_dashboard_hides_outstanding_for_a_submitter_already_paid_in_full(
    tmp_path,
) -> None:
    store = make_store(tmp_path)
    approve_profile(store, "user-1", ingame_name="First Person")
    app = create_app(settings(hayes_sarkaar_discord_ids="admin-1"), store)
    client = app.test_client()

    set_logged_in_session(client, discord_id="user-1")
    client.post("/submit", data={"content": "Repairs: Door x1\nDiscount: -100%"})

    set_logged_in_session(client, discord_id="admin-1")
    client.post("/admin/submitter/user-1/payout", data={})
    response = client.get("/admin")

    assert response.status_code == 200
    assert b"outstanding" not in response.data
    store.close()


def test_admin_submitter_page_requires_login(tmp_path) -> None:
    app = create_app(settings(), make_store(tmp_path))
    client = app.test_client()

    response = client.get("/admin/submitter/user-1")

    assert response.status_code == 302
    assert response.location == "/login"


def test_admin_submitter_page_rejects_a_logged_in_non_admin(tmp_path) -> None:
    app = create_app(settings(), make_store(tmp_path))
    client = app.test_client()
    set_logged_in_session(client, discord_id="user-1")

    response = client.get("/admin/submitter/user-1")

    assert response.status_code == 403


def test_admin_submitter_page_404s_for_a_submitter_with_no_receipts(tmp_path) -> None:
    store = make_store(tmp_path)
    app = create_app(settings(hayes_sarkaar_discord_ids="admin-1"), store)
    client = app.test_client()
    set_logged_in_session(client, discord_id="admin-1")

    response = client.get("/admin/submitter/nobody")

    assert response.status_code == 404
    store.close()


def test_admin_submitter_page_shows_receipts_and_expandable_details(tmp_path) -> None:
    store = make_store(tmp_path)
    approve_profile(store, "user-1", ingame_name="First Person", cid="1001")
    app = create_app(settings(hayes_sarkaar_discord_ids="admin-1"), store)
    client = app.test_client()

    set_logged_in_session(client, discord_id="user-1")
    client.post("/submit", data={"content": "Repairs: Door x1\nDiscount: -100%"})

    set_logged_in_session(client, discord_id="admin-1")
    response = client.get("/admin/submitter/user-1")

    assert response.status_code == 200
    assert b"First Person" in response.data
    assert b"Repairs: Door x1" in response.data  # full receipt text, in the expandable detail
    assert b"IST" in response.data  # the submitted-at timestamp, rendered in IST
    store.close()


def test_admin_reject_reverses_an_approved_receipts_contribution(tmp_path) -> None:
    store = make_store(tmp_path)
    approve_profile(store, "user-1")
    app = create_app(settings(hayes_sarkaar_discord_ids="admin-1"), store)
    client = app.test_client()

    set_logged_in_session(client, discord_id="user-1")
    client.post("/submit", data={"content": "Repairs: Door x1\nDiscount: -100%"})
    receipt = store.list_receipts_by_submitter("user-1")[0]
    assert receipt["status"] == "approved"
    assert receipt["contribution_cents"] > 0

    set_logged_in_session(client, discord_id="admin-1")
    response = client.post(
        f"/admin/reject/{receipt['id']}", data={"reason": "Duplicate submission"}
    )

    assert response.status_code == 302
    assert response.location == "/admin/submitter/user-1"
    reversed_receipt = store.get_receipt_by_id(receipt["id"])
    assert reversed_receipt["status"] == "rejected"
    assert reversed_receipt["contribution_cents"] == 0
    audit = store._connection.execute(
        "SELECT event_type, actor_id, details_json FROM audit_events "
        "WHERE receipt_id = ? ORDER BY id DESC",
        (receipt["id"],),
    ).fetchone()
    assert audit["event_type"] == "receipt_rejected"
    assert audit["actor_id"] == "admin-1"
    assert "Duplicate submission" in audit["details_json"]
    store.close()


def test_admin_reject_requires_a_reason(tmp_path) -> None:
    store = make_store(tmp_path)
    approve_profile(store, "user-1")
    app = create_app(settings(hayes_sarkaar_discord_ids="admin-1"), store)
    client = app.test_client()

    set_logged_in_session(client, discord_id="user-1")
    client.post("/submit", data={"content": "Repairs: Door x1\nDiscount: -100%"})
    receipt = store.list_receipts_by_submitter("user-1")[0]

    set_logged_in_session(client, discord_id="admin-1")
    response = client.post(f"/admin/reject/{receipt['id']}", data={"reason": "   "})

    assert response.status_code == 400
    unchanged = store.get_receipt_by_id(receipt["id"])
    assert unchanged["status"] == "approved"
    store.close()


def test_admin_reject_rejects_an_already_rejected_receipt(tmp_path) -> None:
    store = make_store(tmp_path)
    approve_profile(store, "user-1")
    app = create_app(settings(hayes_sarkaar_discord_ids="admin-1"), store)
    client = app.test_client()

    set_logged_in_session(client, discord_id="user-1")
    client.post("/submit", data={"content": "Repairs: Door x1\nDiscount: -100%"})
    receipt = store.list_receipts_by_submitter("user-1")[0]

    set_logged_in_session(client, discord_id="admin-1")
    client.post(f"/admin/reject/{receipt['id']}", data={"reason": "Duplicate"})
    response = client.post(f"/admin/reject/{receipt['id']}", data={"reason": "Again"})

    assert response.status_code == 400
    store.close()


def test_admin_reject_closes_out_a_review_required_receipt(tmp_path) -> None:
    store = make_store(tmp_path)
    approve_profile(store, "user-1")
    app = create_app(settings(hayes_sarkaar_discord_ids="admin-1"), store)
    client = app.test_client()

    set_logged_in_session(client, discord_id="user-1")
    client.post("/submit", data={"content": "no percentage or repairs line here"})
    receipt = store.list_receipts_by_submitter("user-1")[0]
    assert receipt["status"] == "review_required"

    set_logged_in_session(client, discord_id="admin-1")
    response = client.post(
        f"/admin/reject/{receipt['id']}", data={"reason": "Not a real receipt"}
    )

    assert response.status_code == 302
    assert store.get_receipt_by_id(receipt["id"])["status"] == "rejected"
    store.close()


def test_admin_submitter_page_shows_review_reason_and_actions(tmp_path) -> None:
    store = make_store(tmp_path)
    approve_profile(store, "user-1")
    app = create_app(settings(hayes_sarkaar_discord_ids="admin-1"), store)
    client = app.test_client()

    set_logged_in_session(client, discord_id="user-1")
    client.post("/submit", data={"content": "Repairs: Door x1, Wing x2\nDiscount: -100%"})
    receipt = store.list_receipts_by_submitter("user-1")[0]
    assert receipt["status"] == "review_required"

    assert b"Unknown repair type: wing" in client.get("/my-submissions").data

    set_logged_in_session(client, discord_id="admin-1")
    page = client.get("/admin/submitter/user-1").data
    assert b"Unknown repair type: wing" in page
    assert f"/admin/recalculate/{receipt['id']}".encode() in page
    assert f"/admin/reject/{receipt['id']}".encode() in page
    store.close()


def test_admin_recalculate_approves_a_receipt_the_parser_can_now_read(tmp_path) -> None:
    store = make_store(tmp_path)
    approve_profile(store, "user-1")
    app = create_app(settings(hayes_sarkaar_discord_ids="admin-1"), store)
    client = app.test_client()

    set_logged_in_session(client, discord_id="user-1")
    client.post("/submit", data={"content": "Repairs: Door x1\nDiscount: -100%"})
    receipt = store.list_receipts_by_submitter("user-1")[0]
    # Simulate a receipt queued before the parser learned to read it.
    store._connection.execute(
        "UPDATE receipts SET status = 'review_required', contribution_cents = 0 WHERE id = ?",
        (receipt["id"],),
    )
    store._connection.commit()

    set_logged_in_session(client, discord_id="admin-1")
    response = client.post(f"/admin/recalculate/{receipt['id']}")

    assert response.status_code == 302
    recalculated = store.get_receipt_by_id(receipt["id"])
    assert recalculated["status"] == "approved"
    assert recalculated["contribution_cents"] > 0
    audit = store._connection.execute(
        "SELECT event_type, actor_id FROM audit_events WHERE receipt_id = ? ORDER BY id DESC",
        (receipt["id"],),
    ).fetchone()
    assert audit["event_type"] == "receipt_recalculated"
    assert audit["actor_id"] == "admin-1"
    store.close()


def test_admin_recalculate_rejects_a_receipt_not_in_review(tmp_path) -> None:
    store = make_store(tmp_path)
    approve_profile(store, "user-1")
    app = create_app(settings(hayes_sarkaar_discord_ids="admin-1"), store)
    client = app.test_client()

    set_logged_in_session(client, discord_id="user-1")
    client.post("/submit", data={"content": "Repairs: Door x1\nDiscount: -100%"})
    receipt = store.list_receipts_by_submitter("user-1")[0]

    response = client.post(f"/admin/recalculate/{receipt['id']}")
    assert response.status_code == 403

    set_logged_in_session(client, discord_id="admin-1")
    response = client.post(f"/admin/recalculate/{receipt['id']}")
    assert response.status_code == 400
    store.close()


def test_admin_reject_requires_admin_access(tmp_path) -> None:
    store = make_store(tmp_path)
    approve_profile(store, "user-1")
    app = create_app(settings(), store)
    client = app.test_client()

    set_logged_in_session(client, discord_id="user-1")
    client.post("/submit", data={"content": "Repairs: Door x1\nDiscount: -100%"})
    receipt = store.list_receipts_by_submitter("user-1")[0]

    response = client.post(
        f"/admin/reject/{receipt['id']}", data={"reason": "I reject my own receipt"}
    )

    assert response.status_code == 403


def test_admin_reject_allows_a_manager_ranked_profile(tmp_path) -> None:
    store = make_store(tmp_path)
    approve_profile(store, "user-1")
    approve_profile(store, "manager-1", ingame_name="A Manager")
    store.set_profile_role("manager-1", "Manager", actor_id="test-setup")
    app = create_app(settings(), store)
    client = app.test_client()

    set_logged_in_session(client, discord_id="user-1")
    client.post("/submit", data={"content": "Repairs: Door x1\nDiscount: -100%"})
    receipt = store.list_receipts_by_submitter("user-1")[0]

    set_logged_in_session(client, discord_id="manager-1")
    response = client.post(
        f"/admin/reject/{receipt['id']}", data={"reason": "Manager review"}
    )

    assert response.status_code == 302
    assert store.get_receipt_by_id(receipt["id"])["status"] == "rejected"
    store.close()
    store.close()


def test_admin_submitter_page_hides_the_reject_button_for_a_rejected_receipt(tmp_path) -> None:
    store = make_store(tmp_path)
    approve_profile(store, "user-1")
    app = create_app(settings(hayes_sarkaar_discord_ids="admin-1"), store)
    client = app.test_client()

    set_logged_in_session(client, discord_id="user-1")
    client.post("/submit", data={"content": "Repairs: Door x1\nDiscount: -100%"})
    receipt = store.list_receipts_by_submitter("user-1")[0]

    set_logged_in_session(client, discord_id="admin-1")
    client.post(f"/admin/reject/{receipt['id']}", data={"reason": "Already handled"})
    response = client.get("/admin/submitter/user-1")

    assert response.status_code == 200
    assert f'/admin/reject/{receipt["id"]}'.encode() not in response.data
    store.close()


def test_admin_submitter_page_shows_who_rejected_a_receipt_and_why(tmp_path) -> None:
    store = make_store(tmp_path)
    approve_profile(store, "user-1")
    approve_profile(store, "admin-1", ingame_name="The Reviewer")
    app = create_app(settings(hayes_sarkaar_discord_ids="admin-1"), store)
    client = app.test_client()

    set_logged_in_session(client, discord_id="user-1")
    client.post("/submit", data={"content": "Repairs: Door x1\nDiscount: -100%"})
    receipt = store.list_receipts_by_submitter("user-1")[0]

    set_logged_in_session(client, discord_id="admin-1")
    client.post(f"/admin/reject/{receipt['id']}", data={"reason": "Duplicate submission"})
    response = client.get("/admin/submitter/user-1")

    assert response.status_code == 200
    assert b"The Reviewer" in response.data
    assert b"Duplicate submission" in response.data
    store.close()


def test_admin_submitter_page_shows_the_unpaid_total(tmp_path) -> None:
    store = make_store(tmp_path)
    approve_profile(store, "user-1")
    app = create_app(settings(hayes_sarkaar_discord_ids="admin-1"), store)
    client = app.test_client()

    set_logged_in_session(client, discord_id="user-1")
    client.post("/submit", data={"content": "Repairs: Door x1\nDiscount: -100%"})
    receipt = store.list_receipts_by_submitter("user-1")[0]

    set_logged_in_session(client, discord_id="admin-1")
    response = client.get("/admin/submitter/user-1")

    assert response.status_code == 200
    expected = f"${receipt['contribution_cents'] / 100:.2f}".encode()
    assert expected in response.data
    store.close()


def test_admin_submitter_page_shows_total_reimbursed_after_a_payout(tmp_path) -> None:
    store = make_store(tmp_path)
    approve_profile(store, "user-1")
    app = create_app(settings(hayes_sarkaar_discord_ids="admin-1"), store)
    client = app.test_client()

    set_logged_in_session(client, discord_id="user-1")
    client.post("/submit", data={"content": "Repairs: Door x1\nDiscount: -100%"})
    receipt = store.list_receipts_by_submitter("user-1")[0]

    set_logged_in_session(client, discord_id="admin-1")
    client.post("/admin/submitter/user-1/payout", data={})
    response = client.get("/admin/submitter/user-1")

    assert response.status_code == 200
    assert b"Total Reimbursed" in response.data
    expected = f"${receipt['contribution_cents'] / 100:.2f}".encode()
    # Total Reimbursed card + the receipt's own Amount column + the payout history row
    assert response.data.count(expected) == 3
    store.close()


def test_admin_submitter_page_moves_a_paid_receipt_out_of_the_unpaid_tab_count(
    tmp_path,
) -> None:
    store = make_store(tmp_path)
    approve_profile(store, "user-1")
    app = create_app(settings(hayes_sarkaar_discord_ids="admin-1"), store)
    client = app.test_client()

    set_logged_in_session(client, discord_id="user-1")
    client.post("/submit", data={"content": "Repairs: Door x1\nDiscount: -100%"})

    set_logged_in_session(client, discord_id="admin-1")
    client.post("/admin/submitter/user-1/payout", data={})
    response = client.get("/admin/submitter/user-1")

    assert response.status_code == 200
    assert b"Unpaid (0)" in response.data
    assert b"Paid (1)" in response.data
    store.close()


def test_admin_submitter_payout_marks_approved_receipts_paid(tmp_path) -> None:
    store = make_store(tmp_path)
    approve_profile(store, "user-1")
    app = create_app(settings(hayes_sarkaar_discord_ids="admin-1"), store)
    client = app.test_client()

    set_logged_in_session(client, discord_id="user-1")
    client.post("/submit", data={"content": "Repairs: Door x1\nDiscount: -100%"})
    receipt = store.list_receipts_by_submitter("user-1")[0]

    set_logged_in_session(client, discord_id="admin-1")
    response = client.post(
        "/admin/submitter/user-1/payout", data={"note": "Cash handoff"}
    )

    assert response.status_code == 302
    assert response.location == "/admin/submitter/user-1"
    assert store.get_receipt_by_id(receipt["id"])["payout_id"] is not None
    assert store.unpaid_total_cents("user-1") == 0
    payouts = store.list_payouts("user-1")
    assert len(payouts) == 1
    assert payouts[0]["note"] == "Cash handoff"
    assert payouts[0]["paid_by"] == "admin-1"
    store.close()


def test_admin_submitter_payout_rejects_when_nothing_to_pay_out(tmp_path) -> None:
    store = make_store(tmp_path)
    approve_profile(store, "user-1")
    app = create_app(settings(hayes_sarkaar_discord_ids="admin-1"), store)
    client = app.test_client()
    set_logged_in_session(client, discord_id="admin-1")

    response = client.post("/admin/submitter/user-1/payout", data={})

    assert response.status_code == 400
    store.close()


def test_admin_submitter_payout_requires_manager_rank_or_higher(tmp_path) -> None:
    store = make_store(tmp_path)
    approve_profile(store, "user-1")
    app = create_app(settings(), store)
    client = app.test_client()
    set_logged_in_session(client, discord_id="user-1")

    response = client.post("/admin/submitter/user-1/payout", data={"note": "sneaky"})

    assert response.status_code == 403
    store.close()


def test_admin_submitter_payout_undo_reverses_the_payout(tmp_path) -> None:
    store = make_store(tmp_path)
    approve_profile(store, "user-1")
    app = create_app(settings(hayes_sarkaar_discord_ids="admin-1"), store)
    client = app.test_client()

    set_logged_in_session(client, discord_id="user-1")
    client.post("/submit", data={"content": "Repairs: Door x1\nDiscount: -100%"})
    receipt = store.list_receipts_by_submitter("user-1")[0]

    set_logged_in_session(client, discord_id="admin-1")
    client.post("/admin/submitter/user-1/payout", data={})
    payout_id = store.list_payouts("user-1")[0]["id"]

    response = client.post(f"/admin/submitter/user-1/payout/{payout_id}/undo")

    assert response.status_code == 302
    assert store.get_receipt_by_id(receipt["id"])["payout_id"] is None
    assert store.list_payouts("user-1") == []
    store.close()


def test_admin_submitter_payout_undo_requires_manager_rank_or_higher(tmp_path) -> None:
    store = make_store(tmp_path)
    approve_profile(store, "user-1")
    app = create_app(settings(hayes_sarkaar_discord_ids="admin-1"), store)
    client = app.test_client()

    set_logged_in_session(client, discord_id="user-1")
    client.post("/submit", data={"content": "Repairs: Door x1\nDiscount: -100%"})

    set_logged_in_session(client, discord_id="admin-1")
    client.post("/admin/submitter/user-1/payout", data={})
    payout_id = store.list_payouts("user-1")[0]["id"]

    set_logged_in_session(client, discord_id="user-1")
    response = client.post(f"/admin/submitter/user-1/payout/{payout_id}/undo")

    assert response.status_code == 403
    store.close()


def test_admin_submitter_page_shows_an_undo_button_for_the_latest_payout(tmp_path) -> None:
    store = make_store(tmp_path)
    approve_profile(store, "user-1")
    app = create_app(settings(hayes_sarkaar_discord_ids="admin-1"), store)
    client = app.test_client()

    set_logged_in_session(client, discord_id="user-1")
    client.post("/submit", data={"content": "Repairs: Door x1\nDiscount: -100%"})

    set_logged_in_session(client, discord_id="admin-1")
    client.post("/admin/submitter/user-1/payout", data={})
    response = client.get("/admin/submitter/user-1")

    assert response.status_code == 200
    assert b"undo-payout-open" in response.data
    store.close()


def test_admin_reject_blocks_a_receipt_that_has_already_been_paid_out(tmp_path) -> None:
    store = make_store(tmp_path)
    approve_profile(store, "user-1")
    app = create_app(settings(hayes_sarkaar_discord_ids="admin-1"), store)
    client = app.test_client()

    set_logged_in_session(client, discord_id="user-1")
    client.post("/submit", data={"content": "Repairs: Door x1\nDiscount: -100%"})
    receipt = store.list_receipts_by_submitter("user-1")[0]

    set_logged_in_session(client, discord_id="admin-1")
    client.post("/admin/submitter/user-1/payout", data={})
    response = client.post(
        f"/admin/reject/{receipt['id']}", data={"reason": "Too late now"}
    )

    assert response.status_code == 400
    assert store.get_receipt_by_id(receipt["id"])["status"] == "approved"
    store.close()


# --- staff management -----------------------------------------------------


def test_staff_management_requires_manager_rank_or_higher(tmp_path) -> None:
    store = make_store(tmp_path)
    approve_profile(store, "user-1", ingame_name="No Rank")
    app = create_app(settings(), store)
    client = app.test_client()
    set_logged_in_session(client, discord_id="user-1")

    response = client.get("/staff")

    assert response.status_code == 403
    store.close()


def test_staff_management_allows_a_manager_ranked_profile(tmp_path) -> None:
    store = make_store(tmp_path)
    approve_profile(store, "manager-1", ingame_name="A Manager")
    store.set_profile_role("manager-1", "Manager", actor_id="test-setup")
    app = create_app(settings(), store)
    client = app.test_client()
    set_logged_in_session(client, discord_id="manager-1")

    response = client.get("/staff")

    assert response.status_code == 200
    store.close()


def test_staff_management_lists_profiles_with_counts(tmp_path) -> None:
    store = make_store(tmp_path)
    approve_profile(store, "user-1", ingame_name="Dmitri Sarkaar", cid="2501")
    store.create_profile(
        "user-2", username="Robin", ingame_name="Robin Mutneja", cid="4345", status="pending"
    )
    app = create_app(settings(hayes_sarkaar_discord_ids="admin-1"), store)
    client = app.test_client()
    set_logged_in_session(client, discord_id="admin-1")

    response = client.get("/staff")

    assert response.status_code == 200
    assert b"Dmitri Sarkaar" in response.data
    assert b"Robin Mutneja" in response.data
    assert b"2501" in response.data
    store.close()


def test_staff_management_search_filters_by_character_name(tmp_path) -> None:
    store = make_store(tmp_path)
    approve_profile(store, "user-1", ingame_name="Dmitri Sarkaar")
    approve_profile(store, "user-2", ingame_name="Robin Mutneja")
    app = create_app(settings(hayes_sarkaar_discord_ids="admin-1"), store)
    client = app.test_client()
    set_logged_in_session(client, discord_id="admin-1")

    response = client.get("/staff?q=Mutneja")

    assert response.status_code == 200
    assert b"Robin Mutneja" in response.data
    assert b"Dmitri Sarkaar" not in response.data
    store.close()


def test_staff_management_role_dropdown_is_capped_at_the_actors_own_rank(tmp_path) -> None:
    """A Manager viewing the roster must not even be offered Boss/Sarkaar as
    options to grant -- the dropdown itself is capped, not just the submit."""
    store = make_store(tmp_path)
    approve_profile(store, "manager-1", username="manager-disc", ingame_name="A Manager")
    store.set_profile_role("manager-1", "Manager", actor_id="test-setup")
    approve_profile(store, "user-2", username="lower-disc", ingame_name="Lower Rank")
    app = create_app(settings(), store)
    client = app.test_client()
    set_logged_in_session(client, discord_id="manager-1")

    response = client.get("/staff")

    assert response.status_code == 200
    assert b"Manager" in response.data
    assert b"Boss" not in response.data
    assert b"Sarkaar" not in response.data
    store.close()


def test_staff_update_approves_a_pending_profile(tmp_path) -> None:
    store = make_store(tmp_path)
    store.create_profile(
        "user-1", username="Sarkaar", ingame_name="Dmitri Sarkaar", cid="2501", status="pending"
    )
    app = create_app(settings(hayes_sarkaar_discord_ids="admin-1"), store)
    client = app.test_client()
    set_logged_in_session(client, discord_id="admin-1")

    response = client.post(
        "/staff/user-1/update", data={"role": "Mechanic", "action": "approve"}
    )

    assert response.status_code == 302
    profile = store.get_profile("user-1")
    assert profile["status"] == "approved"
    assert profile["role"] == "Mechanic"
    assert profile["approved_by"] == "admin-1"
    store.close()


def test_staff_update_disables_an_approved_profile(tmp_path) -> None:
    store = make_store(tmp_path)
    approve_profile(store, "user-1")
    app = create_app(settings(hayes_sarkaar_discord_ids="admin-1"), store)
    client = app.test_client()
    set_logged_in_session(client, discord_id="admin-1")

    response = client.post(
        "/staff/user-1/update", data={"role": "Mechanic", "action": "disable"}
    )

    assert response.status_code == 302
    assert store.get_profile("user-1")["status"] == "disabled"
    store.close()


def test_staff_update_requires_manager_rank_or_higher(tmp_path) -> None:
    store = make_store(tmp_path)
    store.create_profile(
        "user-1", username="Sarkaar", ingame_name="Dmitri Sarkaar", cid="2501", status="pending"
    )
    app = create_app(settings(), store)
    client = app.test_client()
    set_logged_in_session(client, discord_id="user-1")

    response = client.post(
        "/staff/user-1/update", data={"role": "Sarkaar", "action": "approve"}
    )

    assert response.status_code == 403
    assert store.get_profile("user-1")["status"] == "pending"
    store.close()


def test_staff_update_manager_cannot_grant_the_boss_role(tmp_path) -> None:
    store = make_store(tmp_path)
    approve_profile(store, "manager-1", username="manager-disc", ingame_name="A Manager")
    store.set_profile_role("manager-1", "Manager", actor_id="test-setup")
    approve_profile(store, "user-2", username="lower-disc", ingame_name="Lower Rank")
    app = create_app(settings(), store)
    client = app.test_client()
    set_logged_in_session(client, discord_id="manager-1")

    response = client.post("/staff/user-2/update", data={"role": "Boss", "action": "save_role"})

    assert response.status_code == 403
    assert store.get_profile("user-2")["role"] == ""
    store.close()


def test_staff_update_manager_can_grant_a_role_up_to_their_own_rank(tmp_path) -> None:
    store = make_store(tmp_path)
    approve_profile(store, "manager-1", username="manager-disc", ingame_name="A Manager")
    store.set_profile_role("manager-1", "Manager", actor_id="test-setup")
    approve_profile(store, "user-2", username="lower-disc", ingame_name="Lower Rank")
    app = create_app(settings(), store)
    client = app.test_client()
    set_logged_in_session(client, discord_id="manager-1")

    response = client.post(
        "/staff/user-2/update", data={"role": "Veteran Mechanic", "action": "save_role"}
    )

    assert response.status_code == 302
    assert store.get_profile("user-2")["role"] == "Veteran Mechanic"
    store.close()


def test_staff_update_boss_cannot_grant_the_sarkaar_role(tmp_path) -> None:
    store = make_store(tmp_path)
    approve_profile(store, "boss-1", username="boss-disc", ingame_name="A Boss")
    store.set_profile_role("boss-1", "Boss", actor_id="test-setup")
    approve_profile(store, "user-2", username="lower-disc", ingame_name="Lower Rank")
    app = create_app(settings(), store)
    client = app.test_client()
    set_logged_in_session(client, discord_id="boss-1")

    response = client.post(
        "/staff/user-2/update", data={"role": "Sarkaar", "action": "save_role"}
    )

    assert response.status_code == 403
    assert store.get_profile("user-2")["role"] == ""
    store.close()


def test_staff_update_manager_cannot_edit_a_boss_ranked_target(tmp_path) -> None:
    store = make_store(tmp_path)
    approve_profile(store, "manager-1", username="manager-disc", ingame_name="A Manager")
    store.set_profile_role("manager-1", "Manager", actor_id="test-setup")
    approve_profile(store, "boss-1", username="boss-disc", ingame_name="A Boss")
    store.set_profile_role("boss-1", "Boss", actor_id="test-setup")
    app = create_app(settings(), store)
    client = app.test_client()
    set_logged_in_session(client, discord_id="manager-1")

    response = client.post(
        "/staff/boss-1/update", data={"role": "Manager", "action": "save_role"}
    )

    assert response.status_code == 403
    assert store.get_profile("boss-1")["role"] == "Boss"
    store.close()


def test_staff_update_boss_cannot_edit_the_sarkaar_admins_row(tmp_path) -> None:
    store = make_store(tmp_path)
    approve_profile(store, "sarkaar-1", username="the.sid", ingame_name="Dmitri Sarkaar")
    store.set_profile_role("sarkaar-1", "Sarkaar", actor_id="test-setup")
    approve_profile(store, "boss-1", username="boss-disc", ingame_name="A Boss")
    store.set_profile_role("boss-1", "Boss", actor_id="test-setup")
    app = create_app(settings(hayes_sarkaar_discord_ids="sarkaar-1"), store)
    client = app.test_client()
    set_logged_in_session(client, discord_id="boss-1")

    response = client.post(
        "/staff/sarkaar-1/update", data={"role": "Boss", "action": "disable"}
    )

    assert response.status_code == 403
    profile = store.get_profile("sarkaar-1")
    assert profile["status"] == "approved"
    assert profile["role"] == "Sarkaar"
    store.close()


def test_staff_update_the_sarkaar_admin_can_edit_their_own_row(tmp_path) -> None:
    """'Mine should be Editable as well' -- the hardcoded admin isn't just
    exempt from being edited by others, they must be able to edit themselves,
    unlike every other rank which is blocked from self-edits by the strict
    actor-rank-greater-than-target-rank rule."""
    store = make_store(tmp_path)
    approve_profile(store, "sarkaar-1", username="the.sid", ingame_name="Dmitri Sarkaar")
    store.set_profile_role("sarkaar-1", "Sarkaar", actor_id="test-setup")
    app = create_app(settings(hayes_sarkaar_discord_ids="sarkaar-1"), store)
    client = app.test_client()
    set_logged_in_session(client, discord_id="sarkaar-1")

    response = client.post(
        "/staff/sarkaar-1/update", data={"role": "Sarkaar", "action": "save_role"}
    )

    assert response.status_code == 302
    assert store.get_profile("sarkaar-1")["role"] == "Sarkaar"
    store.close()


def test_staff_delete_removes_a_profile_with_no_history(tmp_path) -> None:
    store = make_store(tmp_path)
    approve_profile(store, "user-1", ingame_name="Resigned Person")
    app = create_app(settings(hayes_sarkaar_discord_ids="admin-1"), store)
    client = app.test_client()
    set_logged_in_session(client, discord_id="admin-1")

    response = client.post("/staff/user-1/delete")

    assert response.status_code == 302
    assert store.get_profile("user-1") is None
    store.close()


def test_staff_delete_removes_a_profile_with_receipt_history(tmp_path) -> None:
    store = make_store(tmp_path)
    approve_profile(store, "user-1")
    app = create_app(settings(hayes_sarkaar_discord_ids="admin-1"), store)
    client = app.test_client()

    set_logged_in_session(client, discord_id="user-1")
    client.post("/submit", data={"content": "Repairs: Door x1\nDiscount: -100%"})

    set_logged_in_session(client, discord_id="admin-1")
    response = client.post("/staff/user-1/delete", follow_redirects=True)

    assert response.status_code == 200
    assert store.get_profile("user-1") is None
    store.close()


def test_staff_management_always_offers_delete_for_root(tmp_path) -> None:
    store = make_store(tmp_path)
    approve_profile(store, "user-1", ingame_name="Has History Person")
    app = create_app(settings(hayes_sarkaar_discord_ids="admin-1"), store)
    client = app.test_client()

    set_logged_in_session(client, discord_id="user-1")
    client.post("/submit", data={"content": "Repairs: Door x1\nDiscount: -100%"})

    set_logged_in_session(client, discord_id="admin-1")
    response = client.get("/staff")

    assert response.status_code == 200
    assert b"delete-profile-open" in response.data
    store.close()


def test_staff_delete_requires_staff_access_at_all(tmp_path) -> None:
    store = make_store(tmp_path)
    approve_profile(store, "user-1")
    approve_profile(store, "user-2")
    app = create_app(settings(), store)
    client = app.test_client()
    set_logged_in_session(client, discord_id="user-1")

    response = client.post("/staff/user-2/delete")

    assert response.status_code == 403
    assert store.get_profile("user-2") is not None
    store.close()


def test_staff_delete_rejects_a_manager_even_for_a_lower_ranked_target(tmp_path) -> None:
    """Deletion is permanent, unlike Disable, so it's reserved for the
    hardcoded Sarkaar admin specifically -- not the general Manager/Boss
    hierarchy that role/status changes follow. A Manager can edit a lower
    rank but still can't delete them."""
    store = make_store(tmp_path)
    approve_profile(store, "manager-1", ingame_name="A Manager")
    store.set_profile_role("manager-1", "Manager", actor_id="test-setup")
    approve_profile(store, "user-1", ingame_name="Lower Rank")
    app = create_app(settings(), store)
    client = app.test_client()
    set_logged_in_session(client, discord_id="manager-1")

    response = client.post("/staff/user-1/delete")

    assert response.status_code == 403
    assert store.get_profile("user-1") is not None
    store.close()


def test_staff_delete_rejects_a_boss_too(tmp_path) -> None:
    store = make_store(tmp_path)
    approve_profile(store, "boss-1", ingame_name="A Boss")
    store.set_profile_role("boss-1", "Boss", actor_id="test-setup")
    approve_profile(store, "user-1", ingame_name="Lower Rank")
    app = create_app(settings(), store)
    client = app.test_client()
    set_logged_in_session(client, discord_id="boss-1")

    response = client.post("/staff/user-1/delete")

    assert response.status_code == 403
    assert store.get_profile("user-1") is not None
    store.close()


def test_staff_delete_blocks_the_sarkaar_admin_deleting_their_own_profile(
    tmp_path,
) -> None:
    store = make_store(tmp_path)
    approve_profile(store, "sarkaar-1", ingame_name="Dmitri Sarkaar")
    store.set_profile_role("sarkaar-1", "Sarkaar", actor_id="test-setup")
    app = create_app(settings(hayes_sarkaar_discord_ids="sarkaar-1"), store)
    client = app.test_client()
    set_logged_in_session(client, discord_id="sarkaar-1")

    response = client.post("/staff/sarkaar-1/delete")

    assert response.status_code == 403
    assert store.get_profile("sarkaar-1") is not None
    store.close()


def test_staff_management_shows_delete_for_a_profile_with_no_history(tmp_path) -> None:
    store = make_store(tmp_path)
    approve_profile(store, "user-1", ingame_name="No History")
    app = create_app(settings(hayes_sarkaar_discord_ids="admin-1"), store)
    client = app.test_client()
    set_logged_in_session(client, discord_id="admin-1")

    response = client.get("/staff")

    assert response.status_code == 200
    assert b'class="delete-profile-open' in response.data
    store.close()


def test_staff_management_hides_delete_for_a_manager_actor(tmp_path) -> None:
    """Even viewing a no-history, lower-ranked profile they could otherwise
    edit, a Manager must never see the delete control -- only the hardcoded
    Sarkaar admin can."""
    store = make_store(tmp_path)
    approve_profile(store, "manager-1", ingame_name="A Manager")
    store.set_profile_role("manager-1", "Manager", actor_id="test-setup")
    approve_profile(store, "user-1", ingame_name="No History")
    app = create_app(settings(), store)
    client = app.test_client()
    set_logged_in_session(client, discord_id="manager-1")

    response = client.get("/staff")

    assert response.status_code == 200
    assert b'class="delete-profile-open' not in response.data
    store.close()


def test_staff_management_hides_delete_for_the_sarkaar_admins_own_row(tmp_path) -> None:
    store = make_store(tmp_path)
    approve_profile(store, "sarkaar-1", ingame_name="Dmitri Sarkaar")
    store.set_profile_role("sarkaar-1", "Sarkaar", actor_id="test-setup")
    app = create_app(settings(hayes_sarkaar_discord_ids="sarkaar-1"), store)
    client = app.test_client()
    set_logged_in_session(client, discord_id="sarkaar-1")

    response = client.get("/staff")

    assert response.status_code == 200
    assert b'class="delete-profile-open' not in response.data
    store.close()


# --- audit logs -------------------------------------------------------------


def test_audit_logs_requires_login(tmp_path) -> None:
    app = create_app(settings(), make_store(tmp_path))
    client = app.test_client()

    response = client.get("/audit-logs")

    assert response.status_code == 302
    assert response.location == "/login"


def test_audit_logs_rejects_a_manager(tmp_path) -> None:
    """Even a Manager/Boss, who can reach /staff and /admin, must not see
    audit logs -- those ranks appear as actors in the log themselves."""
    store = make_store(tmp_path)
    approve_profile(store, "manager-1", ingame_name="A Manager")
    store.set_profile_role("manager-1", "Manager", actor_id="test-setup")
    app = create_app(settings(), store)
    client = app.test_client()
    set_logged_in_session(client, discord_id="manager-1")

    response = client.get("/audit-logs")

    assert response.status_code == 403
    store.close()


def test_audit_logs_allows_the_sarkaar_admin(tmp_path) -> None:
    store = make_store(tmp_path)
    approve_profile(store, "user-1")
    store.set_profile_status("user-1", "disabled", actor_id="admin-1")
    app = create_app(settings(hayes_sarkaar_discord_ids="admin-1"), store)
    client = app.test_client()
    set_logged_in_session(client, discord_id="admin-1")

    response = client.get("/audit-logs")

    assert response.status_code == 200
    assert b"profile status changed" in response.data
    store.close()


def test_audit_logs_resolves_the_actors_display_name(tmp_path) -> None:
    store = make_store(tmp_path)
    approve_profile(store, "user-1")
    approve_profile(store, "admin-1", ingame_name="The Reviewer")
    store.set_profile_status("user-1", "disabled", actor_id="admin-1")
    app = create_app(settings(hayes_sarkaar_discord_ids="admin-1"), store)
    client = app.test_client()
    set_logged_in_session(client, discord_id="admin-1")

    response = client.get("/audit-logs")

    assert response.status_code == 200
    assert b"The Reviewer" in response.data
    store.close()


def test_audit_logs_clamps_an_out_of_range_page_number(tmp_path) -> None:
    store = make_store(tmp_path)
    approve_profile(store, "user-1")
    store.set_profile_status("user-1", "disabled", actor_id="admin-1")
    app = create_app(settings(hayes_sarkaar_discord_ids="admin-1"), store)
    client = app.test_client()
    set_logged_in_session(client, discord_id="admin-1")

    response = client.get("/audit-logs?page=999")

    assert response.status_code == 200
    store.close()


def test_employee_records_requires_staff_access(tmp_path) -> None:
    store = make_store(tmp_path)
    approve_profile(store, "user-1")
    app = create_app(settings(hayes_sarkaar_discord_ids="admin-1"), store)
    client = app.test_client()
    set_logged_in_session(client, discord_id="user-1")

    response = client.get("/employees")

    assert response.status_code == 403
    store.close()


def test_employee_record_create_parses_the_pasted_block(tmp_path) -> None:
    store = make_store(tmp_path)
    app = create_app(settings(hayes_sarkaar_discord_ids="admin-1"), store)
    client = app.test_client()
    set_logged_in_session(client, discord_id="admin-1")
    paste_text = (
        "Character Name : Dmitri Sarkaar\n"
        "Character ID : 2501\n"
        "Phone Number : 177-2962\n"
        "Rockstar License : aea0c8f9deba3032636ab71b546cd2bac8d5c433\n"
        "Discord : 706477292737527829"
    )

    response = client.post("/employees", data={"paste_text": paste_text}, follow_redirects=True)

    assert response.status_code == 200
    assert b"Dmitri Sarkaar" in response.data
    assert b"2501" in response.data
    assert b"706477292737527829" in response.data
    records = store.list_employee_records()
    assert len(records) == 1
    assert records[0]["status"] == "Active"
    store.close()


def test_employee_record_create_rejects_a_paste_missing_required_fields(tmp_path) -> None:
    store = make_store(tmp_path)
    app = create_app(settings(hayes_sarkaar_discord_ids="admin-1"), store)
    client = app.test_client()
    set_logged_in_session(client, discord_id="admin-1")

    response = client.post(
        "/employees", data={"paste_text": "Phone Number : 555-0100"}, follow_redirects=True
    )

    assert response.status_code == 200
    assert store.list_employee_records() == []
    store.close()


def test_employee_record_update_changes_status_and_records_departure(tmp_path) -> None:
    store = make_store(tmp_path)
    record_id = store.create_employee_record(
        character_name="Robin Mutneja",
        character_id="4345",
        date_joined="2026-01-01",
        actor_id="admin-1",
    )
    app = create_app(settings(hayes_sarkaar_discord_ids="admin-1"), store)
    client = app.test_client()
    set_logged_in_session(client, discord_id="admin-1")

    response = client.post(
        f"/employees/{record_id}/update",
        data={
            "status": "Fired",
            "position": "Mechanic",
            "reason": "Repeated no-shows",
            "date_joined": "2026-01-01",
            "date_left": "2026-09-01",
            "noc_status": "On Hold",
        },
        follow_redirects=True,
    )

    assert response.status_code == 200
    record = store.get_employee_record(record_id)
    assert record["status"] == "Fired"
    assert record["position"] == "Mechanic"
    assert record["reason"] == "Repeated no-shows"
    assert record["date_left"] == "2026-09-01"
    assert record["noc_status"] == "On Hold"
    store.close()


def test_employee_record_delete_requires_root(tmp_path) -> None:
    store = make_store(tmp_path)
    record_id = store.create_employee_record(
        character_name="Robin Mutneja",
        character_id="4345",
        date_joined="2026-01-01",
        actor_id="admin-1",
    )
    approve_profile(store, "manager-1", username="mgr-disc", ingame_name="A Manager")
    store.set_profile_role("manager-1", "Manager", actor_id="admin-1")
    app = create_app(settings(hayes_sarkaar_discord_ids="admin-1"), store)
    client = app.test_client()
    set_logged_in_session(client, discord_id="manager-1")

    response = client.post(f"/employees/{record_id}/delete")

    assert response.status_code == 403
    assert store.get_employee_record(record_id) is not None

    set_logged_in_session(client, discord_id="admin-1")
    response = client.post(f"/employees/{record_id}/delete", follow_redirects=True)

    assert response.status_code == 200
    assert store.get_employee_record(record_id) is None
    store.close()


def _make_manager_and_boss(store: ReceiptStore) -> None:
    approve_profile(store, "manager-1", username="mgr-disc", ingame_name="A Manager")
    store.set_profile_role("manager-1", "Manager", actor_id="admin-1")
    approve_profile(store, "boss-1", username="boss-disc", ingame_name="A Boss")
    store.set_profile_role("boss-1", "Boss", actor_id="admin-1")


def test_manager_tow_truck_create_queues_for_approval_instead_of_applying(tmp_path) -> None:
    store = make_store(tmp_path)
    _make_manager_and_boss(store)
    approve_profile(store, "employee-1", username="emp-disc", ingame_name="An Employee")
    app = create_app(settings(hayes_sarkaar_discord_ids="admin-1"), store)
    client = app.test_client()
    set_logged_in_session(client, discord_id="manager-1")

    response = client.post(
        "/tow-trucks",
        data={
            "discord_id": "employee-1",
            "deposit_amount": "150.00",
            "paid_status": "unpaid",
            "date_assigned": "2026-09-20",
            "truck_model": "MLT Flatbed Tow Truck",
            "truck_number": "TOW-1",
        },
        follow_redirects=True,
    )

    assert response.status_code == 200
    assert store.list_tow_trucks() == []
    pending = store.list_pending_changes("tow_truck")
    assert len(pending) == 1
    assert pending[0]["action"] == "create"
    assert pending[0]["requested_by"] == "manager-1"
    assert b"Waiting for Approval" in response.data
    store.close()


def test_boss_approving_a_pending_tow_truck_create_applies_it(tmp_path) -> None:
    store = make_store(tmp_path)
    _make_manager_and_boss(store)
    approve_profile(store, "employee-1", username="emp-disc", ingame_name="An Employee")
    pending_id = store.create_pending_change(
        area="tow_truck",
        action="create",
        target_id=None,
        payload={
            "discord_id": "employee-1",
            "deposit_cents": 15000,
            "paid": False,
            "date_assigned": "2026-09-20",
            "truck_model": "MLT Flatbed Tow Truck",
            "truck_number": "TOW-1",
        },
        summary="Add tow truck assignment for An Employee",
        requested_by="manager-1",
    )
    app = create_app(settings(hayes_sarkaar_discord_ids="admin-1"), store)
    client = app.test_client()
    set_logged_in_session(client, discord_id="boss-1")

    response = client.post(f"/pending-changes/{pending_id}/approve", follow_redirects=True)

    assert response.status_code == 200
    trucks = store.list_tow_trucks()
    assert len(trucks) == 1
    assert trucks[0]["discord_id"] == "employee-1"
    assert store.get_pending_change(pending_id)["status"] == "approved"
    store.close()


def test_manager_cannot_approve_or_reject_pending_changes(tmp_path) -> None:
    store = make_store(tmp_path)
    _make_manager_and_boss(store)
    pending_id = store.create_pending_change(
        area="tow_truck",
        action="create",
        target_id=None,
        payload={
            "discord_id": "manager-1",
            "deposit_cents": 15000,
            "paid": False,
            "date_assigned": "2026-09-20",
            "truck_model": "MLT Flatbed Tow Truck",
            "truck_number": "TOW-1",
        },
        summary="Add tow truck assignment for A Manager",
        requested_by="manager-1",
    )
    app = create_app(settings(hayes_sarkaar_discord_ids="admin-1"), store)
    client = app.test_client()
    set_logged_in_session(client, discord_id="manager-1")

    response = client.post(f"/pending-changes/{pending_id}/approve")

    assert response.status_code == 403
    assert store.get_pending_change(pending_id)["status"] == "pending"
    store.close()


def test_boss_own_tow_truck_edit_applies_immediately(tmp_path) -> None:
    store = make_store(tmp_path)
    _make_manager_and_boss(store)
    approve_profile(store, "employee-1", username="emp-disc", ingame_name="An Employee")
    app = create_app(settings(hayes_sarkaar_discord_ids="admin-1"), store)
    client = app.test_client()
    set_logged_in_session(client, discord_id="boss-1")

    response = client.post(
        "/tow-trucks",
        data={
            "discord_id": "employee-1",
            "deposit_amount": "150.00",
            "paid_status": "unpaid",
            "date_assigned": "2026-09-20",
            "truck_model": "MLT Flatbed Tow Truck",
            "truck_number": "TOW-1",
        },
        follow_redirects=True,
    )

    assert response.status_code == 200
    assert len(store.list_tow_trucks()) == 1
    assert store.list_pending_changes("tow_truck") == []
    store.close()


def test_manager_commission_toggle_paid_queues_for_approval(tmp_path) -> None:
    store = make_store(tmp_path)
    _make_manager_and_boss(store)
    approve_profile(store, "employee-1", username="emp-disc", ingame_name="An Employee")
    period_id = store.create_period("2026-09-14", "2026-09-20")
    store.ensure_commission_payments_for_period(period_id, amount_due_cents=150000)
    due = store.list_commission_payments(period_id, search="An Employee")[0]
    app = create_app(settings(hayes_sarkaar_discord_ids="admin-1"), store)
    client = app.test_client()
    set_logged_in_session(client, discord_id="manager-1")

    response = client.post(
        f"/commissions/{due['id']}/toggle-paid",
        data={"week": "2026-09-14"},
        follow_redirects=True,
    )

    assert response.status_code == 200
    unchanged = store.get_commission_payment(due["id"])
    assert unchanged["paid"] == 0
    pending = store.list_pending_changes("commission")
    assert len(pending) == 1
    assert pending[0]["action"] == "toggle_paid"
    store.close()


def test_boss_rejecting_a_pending_commission_change_leaves_it_unpaid(tmp_path) -> None:
    store = make_store(tmp_path)
    _make_manager_and_boss(store)
    approve_profile(store, "employee-1", username="emp-disc", ingame_name="An Employee")
    period_id = store.create_period("2026-09-14", "2026-09-20")
    store.ensure_commission_payments_for_period(period_id, amount_due_cents=150000)
    due = store.list_commission_payments(period_id, search="An Employee")[0]
    pending_id = store.create_pending_change(
        area="commission",
        action="toggle_paid",
        target_id=due["id"],
        payload={"paid": True},
        summary="Mark An Employee's commission as paid",
        requested_by="manager-1",
    )
    app = create_app(settings(hayes_sarkaar_discord_ids="admin-1"), store)
    client = app.test_client()
    set_logged_in_session(client, discord_id="boss-1")

    response = client.post(
        f"/pending-changes/{pending_id}/reject",
        data={"week": "2026-09-14"},
        follow_redirects=True,
    )

    assert response.status_code == 200
    assert store.get_commission_payment(due["id"])["paid"] == 0
    assert store.get_pending_change(pending_id)["status"] == "rejected"
    store.close()


def test_manager_second_conflicting_commission_request_is_blocked(tmp_path) -> None:
    store = make_store(tmp_path)
    _make_manager_and_boss(store)
    approve_profile(store, "employee-1", username="emp-disc", ingame_name="An Employee")
    period_id = store.create_period("2026-09-14", "2026-09-20")
    store.ensure_commission_payments_for_period(period_id, amount_due_cents=150000)
    due = store.list_commission_payments(period_id, search="An Employee")[0]
    app = create_app(settings(hayes_sarkaar_discord_ids="admin-1"), store)
    client = app.test_client()
    set_logged_in_session(client, discord_id="manager-1")
    client.post(f"/commissions/{due['id']}/toggle-paid", data={"week": "2026-09-14"})

    response = client.post(
        f"/commissions/{due['id']}/fine",
        data={"week": "2026-09-14", "decision": "impose"},
        follow_redirects=True,
    )

    assert response.status_code == 200
    assert len(store.list_pending_changes("commission")) == 1
    store.close()


@pytest.mark.parametrize(
    ("typed", "cents"),
    [("150", 15000), ("$1,500.50", 150050), ("0.285", 29), ("19.99", 1999)],
)
def test_parse_dollars_to_cents_rounds_exactly(typed: str, cents: int) -> None:
    assert _parse_dollars_to_cents(typed) == cents


@pytest.mark.parametrize("typed", ["nan", "inf", "-inf", "abc", "1e40", "-5", ""])
def test_parse_dollars_to_cents_rejects_bad_input_with_value_error(typed: str) -> None:
    with pytest.raises(ValueError):
        _parse_dollars_to_cents(typed)


def test_employee_records_fill_missing_fills_blank_licenses_for_root(tmp_path) -> None:
    store = make_store(tmp_path)
    record_id = store.create_employee_record(
        character_name="Ajay Vagh", character_id="9282",
        date_joined="2026-09-01", actor_id="boss-1",
    )
    app = create_app(settings(hayes_sarkaar_discord_ids="admin-1"), store)
    client = app.test_client()
    set_logged_in_session(client, discord_id="admin-1")

    assert b"Fill Missing Details" in client.get("/employees").data
    response = client.post(
        "/employees/fill-missing",
        data={
            "paste_text": "1. **Character Name :** Ajay Vagh **Character ID :** 9282 "
            "**Rockstar License :** 33246d4e **Discord :** 1190883954807541860"
        },
    )

    assert response.status_code == 302
    assert store.get_employee_record(record_id)["rockstar_license"] == "33246d4e"
    store.close()


def test_employee_records_fill_missing_requires_root(tmp_path) -> None:
    store = make_store(tmp_path)
    approve_profile(store, "boss-1", ingame_name="A Boss")
    store.set_profile_role("boss-1", "Boss", actor_id="test-setup")
    app = create_app(settings(), store)
    client = app.test_client()
    set_logged_in_session(client, discord_id="boss-1")

    response = client.post(
        "/employees/fill-missing",
        data={"paste_text": "Character Name : X\nCharacter ID : 1\nRockstar License : y"},
    )

    assert response.status_code == 403
    store.close()


# 2026-09-20 is a Sunday; 2026-09-13 starts the week before it.
_SUNDAY_EVENING = datetime(2026, 9, 20, 18, 30, tzinfo=IST)


def _commission_client(tmp_path, now: datetime):
    store = make_store(tmp_path)
    approve_profile(store, "user-1")
    app = create_app(settings(hayes_sarkaar_discord_ids="admin-1"), store)
    client = app.test_client()
    set_logged_in_session(client, discord_id="user-1")
    patcher = patch("hayes_bot.web.app._now_ist", return_value=now)
    patcher.start()
    return store, client, patcher


def _mark_week_paid(store: ReceiptStore, starts_on: str, ends_on: str) -> None:
    period_id = store.create_period(starts_on, ends_on)
    store.ensure_commission_payments_for_period(period_id, amount_due_cents=50000)
    for row in store.list_commission_payments(period_id):
        store.set_commission_paid(row["id"], True, actor_id="admin-1")


def test_my_submissions_shows_this_weeks_commission_as_pending(tmp_path) -> None:
    store, client, patcher = _commission_client(
        tmp_path, datetime(2026, 9, 16, 12, 0, tzinfo=IST)
    )
    try:
        page = client.get("/my-submissions").data
        assert b"This Week&#39;s Commission" in page or b"This Week's Commission" in page
        assert b"Pending" in page
        assert b"earlier week" not in page
    finally:
        patcher.stop()
        store.close()


def test_my_submissions_shows_paid_commission_and_earlier_unpaid_weeks(tmp_path) -> None:
    store, client, patcher = _commission_client(
        tmp_path, datetime(2026, 9, 16, 12, 0, tzinfo=IST)
    )
    try:
        last_week = store.create_period("2026-09-07", "2026-09-13")
        store.ensure_commission_payments_for_period(last_week, amount_due_cents=50000)
        _mark_week_paid(store, "2026-09-14", "2026-09-20")

        page = client.get("/my-submissions").data
        assert b"Paid" in page
        assert b"1 earlier week unpaid" in page
        assert b"$500.00" in page
    finally:
        patcher.stop()
        store.close()


def test_my_submissions_hides_the_commission_card_for_exempt_roles(tmp_path) -> None:
    store, client, patcher = _commission_client(
        tmp_path, datetime(2026, 9, 16, 12, 0, tzinfo=IST)
    )
    try:
        store.set_profile_role("user-1", "Manager", actor_id="test-setup")
        page = client.get("/my-submissions").data
        assert b"Commission" not in page.split(b"<main", 1)[1]
    finally:
        patcher.stop()
        store.close()


def test_commission_reminder_banner_shows_on_sunday_evening_when_unpaid(tmp_path) -> None:
    store, client, patcher = _commission_client(tmp_path, _SUNDAY_EVENING)
    try:
        assert b"is still pending" in client.get("/submit").data
    finally:
        patcher.stop()
        store.close()


@pytest.mark.parametrize(
    "now",
    [
        datetime(2026, 9, 20, 17, 59, tzinfo=IST),  # Sunday, before 6 PM
        datetime(2026, 9, 19, 20, 0, tzinfo=IST),  # Saturday evening
    ],
)
def test_commission_reminder_banner_is_hidden_outside_sunday_evening(tmp_path, now) -> None:
    store, client, patcher = _commission_client(tmp_path, now)
    try:
        assert b"is still pending" not in client.get("/submit").data
    finally:
        patcher.stop()
        store.close()


def test_commission_reminder_banner_is_hidden_once_paid(tmp_path) -> None:
    store, client, patcher = _commission_client(tmp_path, _SUNDAY_EVENING)
    try:
        _mark_week_paid(store, "2026-09-14", "2026-09-20")
        assert b"is still pending" not in client.get("/submit").data
    finally:
        patcher.stop()
        store.close()


def test_post_without_a_csrf_token_is_rejected(tmp_path) -> None:
    store = make_store(tmp_path)
    approve_profile(store, "user-1")
    app = create_app(settings(hayes_csrf_enabled=True), store)
    client = app.test_client()
    set_logged_in_session(client, discord_id="user-1")

    response = client.post("/submit", data={"content": "Repairs: Door x1\nDiscount: -100%"})

    assert response.status_code == 400
    assert store.list_receipts_by_submitter("user-1") == []
    store.close()


def test_post_with_a_wrong_csrf_token_is_rejected(tmp_path) -> None:
    store = make_store(tmp_path)
    approve_profile(store, "user-1")
    app = create_app(settings(hayes_csrf_enabled=True), store)
    client = app.test_client()
    set_logged_in_session(client, discord_id="user-1")
    client.get("/submit")  # creates the session's real token

    response = client.post(
        "/submit",
        data={"content": "Repairs: Door x1\nDiscount: -100%", "csrf_token": "forged"},
    )

    assert response.status_code == 400
    assert store.list_receipts_by_submitter("user-1") == []
    store.close()


def test_post_with_the_token_from_the_rendered_form_succeeds(tmp_path) -> None:
    store = make_store(tmp_path)
    approve_profile(store, "user-1")
    app = create_app(settings(hayes_csrf_enabled=True), store)
    client = app.test_client()
    set_logged_in_session(client, discord_id="user-1")

    page = client.get("/submit").data.decode()
    token = re.search(r'name="csrf_token" value="([^"]+)"', page).group(1)
    response = client.post(
        "/submit",
        data={"content": "Repairs: Door x1\nDiscount: -100%", "csrf_token": token},
    )

    assert response.status_code in (200, 302)
    assert len(store.list_receipts_by_submitter("user-1")) == 1
    store.close()


def test_every_post_form_in_the_templates_carries_the_csrf_token() -> None:
    templates = Path(__file__).resolve().parents[2] / "src" / "hayes_bot" / "web" / "templates"
    missing = []
    for template in templates.glob("*.html"):
        text = template.read_text(encoding="utf-8")
        for match in re.finditer(r"<form\b[^>]*>", text):
            if 'method="post"' not in match.group(0).lower():
                continue
            following = text[match.end() : match.end() + 200]
            if 'name="csrf_token"' not in following:
                missing.append(f"{template.name}: {match.group(0)[:60]}")
    assert missing == []


def test_healthz_does_not_leak_the_database_error_text(tmp_path) -> None:
    store = make_store(tmp_path)
    app = create_app(settings(), store)
    client = app.test_client()
    store.close()

    response = client.get("/healthz")

    assert response.get_json() == {"status": "error"}


def test_callback_shows_a_friendly_error_when_discord_fails(tmp_path) -> None:
    app = create_app(settings(), make_store(tmp_path))
    client = app.test_client()
    client.get("/login")
    with client.session_transaction() as flask_session:
        state = flask_session["oauth_state"]

    with patch(
        "hayes_bot.web.app.exchange_code_for_token",
        side_effect=DiscordOAuthError("Discord timed out"),
    ):
        response = client.get(f"/callback?code=auth-code-1&state={state}")

    assert response.status_code == 502
    assert b"try logging in again" in response.data
    with client.session_transaction() as flask_session:
        assert "user" not in flask_session


def test_admin_payout_undo_rejects_a_payout_belonging_to_someone_else(tmp_path) -> None:
    store = make_store(tmp_path)
    approve_profile(store, "user-1")
    approve_profile(store, "user-2", ingame_name="Second Person", cid="1002")
    app = create_app(settings(hayes_sarkaar_discord_ids="admin-1"), store)
    client = app.test_client()

    set_logged_in_session(client, discord_id="user-2")
    client.post("/submit", data={"content": "Repairs: Door x1\nDiscount: -100%"})
    set_logged_in_session(client, discord_id="admin-1")
    client.post("/admin/submitter/user-2/payout", data={})
    payout_id = store.list_payouts("user-2")[0]["id"]

    response = client.post(f"/admin/submitter/user-1/payout/{payout_id}/undo")

    assert response.status_code == 400
    assert len(store.list_payouts("user-2")) == 1
    store.close()


def test_pending_change_goes_back_to_pending_when_applying_it_fails(tmp_path) -> None:
    store = make_store(tmp_path)
    _make_manager_and_boss(store)
    pending_id = store.create_pending_change(
        area="tow_truck",
        action="create",
        target_id=None,
        payload={
            "discord_id": "no-such-profile",
            "deposit_cents": 15000,
            "paid": False,
            "date_assigned": "2026-09-20",
            "truck_model": "MLT Flatbed Tow Truck",
            "truck_number": "TOW-1",
        },
        summary="Add tow truck assignment for nobody",
        requested_by="manager-1",
    )
    app = create_app(settings(hayes_sarkaar_discord_ids="admin-1"), store)
    client = app.test_client()
    set_logged_in_session(client, discord_id="boss-1")

    client.post(f"/pending-changes/{pending_id}/approve")

    assert store.list_tow_trucks() == []
    assert store.get_pending_change(pending_id)["status"] == "pending"
    store.close()


def test_approving_an_already_approved_change_does_not_apply_it_again(tmp_path) -> None:
    store = make_store(tmp_path)
    _make_manager_and_boss(store)
    approve_profile(store, "employee-1", username="emp-disc", ingame_name="An Employee")
    pending = store.create_pending_change(
        area="tow_truck",
        action="create",
        target_id=None,
        payload={
            "discord_id": "employee-1",
            "deposit_cents": 15000,
            "paid": False,
            "date_assigned": "2026-09-20",
            "truck_model": "MLT Flatbed Tow Truck",
            "truck_number": "TOW-1",
        },
        summary="Add tow truck assignment for An Employee",
        requested_by="manager-1",
    )
    app = create_app(settings(hayes_sarkaar_discord_ids="admin-1"), store)
    client = app.test_client()
    set_logged_in_session(client, discord_id="boss-1")
    # A second approver that loaded the row while it was still pending.
    stale_row = store.get_pending_change(pending)
    client.post(f"/pending-changes/{pending}/approve")

    with patch.object(store, "get_pending_change", return_value=stale_row):
        client.post(f"/pending-changes/{pending}/approve")

    assert len(store.list_tow_trucks()) == 1
    store.close()


def _waive_setup(tmp_path, actor: str):
    store = make_store(tmp_path)
    _make_manager_and_boss(store)
    approve_profile(store, "employee-1", username="emp-disc", ingame_name="An Employee")
    period_id = store.create_period("2026-09-14", "2026-09-20")
    store.ensure_commission_payments_for_period(period_id, amount_due_cents=150000)
    due = store.list_commission_payments(period_id, search="An Employee")[0]
    app = create_app(settings(hayes_sarkaar_discord_ids="admin-1"), store)
    client = app.test_client()
    set_logged_in_session(client, discord_id=actor)
    return store, client, due


def test_boss_waives_a_commission_with_a_reason(tmp_path) -> None:
    store, client, due = _waive_setup(tmp_path, "boss-1")

    response = client.post(
        f"/commissions/{due['id']}/waive",
        data={"week": "2026-09-14", "reason": "LOA", "note": "Away all week"},
        follow_redirects=True,
    )

    assert response.status_code == 200
    waived = store.get_commission_payment(due["id"])
    assert (waived["waived"], waived["waive_reason"], waived["waive_note"]) == (
        1,
        "LOA",
        "Away all week",
    )
    page = client.get("/commissions?week=2026-09-14").data
    assert "Waived · LOA".encode() in page
    assert b"Undo Waive" in page
    store.close()


def test_waive_with_other_and_no_note_is_refused(tmp_path) -> None:
    store, client, due = _waive_setup(tmp_path, "boss-1")

    response = client.post(
        f"/commissions/{due['id']}/waive",
        data={"week": "2026-09-14", "reason": "Other", "note": ""},
        follow_redirects=True,
    )

    assert b"Add a note" in response.data
    assert store.get_commission_payment(due["id"])["waived"] == 0
    store.close()


def test_boss_can_undo_a_waive(tmp_path) -> None:
    store, client, due = _waive_setup(tmp_path, "boss-1")
    store.waive_commission(due["id"], "LOA", actor_id="boss-1")

    client.post(f"/commissions/{due['id']}/waive", data={"week": "2026-09-14", "undo": "1"})

    assert store.get_commission_payment(due["id"])["waived"] == 0
    store.close()


def test_a_waived_commission_cant_be_marked_paid(tmp_path) -> None:
    store, client, due = _waive_setup(tmp_path, "boss-1")
    store.waive_commission(due["id"], "LOA", actor_id="boss-1")

    response = client.post(
        f"/commissions/{due['id']}/toggle-paid",
        data={"week": "2026-09-14"},
        follow_redirects=True,
    )

    assert b"Undo the waive" in response.data
    assert store.get_commission_payment(due["id"])["paid"] == 0
    store.close()


def test_manager_waive_queues_and_applies_once_boss_approves(tmp_path) -> None:
    store, client, due = _waive_setup(tmp_path, "manager-1")

    client.post(
        f"/commissions/{due['id']}/waive",
        data={"week": "2026-09-14", "reason": "LOA", "note": ""},
    )

    assert store.get_commission_payment(due["id"])["waived"] == 0
    pending = store.list_pending_changes("commission")
    assert [p["action"] for p in pending] == ["waive"]

    set_logged_in_session(client, discord_id="boss-1")
    client.post(f"/pending-changes/{pending[0]['id']}/approve", data={"week": "2026-09-14"})

    assert store.get_commission_payment(due["id"])["waive_reason"] == "LOA"
    store.close()


def test_commission_page_warns_about_last_weeks_unpaid_dues(tmp_path) -> None:
    from datetime import timedelta

    from hayes_bot.workflow import period_for_timestamp

    store = make_store(tmp_path)
    approve_profile(store, "employee-1", username="emp-disc", ingame_name="An Employee")
    this_week = period_for_timestamp(datetime.now().astimezone(IST))
    last_start = this_week.starts_on - timedelta(days=7)
    last_week = store.create_period(
        last_start.isoformat(), (last_start + timedelta(days=6)).isoformat()
    )
    store.ensure_commission_payments_for_period(last_week, amount_due_cents=150000)
    app = create_app(settings(hayes_sarkaar_discord_ids="admin-1"), store)
    client = app.test_client()
    set_logged_in_session(client, discord_id="admin-1")

    assert b"still unpaid for <strong>last week</strong>" in client.get("/commissions").data

    due = store.list_commission_payments(last_week)[0]
    store.waive_commission(due["id"], "LOA", actor_id="admin-1")
    assert b"still unpaid for <strong>last week</strong>" not in client.get("/commissions").data
    store.close()


def test_commission_reminder_banner_is_hidden_once_waived(tmp_path) -> None:
    store, client, patcher = _commission_client(tmp_path, _SUNDAY_EVENING)
    try:
        period_id = store.create_period("2026-09-14", "2026-09-20")
        store.ensure_commission_payments_for_period(period_id, amount_due_cents=50000)
        for row in store.list_commission_payments(period_id):
            store.waive_commission(row["id"], "LOA", actor_id="admin-1")
        assert b"is still pending" not in client.get("/submit").data
        assert "Waived · LOA".encode() in client.get("/my-submissions").data
    finally:
        patcher.stop()
        store.close()


def _hook_client(tmp_path, actor="admin-1", webhook="https://discord.com/api/webhooks/1/t"):
    store = make_store(tmp_path)
    approve_profile(store, "employee-1", username="emp-disc", ingame_name="An Employee")
    app = create_app(
        settings(hayes_sarkaar_discord_ids="admin-1", hayes_reminder_webhook_url=webhook),
        store,
    )
    client = app.test_client()
    set_logged_in_session(client, discord_id=actor)
    return store, client


def test_discord_hook_is_only_for_root(tmp_path) -> None:
    store, client = _hook_client(tmp_path, actor="boss-1")
    store.create_profile("boss-1", username="b", ingame_name="A Boss", cid="9", status="approved")
    store.set_profile_role("boss-1", "Boss", actor_id="admin-1")

    assert client.get("/discord-hook").status_code == 403
    assert client.post("/discord-hook/custom", data={"content": "hi"}).status_code == 403
    store.close()


def test_discord_hook_page_previews_the_tag_message(tmp_path) -> None:
    store, client = _hook_client(tmp_path)

    page = client.get("/discord-hook").data.decode()

    assert "Tag Everyone Who Hasn" in page
    assert "&lt;@employee-1&gt; — **$15,000** (this week $15,000)" in page
    store.close()


def test_tag_unpaid_pings_only_the_people_who_owe(tmp_path) -> None:
    store, client = _hook_client(tmp_path)

    with patch("hayes_bot.web.app.post_message") as post:
        response = client.post("/discord-hook/tag-unpaid", follow_redirects=True)

    assert b"Tagged 1 people" in response.data
    assert post.call_args.kwargs["user_ids"] == ["employee-1"]
    assert "discord_message_sent" in [
        e["event_type"] for e in store.list_audit_events(limit=10)
    ]
    store.close()


def test_send_reminder_tags_the_staff_role(tmp_path) -> None:
    store, client = _hook_client(tmp_path)

    with patch("hayes_bot.web.app.post_message") as post:
        client.post("/discord-hook/reminder")

    assert post.call_args.kwargs["role_ids"] == ["998649460705988688"]
    assert "<@&998649460705988688>" in post.call_args.args[1]
    store.close()


def test_custom_message_with_role_tag(tmp_path) -> None:
    store, client = _hook_client(tmp_path)

    with patch("hayes_bot.web.app.post_message") as post:
        client.post("/discord-hook/custom", data={"content": "Meeting at 9", "tag_role": "1"})

    assert post.call_args.args[1] == "Meeting at 9\n\n<@&998649460705988688>"
    assert post.call_args.kwargs["role_ids"] == ["998649460705988688"]
    store.close()


def test_discord_hook_without_webhook_says_so(tmp_path) -> None:
    store, client = _hook_client(tmp_path, webhook="")

    with patch("hayes_bot.web.app.post_message") as post:
        response = client.post(
            "/discord-hook/custom", data={"content": "hello"}, follow_redirects=True
        )

    post.assert_not_called()
    assert b"No Discord webhook is set up" in response.data
    store.close()


def test_impose_fine_twice_adds_six_thousand(tmp_path) -> None:
    store, client, due = _waive_setup(tmp_path, "boss-1")

    for _ in range(2):
        client.post(
            f"/commissions/{due['id']}/fine", data={"week": "2026-09-14", "decision": "impose"}
        )

    assert store.get_commission_payment(due["id"])["fine_cents"] == 600_000
    page = client.get("/commissions?week=2026-09-14").data
    assert b"+ $6000.00 fine" in page
    assert b"Add $3,000 Fine" in page
    store.close()


def test_root_marks_a_whole_week_paid_but_leaves_waived_dues(tmp_path) -> None:
    store, client, due = _waive_setup(tmp_path, "admin-1")
    period_id = due["period_id"]
    rows = store.list_commission_payments(period_id)
    waived = next(r for r in rows if r["discord_id"] == "employee-1")
    store.waive_commission(waived["id"], "LOA", actor_id="admin-1")
    # Picked up by the page's ensure step, so this week has one unpaid due.
    approve_profile(store, "employee-2", username="emp2", ingame_name="Another Employee")

    assert b"Mark All 1 Unpaid as Paid" in client.get("/commissions?week=2026-09-14").data
    response = client.post(
        "/commissions/mark-all-paid", data={"week": "2026-09-14"}, follow_redirects=True
    )

    assert b"paid for the week of 14 Sep" in response.data
    after = {r["discord_id"]: r for r in store.list_commission_payments(period_id)}
    assert after["employee-1"]["paid"] == 0 and after["employee-1"]["waived"] == 1
    assert all(r["paid"] for d, r in after.items() if d != "employee-1")
    assert b"Unpaid as Paid" not in client.get("/commissions?week=2026-09-14").data
    store.close()


def test_mark_all_paid_is_root_only(tmp_path) -> None:
    store, client, due = _waive_setup(tmp_path, "boss-1")

    assert client.post("/commissions/mark-all-paid", data={"week": "2026-09-14"}).status_code == 403
    assert store.get_commission_payment(due["id"])["paid"] == 0
    store.close()
