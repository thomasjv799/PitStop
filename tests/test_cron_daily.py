"""When the self-hosted scheduler runs the sweep, and what it does on failure."""

import sys
from datetime import date, datetime, timezone
from types import SimpleNamespace

import pytest

from cron import daily


def at(hour, minute, day=10):
    return datetime(2030, 5, day, hour, minute, tzinfo=timezone.utc)


@pytest.mark.parametrize("now, finished, due", [
    (at(1, 29), None, False),
    (at(1, 30), None, True),
    (at(1, 31), date(2030, 5, 10), False),
    (at(18, 0), None, True),                       # started late: catch up
    (at(1, 29, day=11), date(2030, 5, 10), False),
    (at(1, 30, day=11), date(2030, 5, 10), True),
])
def test_runs_once_a_day_from_half_past_one(now, finished, due):
    assert daily.is_due(now, finished) is due


def test_a_failed_sweep_is_tried_again_and_then_left(monkeypatch, tmp_path):
    waits = []
    monkeypatch.setattr(daily, "time", SimpleNamespace(sleep=waits.append))
    log = tmp_path / "runs"
    script = f"open({str(log)!r}, 'a').write('x'); raise SystemExit(1)"
    monkeypatch.setattr(daily, "COMMAND", [sys.executable, "-c", script])
    assert daily.run_with_retries() is False
    assert log.read_text() == "x" * daily.ATTEMPTS
    assert waits == [daily.RETRY_SECONDS] * (daily.ATTEMPTS - 1)


def test_a_sweep_that_hangs_is_stopped(monkeypatch):
    monkeypatch.setattr(daily, "COMMAND", [sys.executable, "-c", "import time; time.sleep(30)"])
    monkeypatch.setattr(daily, "TIMEOUT_SECONDS", 0.3)
    assert daily.run_once() is False


def test_a_sweep_that_works_runs_once(monkeypatch):
    monkeypatch.setattr(daily, "COMMAND", [sys.executable, "-c", "pass"])
    monkeypatch.setattr(daily, "time", None)      # it has no reason to wait
    assert daily.run_with_retries() is True
