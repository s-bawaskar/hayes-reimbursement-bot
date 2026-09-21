from unittest.mock import patch

from hayes_bot.config import Settings
from hayes_bot.storage import ReceiptStore
from hayes_bot.web.app import create_app
from hayes_bot.web.auth import AuthenticatedUser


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


def make_store(tmp_path) -> ReceiptStore:
    return ReceiptStore(tmp_path / "hayes.sqlite3")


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
    index_response = client.get("/")
    assert index_response.status_code == 200
    assert b"logged in as Sarkaar" in index_response.data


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

    logout_response = client.get("/logout")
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


def test_get_submit_form_lists_existing_tickets(tmp_path) -> None:
    store = make_store(tmp_path)
    store.create_ticket(
        employee_name="Employee One", cid="100", created_by="admin-1", guild_id="guild-1"
    )
    app = create_app(settings(), store)
    client = app.test_client()
    set_logged_in_session(client)

    response = client.get("/submit")

    assert response.status_code == 200
    assert b"Employee One" in response.data
    store.close()


def test_post_submit_auto_approves_a_clean_eligible_receipt(tmp_path) -> None:
    store = make_store(tmp_path)
    ticket_id = store.create_ticket(
        employee_name="Employee One", cid="100", created_by="admin-1", guild_id="guild-1"
    )
    app = create_app(settings(), store)
    client = app.test_client()
    set_logged_in_session(client, discord_id="user-1", username="Sarkaar")

    response = client.post(
        "/submit",
        data={"ticket_id": str(ticket_id), "content": "Repairs: Door x1\nDiscount: -100%"},
    )

    assert response.status_code == 302
    result = client.get(response.location)
    assert result.status_code == 200
    assert b"Approved" in result.data

    receipts = store.list_receipts_by_submitter("user-1")
    assert len(receipts) == 1
    assert receipts[0]["status"] == "approved"
    assert receipts[0]["contribution_cents"] > 0
    assert receipts[0]["ticket_id"] == ticket_id
    store.close()


def test_post_submit_queues_a_review_required_receipt_at_zero(tmp_path) -> None:
    store = make_store(tmp_path)
    ticket_id = store.create_ticket(
        employee_name="Employee One", cid="100", created_by="admin-1", guild_id="guild-1"
    )
    app = create_app(settings(), store)
    client = app.test_client()
    set_logged_in_session(client)

    response = client.post(
        "/submit",
        data={"ticket_id": str(ticket_id), "content": "no percentage or repairs line here"},
    )

    assert response.status_code == 302
    result = client.get(response.location)
    assert result.status_code == 200
    assert b"Queued for review" in result.data

    receipts = store.list_receipts_by_submitter("user-1")
    assert receipts[0]["status"] == "review_required"
    assert receipts[0]["contribution_cents"] == 0
    store.close()


def test_post_submit_can_create_a_new_ticket_inline(tmp_path) -> None:
    store = make_store(tmp_path)
    app = create_app(settings(), store)
    client = app.test_client()
    set_logged_in_session(client)

    response = client.post(
        "/submit",
        data={
            "new_employee_name": "Brand New Employee",
            "new_cid": "9999",
            "new_guild_id": "guild-1",
            "content": "Repairs: Door x1\nDiscount: -100%",
        },
    )

    assert response.status_code == 302
    receipts = store.list_receipts_by_submitter("user-1")
    assert len(receipts) == 1
    tickets = store.list_tickets()
    assert any(ticket["employee_name"] == "Brand New Employee" for ticket in tickets)
    store.close()


def test_post_submit_requires_receipt_text(tmp_path) -> None:
    store = make_store(tmp_path)
    ticket_id = store.create_ticket(
        employee_name="Employee One", cid="100", created_by="admin-1", guild_id="guild-1"
    )
    app = create_app(settings(), store)
    client = app.test_client()
    set_logged_in_session(client)

    response = client.post("/submit", data={"ticket_id": str(ticket_id), "content": "  "})

    assert response.status_code == 400
    assert store.list_receipts_by_submitter("user-1") == []
    store.close()


def test_post_submit_requires_a_ticket_selection_or_new_ticket(tmp_path) -> None:
    store = make_store(tmp_path)
    app = create_app(settings(), store)
    client = app.test_client()
    set_logged_in_session(client)

    response = client.post("/submit", data={"content": "Repairs: Door x1\nDiscount: -100%"})

    assert response.status_code == 400
    assert store.list_receipts_by_submitter("user-1") == []
    store.close()


def test_my_submissions_only_shows_the_logged_in_users_receipts(tmp_path) -> None:
    store = make_store(tmp_path)
    ticket_id = store.create_ticket(
        employee_name="Employee One", cid="100", created_by="admin-1", guild_id="guild-1"
    )
    app = create_app(settings(), store)
    client = app.test_client()

    set_logged_in_session(client, discord_id="user-1", username="Sarkaar")
    client.post(
        "/submit",
        data={"ticket_id": str(ticket_id), "content": "Repairs: Door x1\nDiscount: -100%"},
    )

    set_logged_in_session(client, discord_id="user-2", username="Someone Else")
    client.post(
        "/submit",
        data={"ticket_id": str(ticket_id), "content": "Repairs: Window x1\nDiscount: -100%"},
    )

    response = client.get("/my-submissions")

    assert response.status_code == 200
    assert response.data.count(b"<tr>") == 2  # header row + exactly this user's one receipt
    assert len(store.list_receipts_by_submitter("user-1")) == 1
    assert len(store.list_receipts_by_submitter("user-2")) == 1
    store.close()


def test_submission_result_hides_another_users_receipt(tmp_path) -> None:
    store = make_store(tmp_path)
    ticket_id = store.create_ticket(
        employee_name="Employee One", cid="100", created_by="admin-1", guild_id="guild-1"
    )
    app = create_app(settings(), store)
    client = app.test_client()

    set_logged_in_session(client, discord_id="user-1", username="Sarkaar")
    submit_response = client.post(
        "/submit",
        data={"ticket_id": str(ticket_id), "content": "Repairs: Door x1\nDiscount: -100%"},
    )
    confirmation_url = submit_response.location

    set_logged_in_session(client, discord_id="user-2", username="Someone Else")
    response = client.get(confirmation_url)

    assert response.status_code == 404
    store.close()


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


def test_admin_dashboard_shows_every_submitters_receipts(tmp_path) -> None:
    store = make_store(tmp_path)
    ticket_id = store.create_ticket(
        employee_name="Employee One", cid="100", created_by="admin-1", guild_id="guild-1"
    )
    store.add_admin("admin-1", "guild-1", granted_by="owner-1")
    app = create_app(settings(), store)
    client = app.test_client()

    set_logged_in_session(client, discord_id="user-1")
    client.post(
        "/submit",
        data={"ticket_id": str(ticket_id), "content": "Repairs: Door x1\nDiscount: -100%"},
    )
    set_logged_in_session(client, discord_id="user-2")
    client.post(
        "/submit",
        data={"ticket_id": str(ticket_id), "content": "Repairs: Window x1\nDiscount: -100%"},
    )

    set_logged_in_session(client, discord_id="admin-1")
    response = client.get("/admin")

    assert response.status_code == 200
    assert b"user-1" in response.data
    assert b"user-2" in response.data
    store.close()


def test_admin_reject_reverses_an_approved_receipts_contribution(tmp_path) -> None:
    store = make_store(tmp_path)
    ticket_id = store.create_ticket(
        employee_name="Employee One", cid="100", created_by="admin-1", guild_id="guild-1"
    )
    store.add_admin("admin-1", "guild-1", granted_by="owner-1")
    app = create_app(settings(), store)
    client = app.test_client()

    set_logged_in_session(client, discord_id="user-1")
    client.post(
        "/submit",
        data={"ticket_id": str(ticket_id), "content": "Repairs: Door x1\nDiscount: -100%"},
    )
    receipt = store.list_receipts_by_submitter("user-1")[0]
    assert receipt["status"] == "approved"
    assert receipt["contribution_cents"] > 0

    set_logged_in_session(client, discord_id="admin-1")
    response = client.post(
        f"/admin/reject/{receipt['id']}", data={"reason": "Duplicate submission"}
    )

    assert response.status_code == 302
    assert response.location == "/admin"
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
    ticket_id = store.create_ticket(
        employee_name="Employee One", cid="100", created_by="admin-1", guild_id="guild-1"
    )
    store.add_admin("admin-1", "guild-1", granted_by="owner-1")
    app = create_app(settings(), store)
    client = app.test_client()

    set_logged_in_session(client, discord_id="user-1")
    client.post(
        "/submit",
        data={"ticket_id": str(ticket_id), "content": "Repairs: Door x1\nDiscount: -100%"},
    )
    receipt = store.list_receipts_by_submitter("user-1")[0]

    set_logged_in_session(client, discord_id="admin-1")
    response = client.post(f"/admin/reject/{receipt['id']}", data={"reason": "   "})

    assert response.status_code == 400
    unchanged = store.get_receipt_by_id(receipt["id"])
    assert unchanged["status"] == "approved"
    store.close()


def test_admin_reject_rejects_an_already_rejected_receipt(tmp_path) -> None:
    store = make_store(tmp_path)
    ticket_id = store.create_ticket(
        employee_name="Employee One", cid="100", created_by="admin-1", guild_id="guild-1"
    )
    store.add_admin("admin-1", "guild-1", granted_by="owner-1")
    app = create_app(settings(), store)
    client = app.test_client()

    set_logged_in_session(client, discord_id="user-1")
    client.post(
        "/submit",
        data={"ticket_id": str(ticket_id), "content": "no percentage or repairs line here"},
    )
    receipt = store.list_receipts_by_submitter("user-1")[0]
    assert receipt["status"] == "review_required"

    set_logged_in_session(client, discord_id="admin-1")
    response = client.post(
        f"/admin/reject/{receipt['id']}", data={"reason": "Not eligible anyway"}
    )

    assert response.status_code == 400
    store.close()


def test_admin_reject_requires_admin_access(tmp_path) -> None:
    store = make_store(tmp_path)
    ticket_id = store.create_ticket(
        employee_name="Employee One", cid="100", created_by="admin-1", guild_id="guild-1"
    )
    app = create_app(settings(), store)
    client = app.test_client()

    set_logged_in_session(client, discord_id="user-1")
    client.post(
        "/submit",
        data={"ticket_id": str(ticket_id), "content": "Repairs: Door x1\nDiscount: -100%"},
    )
    receipt = store.list_receipts_by_submitter("user-1")[0]

    set_logged_in_session(client, discord_id="user-1")
    response = client.post(
        f"/admin/reject/{receipt['id']}", data={"reason": "I reject my own receipt"}
    )

    assert response.status_code == 403
    store.close()


def test_admin_reject_is_scoped_to_the_receipts_own_guild(tmp_path) -> None:
    store = make_store(tmp_path)
    ticket_id = store.create_ticket(
        employee_name="Employee One", cid="100", created_by="admin-1", guild_id="guild-1"
    )
    store.add_admin("admin-2", "guild-2", granted_by="owner-2")
    app = create_app(settings(), store)
    client = app.test_client()

    set_logged_in_session(client, discord_id="user-1")
    client.post(
        "/submit",
        data={"ticket_id": str(ticket_id), "content": "Repairs: Door x1\nDiscount: -100%"},
    )
    receipt = store.list_receipts_by_submitter("user-1")[0]
    assert receipt["status"] == "approved"

    set_logged_in_session(client, discord_id="admin-2")
    response = client.post(
        f"/admin/reject/{receipt['id']}", data={"reason": "Guild A admin trying to act"}
    )

    assert response.status_code == 403
    unchanged = store.get_receipt_by_id(receipt["id"])
    assert unchanged["status"] == "approved"
    store.close()


def test_admin_reject_hides_the_button_for_an_out_of_scope_receipt(tmp_path) -> None:
    store = make_store(tmp_path)
    ticket_id = store.create_ticket(
        employee_name="Employee One", cid="100", created_by="admin-1", guild_id="guild-1"
    )
    store.add_admin("admin-2", "guild-2", granted_by="owner-2")
    app = create_app(settings(), store)
    client = app.test_client()

    set_logged_in_session(client, discord_id="user-1")
    client.post(
        "/submit",
        data={"ticket_id": str(ticket_id), "content": "Repairs: Door x1\nDiscount: -100%"},
    )
    receipt = store.list_receipts_by_submitter("user-1")[0]

    set_logged_in_session(client, discord_id="admin-2")
    response = client.get("/admin")

    assert response.status_code == 200
    assert f'/admin/reject/{receipt["id"]}'.encode() not in response.data
    store.close()
