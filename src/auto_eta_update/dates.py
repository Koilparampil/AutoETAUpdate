"""Reading the ETA cell of the input file.

Dates written with numbers only are read MONTH FIRST (`12/25/2026`, `3/4/26` = March 4th 2026), the way Excel
writes them on a US-English PC. A value that cannot be a month-first date is an error, never a guess: `25/12/2026`
is rejected instead of being quietly read day first. Dates that cannot be misread are accepted as well:
`2026-12-25` and month names (`25-Dec-2026`, `Dec 25, 2026`).

A time of day may follow (`12/25/2026 14:30`, `12/25/2026 2:30 PM`, `2026-12-25T14:30:00`). It is kept for VShip;
QuickBooks stores a date. Midnight is the same as no time.
"""

from __future__ import annotations

import re
from dataclasses import dataclass
from datetime import date, datetime

__all__ = ["DATE_HINT", "MAX_YEAR", "MIN_YEAR", "EtaParseError", "ParsedEta", "parse_eta"]

MIN_YEAR = 2000
MAX_YEAR = 2100
DATE_HINT = "write it as MM/DD/YYYY, for example 12/25/2026"

_MONTHS = {
    "jan": 1, "january": 1, "feb": 2, "february": 2, "mar": 3, "march": 3, "apr": 4, "april": 4, "may": 5,
    "jun": 6, "june": 6, "jul": 7, "july": 7, "aug": 8, "august": 8, "sep": 9, "sept": 9, "september": 9,
    "oct": 10, "october": 10, "nov": 11, "november": 11, "dec": 12, "december": 12,
}
_WEEKDAYS = frozenset({
    "mon", "monday", "tue", "tues", "tuesday", "wed", "wednesday", "thu", "thur", "thurs", "thursday",
    "fri", "friday", "sat", "saturday", "sun", "sunday",
})

# An optional time of day after the date: " 14:30", " 2:30:00 PM", "T14:30:00", with an optional zone that is
# dropped (the ETA is a wall-clock time at the port, like every ETA the eta tool writes).
_TIME = (
    r"(?:(?:,?\s+|\s*T\s*)(?P<hour>\d{1,2}):(?P<minute>\d{2})(?::(?P<second>\d{2})(?:\.\d+)?)?"
    r"\s*(?P<ampm>[AaPp]\.?\s?[Mm]\.?)?\s*(?:Z|[+-]\d{2}:?\d{2})?)?"
)
_YEAR_FIRST = re.compile(rf"^(?P<year>\d{{4}})(?P<sep>[-/.])(?P<month>\d{{1,2}})(?P=sep)(?P<day>\d{{1,2}}){_TIME}$")
_MONTH_FIRST = re.compile(
    rf"^(?P<month>\d{{1,2}})(?P<sep>[-/.])(?P<day>\d{{1,2}})(?P=sep)(?P<year>\d{{4}}|\d{{2}}){_TIME}$")
_DAY_MONTH_NAME = re.compile(
    rf"^(?P<day>\d{{1,2}})(?:st|nd|rd|th)?[-/.,\s]+(?P<name>[A-Za-z]{{3,9}})\.?[-/.,\s]+(?P<year>\d{{4}}|\d{{2}}){_TIME}$")
_MONTH_NAME_DAY = re.compile(
    rf"^(?P<name>[A-Za-z]{{3,9}})\.?[-/.\s]+(?P<day>\d{{1,2}})(?:st|nd|rd|th)?[-/.,\s]+(?P<year>\d{{4}}|\d{{2}}){_TIME}$")
_NUMBER = re.compile(r"^[+-]?\d+(?:[.,]\d+)?$")
_LEADING_WORD = re.compile(r"^(?P<word>[A-Za-z]+)\.?,?\s+(?P<rest>.+)$")


class EtaParseError(ValueError):
    """The ETA cell does not hold a date this program accepts; str() is the reason shown to the user."""


@dataclass(frozen=True, slots=True)
class ParsedEta:
    """An ETA as read from the file: a naive wall-clock datetime (00:00 when the cell had no time)."""

    value: datetime
    has_time: bool

    @property
    def date(self) -> date:
        return self.value.date()

    def display(self) -> str:
        """`2026-12-25`, or `2026-12-25 14:30` when a time was given."""
        return self.value.strftime("%Y-%m-%d %H:%M" if self.has_time else "%Y-%m-%d")


def _clean(text: str) -> str:
    """Trim, turn non-breaking and other odd spaces into plain ones, collapse runs of spaces."""
    return " ".join(text.replace("\u00a0", " ").replace("\u202f", " ").split())


def _year(text: str) -> int:
    year = int(text)
    return 2000 + year if len(text) == 2 else year


def _time_of(match: re.Match[str], shown: str) -> tuple[int, int, int]:
    if match.group("hour") is None:
        return 0, 0, 0
    hour, minute = int(match.group("hour")), int(match.group("minute"))
    second = int(match.group("second") or 0)
    ampm = (match.group("ampm") or "").replace(".", "").replace(" ", "").lower()
    if ampm:
        if not 1 <= hour <= 12:
            raise EtaParseError(f"could not read the time in {shown!r} (hour {hour} with AM/PM)")
        hour = hour % 12 + (12 if ampm == "pm" else 0)
    if hour > 23 or minute > 59 or second > 59:
        raise EtaParseError(f"could not read the time in {shown!r}")
    return hour, minute, second


def _build(year: int, month: int, day: int, clock: tuple[int, int, int], shown: str) -> ParsedEta:
    if not MIN_YEAR <= year <= MAX_YEAR:
        raise EtaParseError(f"the year {year} in {shown!r} is not plausible for an ETA")
    try:
        value = datetime(year, month, day, *clock)
    except ValueError:
        raise EtaParseError(f"{shown!r} is not a real date") from None
    return ParsedEta(value=value, has_time=clock != (0, 0, 0))


def parse_eta(text: str) -> ParsedEta:
    """The ETA written in `text`, or EtaParseError saying why it was not accepted (see the module docstring)."""
    shown = _clean(text)
    if not shown:
        raise EtaParseError("the ETA is empty")
    candidate = shown
    leading = _LEADING_WORD.match(candidate)
    if leading and leading.group("word").lower() in _WEEKDAYS:      # "Friday, December 25, 2026"
        candidate = leading.group("rest")

    if m := _YEAR_FIRST.match(candidate):
        return _build(int(m.group("year")), int(m.group("month")), int(m.group("day")), _time_of(m, shown), shown)

    if m := _MONTH_FIRST.match(candidate):
        month, day = int(m.group("month")), int(m.group("day"))
        if month > 12:
            raise EtaParseError(
                f"{shown!r} is not a month-first date (month {month}); dates are read as MM/DD/YYYY - "
                f"{DATE_HINT}")
        return _build(_year(m.group("year")), month, day, _time_of(m, shown), shown)

    for pattern in (_DAY_MONTH_NAME, _MONTH_NAME_DAY):
        if m := pattern.match(candidate):
            month_number = _MONTHS.get(m.group("name").lower())
            if month_number is None:
                break
            return _build(_year(m.group("year")), month_number, int(m.group("day")), _time_of(m, shown), shown)

    if _NUMBER.match(candidate):
        raise EtaParseError(
            f"{shown!r} is a number, not a date (Excel shows a date like this when the cell is not formatted as a "
            f"date) - format the ETA column as a date and save the file again, or {DATE_HINT}")
    raise EtaParseError(f"could not read {shown!r} as a date - {DATE_HINT}")
