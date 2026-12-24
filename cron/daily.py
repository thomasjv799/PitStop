"""Run the sweep once a day: `python -m cron.daily`.

For a self-hosted box, where nothing else provides a schedule. GitHub Actions
and the cloud targets have their own and run `cron.reminder_sweep` directly.

It looks at the clock once a minute instead of sleeping until the next run, so
a suspended machine or a corrected clock cannot make it miss the day. A box
that was off at 01:30 runs the sweep when it starts, so reminders are late by
hours and not by a day. The sweep itself looks back only CATCH_UP_DAYS; after a
longer gap a reminder is lost. Running twice is safe, because reminder_log
records what has already gone out.
"""

import logging
import subprocess
import sys
import time
from datetime import date, datetime, time as clock, timezone
from typing import Optional

logger = logging.getLogger(__name__)

RUN_AT = clock(1, 30)          # UTC, the same as the GitHub Actions schedule
ATTEMPTS = 3
RETRY_SECONDS = 600
TIMEOUT_SECONDS = 900
COMMAND = [sys.executable, "-m", "cron.reminder_sweep"]


def is_due(now: datetime, finished: Optional[date]) -> bool:
    return now.time() >= RUN_AT and finished != now.date()


def run_once() -> bool:
    """A separate process, so a crash or a leak in the sweep ends with it."""
    try:
        return subprocess.run(COMMAND, check=False, timeout=TIMEOUT_SECONDS).returncode == 0
    except (OSError, subprocess.TimeoutExpired) as exc:
        logger.error("sweep did not finish: %s", type(exc).__name__)
        return False


def run_with_retries() -> bool:
    for attempt in range(1, ATTEMPTS + 1):
        if run_once():
            return True
        logger.error("sweep attempt %d of %d failed", attempt, ATTEMPTS)
        if attempt < ATTEMPTS:
            time.sleep(RETRY_SECONDS)
    logger.error("giving up until tomorrow, so today's reminders may be late")
    return False


def main() -> None:
    logging.basicConfig(
        level=logging.INFO,
        format="%(asctime)s %(levelname)-8s %(name)s: %(message)s",
        datefmt="%Y-%m-%d %H:%M:%S",
    )
    logger.info("sweep scheduled daily at %s UTC", RUN_AT.strftime("%H:%M"))
    finished: Optional[date] = None
    while True:
        now = datetime.now(timezone.utc)
        if is_due(now, finished):
            run_with_retries()
            finished = now.date()
        time.sleep(60)


if __name__ == "__main__":
    main()
