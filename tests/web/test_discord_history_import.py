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
    assert [(e["event_type"], e["event_date"]) for e in baali] == [
        ("Strike", "2026-09-23"),
        ("Strike", "2026-09-29"),
    ]
    # "Kenji" and "Akira" are the same person: one warning, one strike, not two.
    akira = store.list_employee_events(_record(store, "Akira Renji")["id"])
    assert [e["event_date"] for e in akira if e["event_type"] == "Strike"] == ["2026-09-14"]
    # A bare "Pardhan" finds Pardhan Singh.
    assert len(store.list_employee_events(_record(store, "Pardhan Singh")["id"])) == 4  # 3 warnings + 1 strike
    store.close()


def test_import_is_root_only(tmp_path) -> None:
    store, client = _setup(tmp_path)
    set_logged_in_session(client, discord_id="someone-else")

    assert client.get("/employees/import-discord-history").status_code in (302, 403)
    assert client.post("/employees/import-discord-history").status_code in (302, 403)
    assert store.list_employee_events() == []
    store.close()
