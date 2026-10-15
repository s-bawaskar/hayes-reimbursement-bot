from test_app import make_store, set_logged_in_session, settings

from hayes_bot.web.app import create_app


def _setup(tmp_path):
    store = make_store(tmp_path)
    for index, name in enumerate(("Akira Renji", "Leo Shelby", "Baali Singh", "Pardhan Singh")):
        store.create_employee_record(
            character_name=name, character_id=str(100 + index),
            date_joined="2026-01-01", actor_id="admin-1",
        )
    app = create_app(settings(hayes_sarkaar_discord_ids="admin-1"), store)
    client = app.test_client()
    set_logged_in_session(client, discord_id="admin-1")
    return store, client


def _record(store, name):
    return next(r for r in store.list_employee_records() if r["character_name"] == name)


def test_import_adds_matched_entries_once_and_chains_strikes(tmp_path) -> None:
    store, client = _setup(tmp_path)

    page = client.get("/employees/import-discord-history").data
    assert b"Will add" in page and b"No match" in page

    client.post("/employees/import-discord-history")
    client.post("/employees/import-discord-history")  # second run adds nothing

    baali = store.list_employee_events(_record(store, "Baali Singh")["id"])
    assert [(e["event_type"], e["event_date"]) for e in baali if e["event_type"] == "Strike"] == [
        ("Strike", "2026-09-23"),
        ("Strike", "2026-09-29"),
    ]
    # The 29/09 to 04/10 fine climbs $4k -> $14k and is still owed: one note.
    notes = [e["reason"] for e in baali if e["event_type"] == "Note"]
    assert "Commission fine $14,000 (29/09 to 04/10), climbed from $4,000; still owed" in notes
    # "Kenji" and "Akira" are the same person: one warning, one strike, not two.
    akira = store.list_employee_events(_record(store, "Akira Renji")["id"])
    assert [e["event_date"] for e in akira if e["event_type"] == "Strike"] == ["2026-09-14"]
    # A bare "Pardhan" finds Pardhan Singh.
    assert len(store.list_employee_events(_record(store, "Pardhan Singh")["id"])) == 7  # 3 warnings + 1 strike + 3 fine notes
    store.close()


def test_unmatched_name_can_be_picked_by_hand_and_rizu_is_kaleen(tmp_path) -> None:
    store, client = _setup(tmp_path)
    kaleen = store.create_employee_record(
        character_name="Kaleen Triparthi", character_id="200",
        date_joined="2026-01-01", actor_id="admin-1",
    )
    harshita = store.create_employee_record(
        character_name="Harshita Rao", character_id="201",
        date_joined="2026-01-01", actor_id="admin-1",
    )
    odd = store.create_employee_record(
        character_name="Oggy Boggy Jr", character_id="202",
        date_joined="2026-01-01", actor_id="admin-1",
    )

    client.post("/employees/import-discord-history", data={"map__zayn knox": str(odd)})

    assert [e["event_type"] for e in store.list_employee_events(kaleen)].count("Warning") == 1
    assert any(e["event_type"] == "Strike" for e in store.list_employee_events(kaleen))
    assert any(e["event_type"] == "Strike" for e in store.list_employee_events(harshita))
    assert any(e["reason"].startswith("Inactivity") for e in store.list_employee_events(odd))
    store.close()


def test_import_is_root_only(tmp_path) -> None:
    store, client = _setup(tmp_path)
    set_logged_in_session(client, discord_id="someone-else")

    assert client.get("/employees/import-discord-history").status_code in (302, 403)
    assert client.post("/employees/import-discord-history").status_code in (302, 403)
    assert store.list_employee_events() == []
    store.close()


def test_past_reinstatements_are_logged_without_touching_the_record(tmp_path) -> None:
    store, client = _setup(tmp_path)
    leo = _record(store, "Leo Shelby")
    before = (leo["status"], leo["position"], leo["date_left"])

    client.post("/employees/import-discord-history")

    events = store.list_employee_events(leo["id"])
    assert [(e["event_type"], e["event_date"]) for e in events if e["event_type"] in ("Left", "Rejoined")] == [
        ("Left", "2026-09-23"),
        ("Rejoined", "2026-10-02"),
    ]
    comeback = [e for e in events if e["event_type"] == "Rejoined"]
    assert [(e["event_date"], e["to_position"]) for e in comeback] == [("2026-10-02", "Mechanic")]
    after = _record(store, "Leo Shelby")
    assert (after["status"], after["position"], after["date_left"]) == before
    store.close()


def test_reinstate_button_brings_a_leaver_back_in_a_chosen_role(tmp_path) -> None:
    store, client = _setup(tmp_path)
    leo = _record(store, "Leo Shelby")["id"]
    store.add_employee_event(
        leo, event_type="Left", event_date="2026-09-25", leave_status="Resigned",
        actor_id="admin-1",
    )
    assert b"Reinstate" in client.get(f"/employees/{leo}/history").data

    client.post(
        f"/employees/{leo}/reinstate",
        data={"event_date": "2026-10-02", "position": "Mechanic", "reason": "Asked to return"},
    )

    record = _record(store, "Leo Shelby")
    assert (record["status"], record["position"], record["date_left"]) == ("Active", "Mechanic", None)
    last = store.list_employee_events(leo)[-1]
    assert last["event_type"] == "Rejoined"
    assert last["reason"] == "Reinstated as Mechanic - Asked to return"
    assert b'id="reinstate"' not in client.get(f"/employees/{leo}/history").data
    store.close()


def test_past_promotions_are_logged_as_intern_to_mechanic_without_moving_anyone(tmp_path) -> None:
    store, client = _setup(tmp_path)
    leo = _record(store, "Leo Shelby")

    client.post("/employees/import-discord-history")
    client.post("/employees/import-discord-history")

    promoted = [e for e in store.list_employee_events(leo["id"]) if e["event_type"] == "Promoted"]
    assert [(e["event_date"], e["from_position"], e["to_position"]) for e in promoted] == [
        ("2026-09-08", "Intern Mechanic", "Mechanic")
    ]
    assert _record(store, "Leo Shelby")["position"] == leo["position"]
    store.close()


def test_pages_are_never_cached_so_back_shows_the_latest_status(tmp_path) -> None:
    store, client = _setup(tmp_path)

    response = client.get("/employees")

    assert response.headers["Cache-Control"] == "no-store"
    store.close()
