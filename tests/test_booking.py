"""booking.booking_number: QuickBooks invoice number -> VShip booking number."""

from __future__ import annotations

import pytest

from auto_eta_update.booking import CARRIER_PATTERNS, booking_number, is_same_booking

# (invoice number, booking number, carrier or None, exact_only)
RECOGNISED = [
    # the examples of the eta tool's rule table (spec 01, sections 1, 3 and 4)
    ("EBKG17208602", "EBKG17208602", "MSC", False),
    ("267546627", "267546627", "Maersk", False),
    ("EBKG17208602 A", "EBKG17208602", "MSC", False),
    ("EBKG17208602a", "EBKG17208602", "MSC", False),
    ("EBKG17208602 AA", "EBKG17208602", "MSC", False),
    ("EBKG17208602AA", "EBKG17208602", "MSC", False),
    ("NAM1234567", "NAM1234567", "CMA", False),
    ("NAM1234567AA", "NAM1234567", "CMA", False),
    ("S312345678 A", "S312345678", "Grimaldi", False),
    ("267546627A", "267546627", "Maersk", False),
    ("ebkg17208602", "EBKG17208602", "MSC", False),
    ("  EBKG17208602  ", "EBKG17208602", "MSC", False),
    # staff annotations the eta tool skips or leaves for manual handling: the booking number is still in there
    ("EBKG17208602 A R", "EBKG17208602", "MSC", False),
    ("NAM1234567 C", "NAM1234567", "CMA", False),
    ("267546627/$150/RlsR", "267546627", "Maersk", False),
    ("EBKG17208602 C 2", "EBKG17208602", "MSC", False),
    ("EBKG17208602R", "EBKG17208602", "MSC", False),
    ("267546627 R", "267546627", "Maersk", False),
    ("267546627-2", "267546627", "Maersk", False),
    ("EBKG17208602 EBKG17208602", "EBKG17208602", "MSC", False),      # the same number twice is one number
    # not a known carrier's shape: the eta tool's suffix rules, and only an exact VShip match will do
    ("HLCU1234567", "HLCU1234567", None, True),
    ("HLCU1234567 A", "HLCU1234567", None, True),
    ("ONEYRICE12345600 AA", "ONEYRICE12345600", None, True),
    ("1001", "1001", None, True),                                     # an ordinary invoice number
    ("INV-2045", "INV-2045", None, True),
    ("2026123456", "2026123456", None, True),                         # 10-digit reference number, not Maersk
    ("EBKG1720860", "EBKG1720860", None, True),                       # one digit short: not an MSC number
    ("EBKG123456789", "EBKG123456789", None, True),                   # one digit long: never truncated
    ("XEBKG17208602", "XEBKG17208602", None, True),                   # glued to other text
    ("2675466270", "2675466270", None, True),
]


@pytest.mark.parametrize(("invoice_no", "value", "carrier", "exact_only"), RECOGNISED)
def test_recognised(invoice_no: str, value: str, carrier: str | None, exact_only: bool) -> None:
    result = booking_number(invoice_no)
    assert (result.value, result.carrier, result.exact_only) == (value, carrier, exact_only)
    assert result.reason == ""


NOT_RECOGNISED = [
    ("HLCU1234567 C", "no booking number recognised"),
    ("HLCU1234567/RlsR", "no booking number recognised"),
    ("R", "no booking number recognised"),
    ("A", "no booking number recognised"),
    ("AA", "no booking number recognised"),
    ("", "the invoice number is empty"),
    ("   ", "the invoice number is empty"),
    ("EBKG17208602/EBKG17208603", "several booking numbers"),
    ("NAM1234567/267546627", "several booking numbers"),
]


@pytest.mark.parametrize(("invoice_no", "reason"), NOT_RECOGNISED)
def test_not_recognised(invoice_no: str, reason: str) -> None:
    result = booking_number(invoice_no)
    assert result.value is None
    assert reason in result.reason
    assert result.exact_only is True


@pytest.mark.parametrize("number", ["EBKG17208602", "267546627", "NAM1234567", "S312345678"])
@pytest.mark.parametrize("suffix", ["", " A", "A", "a", " AA", "AA", " aa", " A R", " R", "R", " C", " C 2",
                                    "/$150/RlsR", " HOLD", "-2", "_Copy_76099"])
def test_a_carrier_number_survives_every_annotation(number: str, suffix: str) -> None:
    assert booking_number(number + suffix).value == number


@pytest.mark.parametrize("number", ["EBKG17208602", "267546627", "NAM1234567", "S312345678"])
def test_a_longer_run_of_digits_is_never_cut_down_to_a_booking_number(number: str) -> None:
    for extra in "0123456789":
        result = booking_number(number + extra)
        assert result.value == number + extra and result.carrier is None and result.exact_only is True


SAME = [
    # (invoice number, VShip booking number, is it that booking?)
    ("EBKG17208602 A", "EBKG17208602", True),
    ("EBKG17208602 A", "ebkg17208602 ", True),
    ("EBKG17208602 A", "EBKG17208602_Copy_76099", True),          # the annotated bookings the eta tool matches too
    ("EBKG17208602 A", "EBKG17208602 HOLD", True),
    ("EBKG17208602 A", "HOLD EBKG17208602", True),
    ("EBKG17208602 A", "EBKG172086021", False),                   # a longer number that starts the same
    ("EBKG17208602 A", "XEBKG17208602", False),                   # glued to something else
    ("EBKG17208602 A", "EBKG17208603", False),
    ("267546627", "267546627-2", True),
    ("267546627", "2675466271", False),
    ("267546627", "1267546627", False),
    ("1001", "1001", True),                                       # not a carrier shape: exact or nothing
    ("1001", "EBKG17210012", False),
    ("1001", "1001 HOLD", False),
    ("HLCU1234567 A", "HLCU1234567", True),
    ("HLCU1234567 A", "HLCU1234567_Copy_2", False),
    ("HLCU1234567 C", "HLCU1234567", False),                      # no booking number recognised at all
]


@pytest.mark.parametrize(("invoice_no", "vship_booking_no", "same"), SAME)
def test_which_vship_bookings_count_as_the_booking(invoice_no: str, vship_booking_no: str, same: bool) -> None:
    assert is_same_booking(vship_booking_no, booking_number(invoice_no)) is same


def test_the_patterns_are_the_eta_tools_carrier_shapes() -> None:
    assert [name for name, _ in CARRIER_PATTERNS] == ["MSC", "Maersk", "CMA", "Grimaldi"]
