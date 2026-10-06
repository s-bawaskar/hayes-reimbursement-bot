from test_app import approve_profile, make_store, set_logged_in_session, settings

from hayes_bot.web.app import create_app

UNREADABLE = "Repairs: Bumper x1\nDiscount: -100%"


def _review_receipt(tmp_path):
    store = make_store(tmp_path)
    approve_profile(store, "user-1")
    approve_profile(store, "boss-1", ingame_name="A Boss")
    store.set_profile_role("boss-1", "Boss", actor_id="admin-1")
    app = create_app(settings(hayes_sarkaar_discord_ids="admin-1"), store)
    client = app.test_client()
    set_logged_in_session(client, discord_id="user-1")
    client.post("/submit", data={"content": UNREADABLE})
    receipt = store.list_receipts_by_submitter("user-1")[0]
    assert receipt["status"] == "review_required"
    return store, client, receipt


def test_root_approves_an_unreadable_receipt_at_a_typed_amount(tmp_path) -> None:
    store, client, receipt = _review_receipt(tmp_path)
    set_logged_in_session(client, discord_id="admin-1")

    page = client.get("/admin/submitter/user-1").data
    assert b"Set Amount" in page and b"Approve With Your Own Amount" in page

    response = client.post(
        f"/admin/approve-amount/{receipt['id']}",
        data={"amount": "$1,250.50", "note": "Bumper priced like a door"},
        follow_redirects=True,
    )

    assert b"approved for $1250.50" in response.data
    approved = store.get_receipt_by_id(receipt["id"])
    assert (approved["status"], approved["contribution_cents"]) == ("approved", 125_050)
    assert b"amount entered by hand" in response.data
    assert b"Bumper priced like a door" in response.data
    events = [e["event_type"] for e in store.list_audit_events(limit=10)]
    assert "receipt_manually_approved" in events
    store.close()


def test_manual_amount_is_root_only(tmp_path) -> None:
    store, client, receipt = _review_receipt(tmp_path)
    set_logged_in_session(client, discord_id="boss-1")

    assert b"Set Amount" not in client.get("/admin/submitter/user-1").data
    response = client.post(f"/admin/approve-amount/{receipt['id']}", data={"amount": "100"})

    assert response.status_code == 403
    assert store.get_receipt_by_id(receipt["id"])["status"] == "review_required"
    store.close()


def test_manual_amount_only_for_receipts_in_review(tmp_path) -> None:
    store, client, receipt = _review_receipt(tmp_path)
    set_logged_in_session(client, discord_id="admin-1")
    client.post(f"/admin/approve-amount/{receipt['id']}", data={"amount": "100"})

    response = client.post(
        f"/admin/approve-amount/{receipt['id']}", data={"amount": "999"}, follow_redirects=True
    )

    assert b"Only a review-required receipt" in response.data
    assert store.get_receipt_by_id(receipt["id"])["contribution_cents"] == 10_000
    store.close()


def test_manual_amount_rejects_bad_input(tmp_path) -> None:
    store, client, receipt = _review_receipt(tmp_path)
    set_logged_in_session(client, discord_id="admin-1")

    response = client.post(
        f"/admin/approve-amount/{receipt['id']}", data={"amount": "abc"}, follow_redirects=True
    )

    assert b"Amount must be a number" in response.data
    assert store.get_receipt_by_id(receipt["id"])["status"] == "review_required"
    store.close()
