"""What an alert is, and where it can go."""

from dataclasses import dataclass
from enum import StrEnum


class Severity(StrEnum):
    """How bad it is. Order: least to most."""

    INFO = "info"
    WARNING = "warning"
    CRITICAL = "critical"


class Channel(StrEnum):
    """Where alerts can be sent."""

    PUSHOVER = "pushover"
    WEBHOOK = "webhook"
    WHATSAPP = "whatsapp"
    GMAIL = "gmail"


class Source(StrEnum):
    """What is watched."""

    WASENDER = "wasender"
    TELEGRAM = "telegram"
    BACKUP = "backup"
    CERTIFICATE = "certificate"
    LIBRARY = "library"
    LOGIN = "login"
    TEST = "test"  # the "Send test" button


class SendResult(StrEnum):
    """How sending went. The page has a text for each."""

    SENT = "sent"
    NOT_SET_UP = "not_set_up"
    REFUSED = "refused"  # the service answered no: wrong key, address or number
    PRIVATE_ADDRESS = "private_address"  # the webhook leads into a private network, and that is not allowed
    UNREACHABLE = "unreachable"  # no answer, or an answer that says try later


@dataclass(frozen=True)
class Alert:
    """One alert. Never holds a message, a name or a secret."""

    event_type: str  # for example connector_stale, connector_recovered
    source: Source
    severity: Severity
    title: str
    message: str
    at_ms: int
