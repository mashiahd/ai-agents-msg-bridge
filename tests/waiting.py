"""Waiting for something the app does in the background."""

import time
from collections.abc import Callable


def wait_for(is_done: Callable[[], bool], seconds: float = 5) -> None:
    """Return as soon as it is done. Fail when it takes too long."""
    end = time.monotonic() + seconds
    while not is_done():
        assert time.monotonic() < end, "waited too long"
        time.sleep(0.005)
