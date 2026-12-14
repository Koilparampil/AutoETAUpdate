"""From a QuickBooks invoice number to the VShip booking number.

In this business the invoice number IS the carrier booking number, sometimes followed by staff annotations:
`EBKG12345678 A` (first notice sent), `EBKG12345678 AA` (second notice sent), `NAM1234567 C`,
`267546627/$150/RlsR`. QuickBooks is always looked up with the invoice number exactly as written; VShip needs
the bare booking number.

Two ways to find it, in this order:

1. A booking number of a known carrier anywhere in the text - the same shapes the eta tool routes on
   (`carriers/router.py`: MSC `EBKG` + 8 digits, Maersk 9 digits starting with 2, CMA CGM `NAM` + 7 digits,
   Grimaldi `S3` + 8 digits). The number must stand alone: digits or letters glued to it mean it is part of
   something else, so `EBKG123456789` or the 10-digit reference `2026123456` give nothing here.
2. Otherwise the eta tool's suffix rules (`rules.classify`): a number ending in a digit is the booking number
   itself, and a trailing `AA` or `A` notice suffix is dropped.

For every invoice number the eta tool processes, both give exactly the booking number that tool uses. Anything
else has no recognisable booking number: VShip is then left alone for that row and the row is reported.

`is_same_booking()` says which VShip bookings may be taken for a booking number, because VShip's search also
returns bookings that merely contain the text. A number of a known carrier shape may stand in a longer VShip
booking number as long as it stands alone there - `EBKG12345678_Copy_76099`, `EBKG12345678 HOLD` - which are the
annotated bookings the eta tool matches too; `2675466271` is a different number that merely starts with the same
digits and is not accepted. A number of unknown shape (way 2, `exact_only`) may be an ordinary invoice number
such as `1001`, which is "contained" in many unrelated bookings, so only a VShip booking with exactly that
number is accepted.
"""

from __future__ import annotations

import re
from dataclasses import dataclass

__all__ = ["CARRIER_PATTERNS", "BookingNumber", "booking_number", "is_same_booking"]

# (carrier, pattern). Look-arounds: not glued to a letter or digit before it, not followed by another digit.
CARRIER_PATTERNS: tuple[tuple[str, re.Pattern[str]], ...] = (
    ("MSC", re.compile(r"(?<![A-Z0-9])EBKG\d{8}(?!\d)")),
    ("Maersk", re.compile(r"(?<![A-Z0-9])2\d{8}(?!\d)")),
    ("CMA", re.compile(r"(?<![A-Z0-9])NAM\d{7}(?!\d)")),
    ("Grimaldi", re.compile(r"(?<![A-Z0-9])S3\d{8}(?!\d)")),
)
_SINGLE_NOTICE_SUFFIX = re.compile(r"[^A]A$")
_ASCII_DIGITS = frozenset("0123456789")


@dataclass(frozen=True, slots=True)
class BookingNumber:
    """`value` is the booking number to look up in VShip, or None with the `reason` to report."""

    value: str | None
    carrier: str | None = None      # set when a known carrier's shape was recognised
    exact_only: bool = True         # False: VShip's prefix/contains matches are acceptable too
    reason: str = ""


def booking_number(invoice_no: str) -> BookingNumber:
    """The VShip booking number for an invoice number (see the module docstring)."""
    text = invoice_no.strip().upper()
    if not text:
        return BookingNumber(None, reason="the invoice number is empty")

    found: dict[str, str] = {}
    for carrier, pattern in CARRIER_PATTERNS:
        for token in pattern.findall(text):
            found.setdefault(token, carrier)
    if len(found) == 1:
        token, carrier = next(iter(found.items()))
        return BookingNumber(token, carrier=carrier, exact_only=False)
    if len(found) > 1:
        return BookingNumber(
            None, reason=f"several booking numbers in invoice number {invoice_no.strip()!r} ({', '.join(found)})")

    last = text[-1]
    if last in _ASCII_DIGITS:
        base = text
    elif text.endswith("AA"):
        base = text[:-2].strip()
    elif _SINGLE_NOTICE_SUFFIX.search(text):
        base = text[:-1].strip()
    else:
        base = ""
    if not base:
        return BookingNumber(None, reason=f"no booking number recognised in invoice number {invoice_no.strip()!r}")
    return BookingNumber(base, exact_only=True)


def is_same_booking(vship_booking_no: str, wanted: BookingNumber) -> bool:
    """Whether a booking number found in VShip is the booking `wanted` names (see the module docstring)."""
    if wanted.value is None:
        return False
    candidate = vship_booking_no.strip().upper()
    if candidate == wanted.value:
        return True
    if wanted.exact_only:
        return False
    return re.search(rf"(?<![A-Z0-9]){re.escape(wanted.value)}(?!\d)", candidate) is not None
