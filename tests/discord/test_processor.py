from datetime import UTC, datetime

from hayes_bot.discord import MessageEvent, MessageProcessor, ProcessOutcome
from hayes_bot.storage import ReceiptStore


def event(message_id: str, content: str, channel_id: str = "channel-1") -> MessageEvent:
    return MessageEvent(
        message_id=message_id,
        channel_id=channel_id,
        author_id="author-1",
        created_at=datetime(2026, 9, 16, 12, tzinfo=UTC),
        content=content,
    )


def test_registered_message_is_stored_and_classified(tmp_path) -> None:
    store = ReceiptStore(tmp_path / "hayes.sqlite3")
    processor = MessageProcessor(store, {"channel-1"})

    outcome = processor.process_created_or_edited(
        event("message-1", "Repairs: Door x1\nSub $65 -100% ($65)")
    )

    assert outcome is ProcessOutcome.APPROVAL_REQUIRED
    assert store.get_receipt("message-1") is not None
    store.close()


def test_non_receipt_is_ignored_without_storage(tmp_path) -> None:
    store = ReceiptStore(tmp_path / "hayes.sqlite3")
    processor = MessageProcessor(store, {"channel-1"})

    outcome = processor.process_created_or_edited(event("message-1", "hello team"))

    assert outcome is ProcessOutcome.NOT_A_RECEIPT
    assert store.get_receipt("message-1") is None
    store.close()


def test_ineligible_message_is_stored_at_zero(tmp_path) -> None:
    store = ReceiptStore(tmp_path / "hayes.sqlite3")
    processor = MessageProcessor(store, {"channel-1"})

    outcome = processor.process_created_or_edited(
        event("message-1", "Repairs: Door x1\nSub $65 -75% ($65)")
    )

    assert outcome is ProcessOutcome.INELIGIBLE
    assert store.get_receipt("message-1")["contribution_cents"] == 0
    store.close()


def test_unregistered_channel_is_ignored_without_storage(tmp_path) -> None:
    store = ReceiptStore(tmp_path / "hayes.sqlite3")
    processor = MessageProcessor(store, {"channel-1"})

    outcome = processor.process_created_or_edited(
        event(
            "message-1",
            "Repairs: Door x1\nSub $65 -100% ($65)",
            channel_id="other-channel",
        )
    )

    assert outcome is ProcessOutcome.IGNORED_CHANNEL
    assert store.get_receipt("message-1") is None
    store.close()


def test_edit_reprocesses_same_message_id(tmp_path) -> None:
    store = ReceiptStore(tmp_path / "hayes.sqlite3")
    processor = MessageProcessor(store, {"channel-1"})
    processor.process_created_or_edited(
        event("message-1", "Repairs: Door x1\nSub $65 -100% ($65)")
    )

    outcome = processor.process_created_or_edited(
        event("message-1", "Repairs: Window x3\nSub $120 -100% ($120)")
    )

    assert outcome is ProcessOutcome.APPROVAL_REQUIRED
    assert store.period_total_cents(1) == 0
    store.close()


def test_delete_excludes_existing_message(tmp_path) -> None:
    store = ReceiptStore(tmp_path / "hayes.sqlite3")
    processor = MessageProcessor(store, {"channel-1"})
    processor.process_created_or_edited(
        event("message-1", "Repairs: Door x1\nSub $65 -100% ($65)")
    )

    outcome = processor.process_deleted("message-1", "channel-1")

    assert outcome is ProcessOutcome.DELETED
    assert store.period_total_cents(1) == 0
    store.close()


def test_processor_discovers_persisted_ticket_registration(tmp_path) -> None:
    store = ReceiptStore(tmp_path / "hayes.sqlite3")
    store.register_ticket(
        channel_id="ticket-king-channel",
        guild_id="guild-1",
        employee_name="Rizwan Ahmed Mirza",
        cid="1874",
        registered_by="admin-1",
    )
    processor = MessageProcessor(store, set())

    outcome = processor.process_created_or_edited(
        event(
            "message-1",
            "Repairs: Door x1\nSub $65 -100% ($65)",
            channel_id="ticket-king-channel",
        )
    )

    assert outcome is ProcessOutcome.APPROVAL_REQUIRED
    assert store.get_receipt("message-1") is not None
    store.close()