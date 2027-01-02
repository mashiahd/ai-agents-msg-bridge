"""What is handed to a WhatsApp provider, and what became of it."""

from dataclasses import dataclass, field
from enum import StrEnum

from models.events import MessageType


class DeliveryResult(StrEnum):
    """What the provider did with a message."""

    ACCEPTED = "accepted"
    REFUSED = "refused"
    BUSY = "busy"  # not sent, ask again later
    UNREACHABLE = "unreachable"  # never left this machine
    NOT_SET_UP = "not_set_up"
    UNKNOWN = "unknown"  # it may have been sent


@dataclass(frozen=True)
class Delivery:
    """The outcome of one message."""

    result: DeliveryResult
    message_id: str | None = None
    retry_after: int | None = None


@dataclass(frozen=True)
class OutgoingFile:
    """A file to send. Nothing of it may reach a log."""

    name: str = field(repr=False)
    content: bytes = field(repr=False)
    kind: MessageType
    mimetype: str
    caption: str | None = field(default=None, repr=False)


Content = str | OutgoingFile
