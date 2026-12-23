"""Hold "today" still, so tests and scenarios do not depend on the real calendar."""

from __future__ import annotations

import unittest
from collections.abc import Iterator
from contextlib import contextmanager
from datetime import date, datetime, tzinfo
from unittest.mock import patch

from src.db import base
from src.schemas import common


@contextmanager
def today_is(day: date) -> Iterator[None]:
    """Make every ``default_today_ist()`` call return ``day``.

    The store stamps saved rows with its own clock, and reads the day a bill arrived from
    that stamp. It gets the same day with the real time, so that rows keep their order.
    """

    class _FixedDay(datetime):
        @classmethod
        def now(cls, tz: tzinfo | None = None) -> datetime:
            return datetime(day.year, day.month, day.day, 12, tzinfo=tz)

    class _FixedDayStamp(datetime):
        @classmethod
        def now(cls, tz: tzinfo | None = None) -> datetime:
            return datetime.now(tz).replace(year=day.year, month=day.month, day=day.day)

    with patch.object(common, "datetime", _FixedDay), patch.object(base, "datetime", _FixedDayStamp):
        yield


def hold_december_2026() -> None:
    """Module set-up for tests whose books are of December 2026.

    Import it as ``setUpModule``. After 30 November 2027 the GST credit of those books is
    too old to claim, and "this month" is another month, so they run on a fixed day.
    """
    unittest.enterModuleContext(today_is(date(2026, 12, 20)))
