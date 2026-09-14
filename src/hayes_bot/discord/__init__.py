"""Discord integration boundaries for the HAYES workflow."""

from .processor import MessageEvent, MessageProcessor, ProcessOutcome

__all__ = ["MessageEvent", "MessageProcessor", "ProcessOutcome"]