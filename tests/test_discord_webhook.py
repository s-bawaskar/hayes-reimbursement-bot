from datetime import datetime

from hayes_bot.discord_webhook import outstanding_by_staff, split_lines, unpaid_tag_messages
from hayes_bot.storage import ReceiptStore
from hayes_bot.workflow import IST

# A Wednesday in the week of 2026-09-21.
NOW = datetime(2026, 9, 23, 12, 0, tzinfo=IST)


def test_tag_message_shows_everything_each_person_owes(tmp_path) -> None:
    store = ReceiptStore(tmp_path / "hayes.sqlite3")
    store.create_profile("u-lisa", username="l", ingame_name="Lisa", cid="1", status="approved")
    store.create_profile("u-root", username="r", ingame_name="Root", cid="2", status="approved")
    last_week = store.create_period("2026-09-14", "2026-09-20")
    this_week = store.create_period("2026-09-21", "2026-09-27")
    store.ensure_commission_payments_for_period(last_week, amount_due_cents=1_500_000)
    store.ensure_commission_payments_for_period(this_week, amount_due_cents=1_500_000)
    late = next(r for r in store.list_commission_payments(last_week) if r["discord_id"] == "u-lisa")
    store.set_commission_fine(late["id"], True, actor_id="root")

    entries = outstanding_by_staff(store, NOW, exclude_discord_ids={"u-root"})
    messages = unpaid_tag_messages(entries)

    assert [e["discord_id"] for e in entries] == ["u-lisa"]
    assert entries[0]["total_cents"] == 3_300_000
    assert len(messages) == 1
    assert (
        "<@u-lisa> — **$33,000** (last week $15,000 + $3,000 fine · this week $15,000)"
        in messages[0]
    )
    assert "Root" not in messages[0]
    store.close()


def test_no_tag_message_when_nobody_owes() -> None:
    assert unpaid_tag_messages([]) == []


def test_split_lines_keeps_each_message_within_the_limit() -> None:
    lines = [f"line {i} " + "x" * 90 for i in range(60)]

    messages = split_lines(lines, limit=2000)

    assert len(messages) > 1
    assert all(len(m) <= 2000 for m in messages)
    assert "\n".join(messages).splitlines() == lines
