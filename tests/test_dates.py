"""dates.parse_eta: month-first dates as Excel writes them, and nothing that could be misread."""

from __future__ import annotations

from datetime import datetime

import pytest

from auto_eta_update.dates import EtaParseError, parse_eta

ACCEPTED = [
    # month first, the way Excel writes dates on a US-English PC
    ("12/25/2026", datetime(2026, 12, 25), False),
    ("3/4/26", datetime(2026, 3, 4), False),
    ("03/04/2026", datetime(2026, 3, 4), False),          # March 4th, never April 3rd
    ("1/9/2027", datetime(2027, 1, 9), False),
    ("12-25-2026", datetime(2026, 12, 25), False),
    ("12.25.2026", datetime(2026, 12, 25), False),
    ("12/25/26", datetime(2026, 12, 25), False),
    ("2/29/2028", datetime(2028, 2, 29), False),
    # year first
    ("2026-12-25", datetime(2026, 12, 25), False),
    ("2026/12/25", datetime(2026, 12, 25), False),
    ("2026-1-5", datetime(2026, 1, 5), False),
    # month names
    ("25-Dec-2026", datetime(2026, 12, 25), False),
    ("25-Dec-26", datetime(2026, 12, 25), False),
    ("25 Dec 2026", datetime(2026, 12, 25), False),
    ("Dec 25, 2026", datetime(2026, 12, 25), False),
    ("Dec. 25, 2026", datetime(2026, 12, 25), False),
    ("December 25, 2026", datetime(2026, 12, 25), False),
    ("Friday, December 25, 2026", datetime(2026, 12, 25), False),
    ("Sept 5 2026", datetime(2026, 9, 5), False),
    ("5th Sep 2026", datetime(2026, 9, 5), False),
    ("5-May-26", datetime(2026, 5, 5), False),
    # with a time of day
    ("12/25/2026 14:30", datetime(2026, 12, 25, 14, 30), True),
    ("12/25/2026 2:30 PM", datetime(2026, 12, 25, 14, 30), True),
    ("12/25/2026 2:30:15 pm", datetime(2026, 12, 25, 14, 30, 15), True),
    ("12/25/2026 12:15 AM", datetime(2026, 12, 25, 0, 15), True),
    ("12/25/2026 12:15 PM", datetime(2026, 12, 25, 12, 15), True),
    ("12/25/2026, 2:30 PM", datetime(2026, 12, 25, 14, 30), True),
    ("Dec 25 2026 2:30PM", datetime(2026, 12, 25, 14, 30), True),
    ("2026-12-25T14:30:00", datetime(2026, 12, 25, 14, 30), True),
    ("2026-12-25 14:30", datetime(2026, 12, 25, 14, 30), True),
    ("2026-12-25T14:30:00.123+02:00", datetime(2026, 12, 25, 14, 30), True),   # wall-clock time, zone dropped
    # midnight is the same as no time (Excel writes "0:00" for a date cell formatted as date + time)
    ("12/25/2026 0:00", datetime(2026, 12, 25), False),
    ("12/25/2026 12:00 AM", datetime(2026, 12, 25), False),
    ("2026-12-25T00:00:00Z", datetime(2026, 12, 25), False),
    # stray spaces, non-breaking spaces
    ("  12/25/2026  ", datetime(2026, 12, 25), False),
    ("12/25/2026\u00a0", datetime(2026, 12, 25), False),
]


@pytest.mark.parametrize(("text", "value", "has_time"), ACCEPTED)
def test_accepted(text: str, value: datetime, has_time: bool) -> None:
    parsed = parse_eta(text)
    assert parsed.value == value
    assert parsed.has_time is has_time
    assert parsed.date == value.date()


REJECTED = [
    ("25/12/2026", "not a month-first date (month 25)"),      # a day-first file is refused, never re-read
    ("13/01/2026", "month 13"),
    ("2/30/2026", "not a real date"),
    ("2/29/2027", "not a real date"),
    ("46381", "is a number, not a date"),                     # Excel serial number
    ("46381.5", "is a number, not a date"),
    ("20261225", "is a number, not a date"),
    ("12/25/1926", "year 1926"),
    ("12/25/2126", "year 2126"),
    ("12/25/202", "could not read"),
    ("12/25", "could not read"),
    ("Dec-26", "could not read"),                             # Excel's mmm-yy: no day
    ("TBD", "could not read"),
    ("Decembruary 5, 2026", "could not read"),
    ("12/25/2026 25:00", "could not read the time"),
    ("12/25/2026 13:00 PM", "hour 13 with AM/PM"),
    ("12/25/2026 14:30:61", "could not read the time"),
    ("12/25-2026", "could not read"),                         # mixed separators
    ("12/25/2026 est", "could not read"),
    ("12/25/20026", "could not read"),
    ("25.12.2026", "month 25"),
    ("", "the ETA is empty"),
    ("   ", "the ETA is empty"),
]


@pytest.mark.parametrize(("text", "reason"), REJECTED)
def test_rejected(text: str, reason: str) -> None:
    with pytest.raises(EtaParseError, match=reason.replace("(", r"\(").replace(")", r"\)")):
        parse_eta(text)


def test_ambiguous_numbers_are_always_month_first() -> None:
    """Every day/month pair up to 12 reads as month/day; the reverse reading is never produced."""
    for month in range(1, 13):
        for day in range(1, 13):
            parsed = parse_eta(f"{month}/{day}/2026")
            assert (parsed.value.month, parsed.value.day) == (month, day)


def test_display() -> None:
    assert parse_eta("12/25/2026").display() == "2026-12-25"
    assert parse_eta("12/25/2026 2:30 PM").display() == "2026-12-25 14:30"


def test_error_tells_the_user_the_expected_format() -> None:
    with pytest.raises(EtaParseError) as info:
        parse_eta("next week")
    assert "MM/DD/YYYY" in str(info.value) and "12/25/2026" in str(info.value)
