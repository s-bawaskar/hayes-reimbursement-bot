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


def test_agreement_responses_land_on_their_own_page(tmp_path) -> None:
    store, client = _setup(tmp_path)
    assert _post(client, "agreement", _resignation(name="Agreed Person")).status_code == 201

    set_logged_in_session(client, discord_id="mgr-1")
    page = client.get("/forms/agreements")
    assert page.status_code == 200 and b"Agreed Person" in page.data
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
    assert b"Robin Mutneja" in issued.data and b"noc-signature.png" in issued.data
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


def test_a_newer_response_from_the_same_person_replaces_the_undecided_one(tmp_path) -> None:
    store, client = _setup(tmp_path)
    first = _resignation()
    second = _resignation()
    second["submitted_at"] = "2026-10-12T09:00:00+05:30"
    second["answers"][5]["answer"] = "2026-10-20"
    older = _resignation()
    older["submitted_at"] = "2026-10-01T09:00:00+05:30"

    _post(client, "resignation", first)
    again = _post(client, "resignation", second)
    _post(client, "resignation", older)

    assert again.json["created"] is False
    rows = store.list_form_submissions("resignation")
    assert len(rows) == 1
    assert rows[0]["submitted_at"] == "2026-10-12T09:00:00+05:30"
    assert "2026-10-20" in rows[0]["answers_json"]
    store.close()


def test_a_new_response_after_a_decision_stays_separate(tmp_path) -> None:
    store, client = _setup(tmp_path)
    _post(client, "application", _resignation(cid="7001"))
    sid = store.list_form_submissions("application")[0]["id"]
    store.decide_form_submission(sid, status="Rejected", note="", actor_id="admin-1")
    later = _resignation(cid="7001")
    later["submitted_at"] = "2026-10-15T09:00:00+05:30"

    _post(client, "application", later)

    assert len(store.list_form_submissions("application")) == 2
    store.close()


def test_root_removes_existing_duplicates_and_others_cannot(tmp_path) -> None:
    store, client = _setup(tmp_path)
    for when in ("2026-10-01", "2026-10-05", "2026-10-09"):
        store.create_form_submission(
            form_type="application",
            answers=[{"question": "Your Character ID", "answer": "7001"}],
            files=[],
            submitted_at=f"{when}T09:00:00+05:30",
        )
    # The intake merge keeps these apart only when written around it, so
    # force three rows the way the old import could have left them.
    store._connection.execute(
        "UPDATE form_submissions SET status = 'New', character_id = '7001'"
    )
    store._connection.commit()

    set_logged_in_session(client, discord_id="mgr-1")
    assert client.post("/forms/applications/remove-duplicates").status_code == 403

    set_logged_in_session(client, discord_id="admin-1")
    response = client.post("/forms/applications/remove-duplicates", follow_redirects=True)
    assert response.status_code == 200
    rows = store.list_form_submissions("application")
    assert [r["submitted_at"] for r in rows] == ["2026-10-09T09:00:00+05:30"]
    store.close()


def test_bulk_close_marks_selected_without_touching_the_roster(tmp_path) -> None:
    store, client = _setup(tmp_path)
    for minute, cid in enumerate(("7001", "7002", "7003")):
        body = _resignation(cid=cid, name=f"Person {cid}")
        body["submitted_at"] = f"2026-10-11T01:0{minute}:00+05:30"
        _post(client, "application", body)
    ids = [r["id"] for r in store.list_form_submissions("application")]
    set_logged_in_session(client, discord_id="mgr-1")

    client.post(
        "/forms/applications/close", data={"decision": "accept", "ids": [str(i) for i in ids[:2]]}
    )

    statuses = sorted(r["status"] for r in store.list_form_submissions("application"))
    assert statuses == ["Accepted", "Accepted", "New"]
    assert store.find_employee_record_by_character_id("7001") is None
    store.close()


def test_noc_is_always_signed_by_robin_even_when_sarkaar_issues_it(tmp_path) -> None:
    store, client = _setup(tmp_path)
    _post(client, "resignation", _resignation())
    sid = store.list_form_submissions("resignation")[0]["id"]
    store.decide_form_submission(sid, status="Accepted", note="", actor_id="admin-1")
    set_logged_in_session(client, discord_id="admin-1")

    page = client.post(
        f"/forms/submission/{sid}/noc",
        data={"position": "Mechanic", "noc_date": "2026-10-11"},
        follow_redirects=True,
    ).data

    assert b"Robin Mutneja" in page and b"noc-signature.png" in page
    assert b"Sarkaar" not in page
    store.close()


def _dm_setup(tmp_path, monkeypatch, **overrides):
    store = make_store(tmp_path)
    approve_profile(store, "mgr-1", ingame_name="A Manager")
    store.set_profile_role("mgr-1", "Manager", actor_id="admin-1")
    app = create_app(
        settings(
            hayes_sarkaar_discord_ids="admin-1",
            hayes_forms_webhook_secret=SECRET,
            **overrides,
        ),
        store,
    )
    client = app.test_client()
    sent = []
    monkeypatch.setattr(
        "hayes_bot.web.app.resolve_user_id",
        lambda token, guild, *, user_id, username: user_id or "555",
    )
    monkeypatch.setattr("hayes_bot.web.app.send_dm", lambda token, uid, text: sent.append((uid, text)))
    _post(client, "application", _resignation(cid="7001", name="New Hire"))
    set_logged_in_session(client, discord_id="mgr-1")
    return store, client, sent


def test_accepting_dms_the_applicant_and_records_it(tmp_path, monkeypatch) -> None:
    store, client, sent = _dm_setup(
        tmp_path, monkeypatch, hayes_discord_bot_token="tok", hayes_discord_guild_id="9"
    )
    sid = store.list_form_submissions("application")[0]["id"]

    page = client.post(
        f"/forms/submission/{sid}/decide", data={"decision": "accept"}, follow_redirects=True
    ).data

    assert b"Applicant DMed" in page
    assert sent[0][0] == "555" and "accepted" in sent[0][1] and "New Hire" in sent[0][1]
    assert store.get_form_submission(sid)["dm_status"] == "sent"


def test_a_failed_dm_does_not_block_the_decision_and_can_be_resent(tmp_path, monkeypatch) -> None:
    from hayes_bot.discord_dm import DiscordDMError

    store, client, sent = _dm_setup(
        tmp_path, monkeypatch, hayes_discord_bot_token="tok", hayes_discord_guild_id="9"
    )
    sid = store.list_form_submissions("application")[0]["id"]

    def refuse(token, uid, text):
        raise DiscordDMError("they don't accept DMs from this server's members")

    monkeypatch.setattr("hayes_bot.web.app.send_dm", refuse)
    page = client.post(
        f"/forms/submission/{sid}/decide",
        data={"decision": "reject", "note": "Need more playtime"},
        follow_redirects=True,
    ).data
    row = store.get_form_submission(sid)
    assert row["status"] == "Rejected" and row["dm_status"] == "failed"
    assert b"DM failed" in page and b"Resend DM" in page

    monkeypatch.setattr("hayes_bot.web.app.send_dm", lambda token, uid, text: sent.append(text))
    client.post(f"/forms/submission/{sid}/dm")
    assert store.get_form_submission(sid)["dm_status"] == "sent"
    assert "Need more playtime" in sent[0]


def test_no_dm_without_a_bot(tmp_path, monkeypatch) -> None:
    store, client, sent = _dm_setup(tmp_path, monkeypatch)
    sid = store.list_form_submissions("application")[0]["id"]

    page = client.post(
        f"/forms/submission/{sid}/decide", data={"decision": "accept"}, follow_redirects=True
    ).data

    assert b"no Discord bot configured" in page and sent == []


def test_bulk_close_sends_no_dms(tmp_path, monkeypatch) -> None:
    store, client, sent = _dm_setup(
        tmp_path, monkeypatch, hayes_discord_bot_token="tok", hayes_discord_guild_id="9"
    )
    sid = store.list_form_submissions("application")[0]["id"]

    client.post("/forms/applications/close", data={"decision": "accept", "ids": [str(sid)]})

    assert sent == [] and store.get_form_submission(sid)["dm_status"] is None
