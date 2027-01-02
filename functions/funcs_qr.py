"""QR codes as an SVG path: no picture file, no script, nothing from outside."""

from dataclasses import dataclass, field

import segno

QUIET_ZONE = 4


@dataclass(frozen=True)
class Qr:
    """A QR code. The path holds what the code says, so it is not for the log."""

    size: int
    path: str = field(repr=False)


def draw_qr(text: str) -> Qr:
    """Draw a text as one square per dark module."""
    matrix = segno.make(text, error="m", micro=False).matrix
    path = "".join(
        f"M{x + QUIET_ZONE} {y + QUIET_ZONE}h1v1h-1z"
        for y, row in enumerate(matrix)
        for x, dark in enumerate(row)
        if dark
    )
    return Qr(len(matrix) + 2 * QUIET_ZONE, path)
