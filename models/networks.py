"""Address ranges and AS numbers that may call us."""

import ipaddress
import re
from dataclasses import dataclass

MAX_NETWORKS = 200
WIDEST = {4: 8, 6: 16}  # a wider range would let in half the internet
_AS_NUMBER = re.compile(r"(?i)(?:AS)?([0-9]{1,10})")


class BadNetwork(ValueError):
    """Not a network that may be allowed. The text is the entry as typed, cut short."""


@dataclass(frozen=True)
class Networks:
    """Who may call: address ranges and AS numbers (all addresses of one company)."""

    ranges: tuple[str, ...] = ()
    as_numbers: tuple[int, ...] = ()

    def __str__(self) -> str:
        """Write them the way they are stored and typed, one per line."""
        return "\n".join((*self.ranges, *(f"AS{number}" for number in self.as_numbers)))

    def covers(self, address: str) -> bool:
        """Say whether an address is in one of the ranges. AS numbers cannot be checked here."""
        try:
            wanted = ipaddress.ip_address(address)
        except ValueError:
            return False
        return any(wanted in ipaddress.ip_network(name) for name in self.ranges)


def parse_networks(text: str) -> Networks:
    """Read addresses, ranges and AS numbers separated by spaces, commas or lines. Raises BadNetwork."""
    entries = [entry for entry in re.split(r"[\s,]+", text) if entry]
    if len(entries) > MAX_NETWORKS:
        raise BadNetwork(f"> {MAX_NETWORKS}")
    ranges, as_numbers = [], []
    for entry in entries:
        if match := _AS_NUMBER.fullmatch(entry):
            number = int(match[1])
            if not 0 < number < 2**32 - 1:
                raise BadNetwork(entry)
            as_numbers.append(number)
        else:
            ranges.append(_parse_range(entry))
    return Networks(tuple(dict.fromkeys(ranges)), tuple(dict.fromkeys(as_numbers)))


def _parse_range(entry: str) -> str:
    """Read one address or range that is public and not too wide."""
    if "%" in entry:  # an IPv6 zone may hold any text
        raise BadNetwork(entry[:60])
    try:
        network = ipaddress.ip_network(entry, strict=False)
    except ValueError:
        raise BadNetwork(entry[:60]) from None
    if network.prefixlen < WIDEST[network.version] or not network.is_global or network.is_multicast:
        raise BadNetwork(entry[:60])
    return str(network.network_address) if network.num_addresses == 1 else str(network)
