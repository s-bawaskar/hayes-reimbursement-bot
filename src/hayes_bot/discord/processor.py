"""Framework-neutral Discord message processing.

The eventual discord.py event handlers should translate Discord objects into
MessageEvent values and delegate here. This keeps financial behavior testable
without a live Discord connection.
"""

from dataclasses import dataclass
from datetime import datetime
from enum import StrEnum

from hayes_bot.calculation import CalculationStatus, calculate_receipt
from hayes_bot.parsing import is_receipt_candidate, parse_receipt
from hayes_bot.storage import ReceiptStore
from hayes_bot.workflow import period_for_timestamp


class ProcessOutcome(StrEnum):
    IGNORED_CHANNEL = "ignored_channel"
    NOT_A_RECEIPT = "not_a_receipt"
    STORED = "stored"
    APPROVAL_REQUIRED = "approval_required"
    REVIEW_REQUIRED = "review_required"
    INELIGIBLE = "ineligible"
    DELETED = "deleted"
    UNKNOWN_MESSAGE = "unknown_message"


@dataclass(frozen=True)
class MessageEvent:
    message_id: str
    channel_id: str
    author_id: str
    created_at: datetime
    content: str


class MessageProcessor:
    """Process registered reimbursement-channel message events."""

    def __init__(self, store: ReceiptStore, registered_channel_ids: set[str]) -> None:
        self.store = store
        self._configured_channel_ids = frozenset(registered_channel_ids)

    @property
    def registered_channel_ids(self) -> frozenset[str]:
        return self._configured_channel_ids | frozenset(self.store.registered_channel_ids())

    def process_created_or_edited(self, event: MessageEvent) -> ProcessOutcome:
        if event.channel_id not in self.registered_channel_ids:
            return ProcessOutcome.IGNORED_CHANNEL
        if event.created_at.tzinfo is None or event.created_at.utcoffset() is None:
            raise ValueError("Discord message timestamps must include a timezone")
        if not is_receipt_candidate(event.content):
            return ProcessOutcome.NOT_A_RECEIPT

        parsed = parse_receipt(event.content)
        calculation = calculate_receipt(parsed)
        period = period_for_timestamp(event.created_at)
        period_id = self.store.create_period(
            period.starts_on.isoformat(), period.ends_on.isoformat()
        )
        self.store.save_receipt(
            message_id=event.message_id,
            channel_id=event.channel_id,
            author_id=event.author_id,
            message_created_at=event.created_at.isoformat(),
            content=event.content,
            period_id=period_id,
            parsed=parsed,
            calculation=calculation,
        )
        if calculation.status is CalculationStatus.REVIEW_REQUIRED:
            return ProcessOutcome.REVIEW_REQUIRED
        if calculation.status is CalculationStatus.INELIGIBLE_PERCENTAGE:
            return ProcessOutcome.INELIGIBLE
        return ProcessOutcome.APPROVAL_REQUIRED

    def process_deleted(self, message_id: str, channel_id: str) -> ProcessOutcome:
        if channel_id not in self.registered_channel_ids:
            return ProcessOutcome.IGNORED_CHANNEL
        if self.store.mark_deleted(message_id):
            return ProcessOutcome.DELETED
        return ProcessOutcome.UNKNOWN_MESSAGE