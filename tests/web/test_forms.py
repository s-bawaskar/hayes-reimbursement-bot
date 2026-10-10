import base64

from test_app import approve_profile, make_store, set_logged_in_session, settings

from hayes_bot.web.app import create_app

SECRET = "forms-secret"
PNG = base64.b64encode(b"\x89PNG\r\n\x1a\nfake").decode()


def _resignation(cid="5049", name="Kaleen Tripathi") -> dict:
    return {
        "submitted_at": "2026-10-11T01:10:00+05:30",
        "answers": [
            {"question": "Email", "answer": "r@example.com"},
            {"question": "Discord Username", "answer": "rizumirza"},
            {"question": "Your Character Name", "answer": name},
            {"question": "Your Character CID", "answer": cid},
            {"question": "Your Phone Number", "answer": "445-7260"},
            {"question": "Date of Resignation", "answer": "2026-10-11"},
        ],
        "files": [
            {"question": "Photograph", "filename": "me.png", "mime_type": "image/png", "data": PNG}
        ],
    }


def _setup(tmp_path):
    store = make_store(tmp_path)
    approve_profile(store, "mgr-1", ingame_name="A Manager")
    store.set_profile_role("mgr-1", "Manager", actor_id="admin-1")
    approve_profile(store, "boss-1", ingame_name="Robin Mutneja")
    store.set_profile_role("boss-1", "Boss", actor_id="admin-1")
    approve_profile(store, "user-1")
    app = create_app(
        settings(hayes_sarkaar_discord_ids="admin-1", hayes_forms_webhook_secret=SECRET), store
    )
    return store, app.test_client()


def _post(client, form_type, body, secret=SECRET):
    return client.post(f"/api/forms/{form_type}", json=body, headers={"X-Forms-Secret": secret})


def test_intake_requires_the_shared_secret(tmp_path) -> None:
    store, client = _setup(tmp_path)
    assert _post(client, "resignation", _resignation(), secret="wrong").status_code == 401
    assert _post(client, "resignation", _resignation(), secret="").status_code == 401
    assert store.list_form_submissions("resignation") == []
    store.close()


def test_intake_is_closed_when_no_secret_is_configured(tmp_path) -> None:
    store = make_store(tmp_path)
    client = create_app(settings(), store).test_client()
    assert _post(client, "resignation", _resignation(), secret="").status_code == 401
    store.close()


def test_intake_stores_answers_files_and_ignores_retries(tmp_path) -> None:
    store, client = _setup(tmp_path)
    first = _post(client, "resignation", _resignation())
    again = _post(client, "resignation", _resignation())

    assert (first.status_code, first.json["created"]) == (201, True)
    assert (again.status_code, again.json["created"]) == (200, False)
    rows = store.list_form_submissions("resignation")
    assert len(rows) == 1
    row = rows[0]
    assert (row["character_name"], row["character_id"], row["discord_username"]) == (
        "Kaleen Tripathi",
        "5049",
        "rizumirza",
    )
    assert len(store.list_form_files(row["id"])) == 1
    assert _post(client, "bogus", _resignation()).status_code == 404
    store.close()


def test_manager_sees_the_response_and_a_regular_user_does_not(tmp_path) -> None:
    store, client = _setup(tmp_path)
    _post(client, "resignation", _resignation())
    sid = store.list_form_submissions("resignation")[0]["id"]

    set_logged_in_session(client, discord_id="mgr-1")
    assert b"Kaleen Tripathi" in client.get("/forms/resignations").data
    detail = client.get(f"/forms/submission/{sid}").data
    assert b"Date of Resignation" in detail and b"me.png" in detail
    file_id = store.list_form_files(sid)[0]["id"]
    assert client.get(f"/forms/file/{file_id}").mimetype == "image/png"

    set_logged_in_session(client, discord_id="user-1")
    assert client.get("/forms/resignations").status_code == 403
    assert client.get(f"/forms/file/{file_id}").status_code == 403
    store.close()


def test_accepting_an_application_adds_the_roster_record_once(tmp_path) -> None:
    store, client = _setup(tmp_path)
    body = _resignation(cid="7001", name="New Hire")
    _post(client, "application", body)
    sid = store.list_form_submissions("application")[0]["id"]

    set_logged_in_session(client, discord_id="mgr-1")
    response = client.post(
        f"/forms/submission/{sid}/decide", data={"decision": "accept"}, follow_redirects=True
    )

    assert b"Added to Employee Records" in response.data
    record = store.find_employee_record_by_character_id("7001")
    assert (record["character_name"], record["status"]) == ("New Hire", "Active")
    again = client.post(f"/forms/submission/{sid}/decide", data={"decision": "reject"})
    assert store.get_form_submission(sid)["status"] == "Accepted"
    assert again.status_code == 302
    store.close()


def test_accepted_resignation_marks_roster_then_boss_issues_noc(tmp_path) -> None:
    store, client = _setup(tmp_path)
    store.create_employee_record(
        character_name="Kaleen Tripathi",
        character_id="5049",
        date_joined="2026-09-01",
        actor_id="admin-1",
    )
    _post(client, "resignation", _resignation())
    sid = store.list_form_submissions("resignation")[0]["id"]

    set_logged_in_session(client, discord_id="mgr-1")
    client.post(f"/forms/submission/{sid}/decide", data={"decision": "accept"})
    record = store.find_employee_record_by_character_id("5049")
    assert (record["status"], record["date_left"], record["noc_status"]) == (
        "Resigned",
        "2026-10-11",
        "Pending",
    )

    noc = {"position": "Intern Mechanic", "noc_date": "2026-10-11"}
    assert client.post(f"/forms/submission/{sid}/noc", data=noc).status_code == 403
    assert client.get(f"/forms/submission/{sid}/noc").status_code == 404

    set_logged_in_session(client, discord_id="boss-1")
    issued = client.post(f"/forms/submission/{sid}/noc", data=noc, follow_redirects=True)
    assert b"Kaleen Tripathi (5049)" in issued.data
    assert b"Intern Mechanic" in issued.data and b"11/10/2026" in issued.data
    assert b"Robin Mutneja" in issued.data
    assert store.find_employee_record_by_character_id("5049")["noc_status"] == "Cleared"
    events = [e["event_type"] for e in store.list_audit_events(limit=20)]
    assert "noc_issued" in events and "form_submission_accepted" in events
    store.close()


def test_noc_needs_an_accepted_resignation(tmp_path) -> None:
    store, client = _setup(tmp_path)
    _post(client, "resignation", _resignation())
    sid = store.list_form_submissions("resignation")[0]["id"]
    set_logged_in_session(client, discord_id="boss-1")

    response = client.post(
        f"/forms/submission/{sid}/noc",
        data={"position": "Mechanic", "noc_date": "2026-10-11"},
        follow_redirects=True,
    )

    assert b"Accept the resignation before issuing a NOC" in response.data
    assert store.get_form_submission(sid)["noc_issued_at"] is None
    store.close()
