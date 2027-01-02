"""How our own commands talk to the admin: the same look as the install scripts. Colours only on a terminal."""

import os
import sys
from typing import NoReturn, TextIO

BOLD, RED, GREEN, CYAN, OFF = "\033[1m", "\033[31m", "\033[32m", "\033[36m", "\033[0m"


def paint(text: str, colour: str, stream: TextIO | None = None) -> str:
    """Colour a text, if this output is a terminal that shows colours."""
    stream = stream or sys.stdout
    shows = stream.isatty() and "NO_COLOR" not in os.environ and os.environ.get("TERM", "dumb") != "dumb"
    return f"{colour}{text}{OFF}" if shows else text


def good(text: str) -> None:
    """Say that something worked."""
    print(f"  {paint('✓', GREEN)} {text}", flush=True)


def give_up(text: str) -> NoReturn:
    """Say why it cannot go on, and end with an error."""
    sys.exit(f"  {paint(f'✗ {text}', RED, sys.stderr)}")
