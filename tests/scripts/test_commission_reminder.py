import json
import sys
from datetime import datetime
from pathlib import Path
from unittest.mock import MagicMock, patch

sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "scripts"))

from commission_reminder import run  # noqa: E402

from hayes_bot.discord_webhook import post_message, reminder_message  # noqa: E402
from hayes_bot.storage import ReceiptStore  # noqa: E402
from hayes_bot.workflow import IST, period_for_timestamp  # noqa: E402

ROLE_ID = "998649460705988688"
SUNDAY_6PM = datetime(2026, 10, 11, 18, 0, tzinfo=IST)
WEBHOOK = "https://discord.com/api/webhooks/1/token"


def staffed_database(path: Path) -> None:
    store = ReceiptStore(path)
    store.create_profile("u-alice", username="a", ingame_name="Alice", cid="1", status="approved")
    store.create_profile("u-bob", username="b", ingame_name="Bob", cid="2", status="approved")
    store.create_profile("u-boss", username="c", ingame_name="Bossman", cid="3", status="approved")
    store.set_profile_role("u-boss", "Boss", actor_id="test")
    store.create_profile("u-root", username="d", ingame_name="Root", cid="4", status="approved")
    store.create_profile("u-new", username="e", ingame_name="Newbie", cid="5", status="pending")
    store.close()


def mark_paid(path: Path, discord_id: str) -> None:
    store = ReceiptStore(path)
    window = period_for_timestamp(SUNDAY_6PM)
    period_id = store.create_period(window.starts_on.isoformat(), window.ends_on.isoformat())
    store.ensure_commission_payments_for_period(period_id, amount_due_cents=100)
    for row in store.list_commission_payments(period_id):
        if row["discord_id"] == discord_id:
            store.set_commission_paid(row["id"], True, actor_id="test")
    store.close()


def run_reminder(tmp_path: Path, **overrides) -> tuple[str, MagicMock]:
    kwargs = {
        "database": tmp_path / "hayes.sqlite3",
        "state_file": tmp_path / "state",
        "webhook_url": WEBHOOK,
        "role_id": ROLE_ID,
        "exclude_discord_ids": {"u-root"},
        "now_ist": SUNDAY_6PM,
    }
    kwargs.update(overrides)
    with patch("commission_reminder.post_message") as post:
        result = run(**kwargs)
    return result, post


def test_lists_only_approved_non_exempt_unpaid_staff(tmp_path) -> None:
    staffed_database(tmp_path / "hayes.sqlite3")
    mark_paid(tmp_path / "hayes.sqlite3", "u-bob")

    result, post = run_reminder(tmp_path)

    content = post.call_args.args[1]
    assert f"<@&{ROLE_ID}>" in content
    assert "Alice" in content
    for left_out in ("Bob", "Bossman", "Root", "Newbie"):
        assert left_out not in content
    assert "1 unpaid" in result


def test_says_all_paid_when_nobody_owes(tmp_path) -> None:
    staffed_database(tmp_path / "hayes.sqlite3")
    mark_paid(tmp_path / "hayes.sqlite3", "u-alice")
    mark_paid(tmp_path / "hayes.sqlite3", "u-bob")

    _, post = run_reminder(tmp_path)

    assert "All commissions for this week are paid" in post.call_args.args[1]


def test_posts_only_once_per_week(tmp_path) -> None:
    staffed_database(tmp_path / "hayes.sqlite3")

    run_reminder(tmp_path)
    result, post = run_reminder(tmp_path, now_ist=SUNDAY_6PM.replace(hour=21))

    post.assert_not_called()
    assert "already posted" in result


def test_does_nothing_outside_sunday_evening(tmp_path) -> None:
    staffed_database(tmp_path / "hayes.sqlite3")

    for now in (
        SUNDAY_6PM.replace(hour=17, minute=59),
        datetime(2026, 10, 12, 9, 0, tzinfo=IST),  # Monday catch-up after a reboot
    ):
        _, post = run_reminder(tmp_path, now_ist=now)
        post.assert_not_called()


def test_force_posts_anytime_and_ignores_state(tmp_path) -> None:
    staffed_database(tmp_path / "hayes.sqlite3")
    run_reminder(tmp_path)

    _, post = run_reminder(tmp_path, now_ist=datetime(2026, 10, 7, 10, 0, tzinfo=IST), force=True)

    post.assert_called_once()


def test_without_webhook_logs_instead_of_posting(tmp_path) -> None:
    staffed_database(tmp_path / "hayes.sqlite3")

    result, post = run_reminder(tmp_path, webhook_url="")

    post.assert_not_called()
    assert "not set" in result
    assert not (tmp_path / "state").exists()


def test_long_list_stays_within_discord_limit() -> None:
    names = [f"Staff member number {i}" for i in range(200)]

    content = reminder_message(ROLE_ID, names)

    assert len(content) <= 2000
    assert "more" in content.splitlines()[-3]


def test_post_only_allows_pinging_the_role() -> None:
    response = MagicMock(status=204)
    response.__enter__.return_value = response
    with patch(
        "hayes_bot.discord_webhook.urllib.request.urlopen", return_value=response
    ) as urlopen:
        post_message(WEBHOOK, "hi @everyone", role_ids=[ROLE_ID])

    request = urlopen.call_args.args[0]
    payload = json.loads(request.data)
    assert payload["allowed_mentions"] == {"parse": [], "roles": [ROLE_ID], "users": []}
    assert payload["username"] == "Hayes Auto Body Shop"
    assert payload["avatar_url"].endswith("/static/hayes-logo.png")
    assert request.get_header("User-agent").startswith("hayes-commission-reminder")


def test_waived_staff_are_left_out(tmp_path) -> None:
    staffed_database(tmp_path / "hayes.sqlite3")
    store = ReceiptStore(tmp_path / "hayes.sqlite3")
    window = period_for_timestamp(SUNDAY_6PM)
    period_id = store.create_period(window.starts_on.isoformat(), window.ends_on.isoformat())
    store.ensure_commission_payments_for_period(period_id, amount_due_cents=100)
    alice = next(
        r for r in store.list_commission_payments(period_id) if r["discord_id"] == "u-alice"
    )
    store.waive_commission(alice["id"], "LOA", actor_id="test")
    store.close()

    _, post = run_reminder(tmp_path)

    content = post.call_args.args[1]
    assert "Alice" not in content
    assert "Bob" in content


def test_role_tag_sits_on_its_own_line_at_the_end() -> None:
    for names in ([], ["Alice", "Bob"]):
        content = reminder_message(ROLE_ID, names)
        assert content.endswith(f"\n\n<@&{ROLE_ID}>")
        assert content.count(f"<@&{ROLE_ID}>") == 1
