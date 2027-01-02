"""The WhatsApp providers the app knows by name."""

from enum import StrEnum


class Provider(StrEnum):
    """One adapter each. The value is also the last part of its webhook address."""

    WASENDER = "wasender"
    WAHA = "waha"
    EVOLUTION = "evolution"
    GREENAPI = "greenapi"
    META = "meta"


# the others are only names until they have an adapter in adapters/, a signature check and a public path
READY = frozenset({Provider.WASENDER, Provider.GREENAPI})
