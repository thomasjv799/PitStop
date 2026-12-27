"""Whether the database lets this app in, answered quickly enough for a probe.

/healthz is public and is read every few seconds by container probes that give
up after two to six. So the answer is remembered for a while, only one check
runs at a time however many people ask, and nobody waits longer than WAIT.
"""

import logging
import threading
import time
from typing import Optional

from db import client as db

logger = logging.getLogger(__name__)

# Under the 5 seconds scripts/healthcheck.py allows, over the 2 that a first
# connection from Vercel to a database on another continent takes.
WAIT = 4.0
REMEMBER = 30.0
# A check still going after this has hung, or its serverless instance was
# paused in the middle of it. Either way what it says no longer counts.
ABANDON = 15.0

OK = "ok"
UNREACHABLE = "unreachable"


class _Check:
    def __init__(self) -> None:
        self.started = time.monotonic()
        self.finished: Optional[float] = None
        self.result = UNREACHABLE
        self.done = threading.Event()

    def run(self) -> None:
        try:
            self.result = db.check_login()
        except Exception as exc:  # pylint: disable=broad-exception-caught
            # The type alone: the text can hold the address.
            logger.warning("database health check failed (%s)", type(exc).__name__)
        self.finished = time.monotonic()
        self.done.set()

    def usable(self) -> bool:
        now = time.monotonic()
        if self.finished is None:
            return now - self.started < ABANDON
        return self.finished - self.started < ABANDON and now - self.finished < REMEMBER


_lock = threading.Lock()
_current: Optional[_Check] = None  # pylint: disable=invalid-name


def database() -> str:
    """`ok`, or a few words on what is wrong that are safe to show anyone."""
    global _current  # pylint: disable=global-statement
    with _lock:
        check = _current
        if check is None or not check.usable():
            check = _current = _Check()
            threading.Thread(target=check.run, name="health", daemon=True).start()
    return check.result if check.done.wait(WAIT) else UNREACHABLE


def reset() -> None:
    """Forget the last answer. For tests."""
    global _current  # pylint: disable=global-statement
    with _lock:
        _current = None
