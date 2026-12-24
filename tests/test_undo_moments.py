"""When a timer in the cluster has its turn. A cron schedule names a minute of a day, and no year."""

import datetime as dt

import pytest

from backend.harness import undo


@pytest.mark.parametrize("now, goes_off", [
    ("2026-12-31T23:50:00", 1200),  # over the turn of the year
    ("2027-01-01T00:10:00", -1800),  # it had its turn last year
    ("2028-02-29T12:00:00", 600),
    ("2026-06-15T10:00:00", 7 * 86400),
    ("2026-06-15T10:00:00", -3 * 86400)])
def test_the_moment_of_a_timer_is_read_back_from_its_schedule(now, goes_off):
    at = dt.datetime.fromisoformat(now + "+00:00").timestamp()
    assert undo.cron_moment(undo.cron_minute_after(at + goes_off), at) == undo.fires_at(at + goes_off)


def test_a_schedule_that_is_none_of_ours_has_no_moment():
    assert undo.cron_moment("*/5 * * * *", 1_800_000_000.0) is None and undo.cron_moment("", 1_800_000_000.0) is None
    assert undo.cron_moment("0 0 31 2 *", 1_800_000_000.0) is None
