"""The plan: what the program decides for each row before anything is written (all through --dry-run or the
plan stage, with the real QuickBooks/VShip clients against the fake services)."""

from __future__ import annotations

import json
from collections.abc import Callable
from pathlib import Path

import httpx
import pytest
from conftest import RunFile
from fake_services import ETA_DEFINITION_ID, FakeBackend, fault

from auto_eta_update._vendor.eta_automations.config import Settings
from auto_eta_update.model import FAILED, PARTIAL, SKIPPED, TO_UPDATE, UNCHANGED, RowPlan, Step
from auto_eta_update.updater import EXIT_INCOMPLETE, EXIT_OK, RunResult


def plans(result: RunResult) -> dict[str, RowPlan]:
    return {plan.row.invoice_no: plan for plan in result.plans}


def states(plan: RowPlan) -> tuple[Step, Step]:
    return plan.quickbooks.status, plan.vship.status


# ════════════════════════════════════════════════════════════════════════════════════════════════
# Dry run
# ════════════════════════════════════════════════════════════════════════════════════════════════
async def test_dry_run_reads_everything_and_writes_nothing(backend: FakeBackend, run_file: RunFile,
                                                           output_dir: Path) -> None:
    backend.add_invoice("EBKG17208602", eta="2026-12-18")
    backend.add_booking("EBKG17208602", eta="2026-12-18T00:00:00")
    result, text = await run_file("EBKG17208602,ACME IMPORTS,MSC,11/28/2026,12/25/2026\n", dry_run=True, yes=False)

    assert result.exit_code == EXIT_OK and result.dry_run
    assert backend.writes == [] and backend.unexpected == []
    assert backend.invoice_eta("EBKG17208602") == "2026-12-18"
    plan = plans(result)["EBKG17208602"]
    assert states(plan) == (Step.PLANNED, Step.PLANNED) and plan.result == TO_UPDATE
    assert (plan.quickbooks.before, plan.quickbooks.after) == ("2026-12-18", "2026-12-25")
    assert (plan.vship.before, plan.vship.after) == ("2026-12-18", "2026-12-25")
    assert "2026-12-18 -> 2026-12-25" in text
    assert "Dry run: nothing was changed." in text
    assert result.report_csv is not None and result.report_csv.parent == output_dir / "reports"
    document = json.loads(result.report_json.read_text(encoding="utf-8"))  # type: ignore[union-attr]
    assert document["stage"] == "dry-run" and document["rows"][0]["result"] == TO_UPDATE


async def test_a_dry_run_cannot_write_even_if_asked(backend: FakeBackend, run_file: RunFile) -> None:
    """--dry-run builds read-only clients: --yes on top of it changes nothing."""
    backend.add_invoice("EBKG17208602")
    backend.add_booking("EBKG17208602")
    result, _ = await run_file("EBKG17208602,,,,12/25/2026\n", dry_run=True, yes=True)
    assert result.exit_code == EXIT_OK and backend.writes == []


# ════════════════════════════════════════════════════════════════════════════════════════════════
# QuickBooks: which invoice
# ════════════════════════════════════════════════════════════════════════════════════════════════
async def test_an_invoice_that_is_not_in_quickbooks_touches_nothing(backend: FakeBackend, run_file: RunFile) -> None:
    backend.add_booking("EBKG17208602")           # the booking exists - and is still left alone
    result, text = await run_file("EBKG17208602,,,,12/25/2026\n")
    plan = plans(result)["EBKG17208602"]
    assert states(plan) == (Step.PROBLEM, Step.NOT_ATTEMPTED) and plan.result == FAILED
    assert plan.quickbooks.message == "invoice 'EBKG17208602' not found in QuickBooks"
    assert plan.vship.message == "not updated either"
    assert plan.message == ("QuickBooks: invoice 'EBKG17208602' not found in QuickBooks | "
                            "VShip: not updated either")
    assert backend.searches == [] and backend.writes == []
    assert result.exit_code == EXIT_INCOMPLETE
    assert "row 2  EBKG17208602: QuickBooks: invoice 'EBKG17208602' not found in QuickBooks" in text


@pytest.mark.parametrize(("in_file", "in_quickbooks"), [
    ("EBKG17208602", "EBKG17208602 A"), ("EBKG17208602 A", "EBKG17208602"), ("EBKG17208602", "EBKG17208602AA"),
    ("267546627 AA", "267546627 A"),
])
async def test_not_found_says_when_quickbooks_has_the_booking_under_another_suffix(
        backend: FakeBackend, run_file: RunFile, in_file: str, in_quickbooks: str) -> None:
    backend.add_invoice(in_quickbooks, eta="2026-12-01")
    backend.add_booking(in_file.split()[0])
    result, _ = await run_file(f"{in_file},,,,12/25/2026\n")
    plan = plans(result)[in_file]
    assert states(plan) == (Step.PROBLEM, Step.NOT_ATTEMPTED)
    assert plan.quickbooks.message == (
        f"invoice {in_file!r} not found in QuickBooks (QuickBooks has {in_quickbooks!r} for this booking - write "
        "the invoice number exactly as it is in QuickBooks)")
    assert backend.writes == []                                   # a hint, never a guess
    assert backend.invoice_eta(in_quickbooks) == "2026-12-01"


async def test_several_invoices_with_one_number_are_not_touched(backend: FakeBackend, run_file: RunFile) -> None:
    backend.add_invoice("NAM1234567", invoice_id="190900")
    backend.add_invoice("NAM1234567", invoice_id="190901")
    backend.add_booking("NAM1234567")
    result, _ = await run_file("NAM1234567,,,,12/25/2026\n")
    plan = plans(result)["NAM1234567"]
    assert states(plan) == (Step.PROBLEM, Step.NOT_ATTEMPTED)
    assert plan.quickbooks.message == ("2 QuickBooks invoices share DocNumber 'NAM1234567' (Ids 190900, 190901) "
                                       "— fix in QBO")
    assert backend.searches == [] and backend.writes == []


async def test_upper_and_lower_case_do_not_matter_when_the_match_is_unique(backend: FakeBackend,
                                                                          run_file: RunFile) -> None:
    backend.add_invoice("EBKG17208602")
    backend.add_booking("EBKG17208602")
    result, _ = await run_file("ebkg17208602,,,,12/25/2026\n")
    assert result.exit_code == EXIT_OK
    assert backend.invoice_eta("EBKG17208602") == "2026-12-25"
    assert backend.booking("EBKG17208602")["expected_Arrival_Date"] == "2026-12-25T00:00:00"


async def test_a_failed_quickbooks_lookup_fails_every_row_and_leaves_vship_alone(backend: FakeBackend,
                                                                                run_file: RunFile) -> None:
    backend.add_invoice("EBKG17208602")
    backend.add_booking("EBKG17208602")
    backend.query_answers = [httpx.Response(500, text="boom")] * 5
    result, _ = await run_file("EBKG17208602,,,,12/25/2026\n267546627,,,,12/26/2026\n")
    for plan in result.plans:
        assert states(plan) == (Step.PROBLEM, Step.NOT_ATTEMPTED)
        assert plan.quickbooks.message.startswith("invoice lookup failed: qbo: unexpected HTTP 500")
    assert backend.searches == [] and backend.writes == []
    assert result.exit_code == EXIT_INCOMPLETE


async def test_a_long_list_of_problems_is_cut_short_on_the_console_but_not_in_the_report(
        backend: FakeBackend, run_file: RunFile) -> None:
    backend.query_answers = [httpx.Response(500, text="boom")] * 50
    rows = "".join(f"EBKG{17208600 + n},,,,12/25/2026\n" for n in range(60))
    result, text = await run_file(rows)
    assert text.count("invoice lookup failed") == 80              # 40 in the plan, 40 in the final summary
    assert text.count("... and 20 more; every row is in the report") == 2
    assert result.report_csv is not None
    assert result.report_csv.read_text(encoding="utf-8-sig").count("invoice lookup failed") == 60


async def test_all_invoice_numbers_go_into_one_batched_query(backend: FakeBackend, run_file: RunFile) -> None:
    rows = ""
    for n in range(30):
        number = f"EBKG{17208600 + n}"
        backend.add_invoice(number, eta="2026-12-25")
        backend.add_booking(number, eta="2026-12-25T00:00:00")
        rows += f"{number},,,,12/25/2026\n"
    result, _ = await run_file(rows)
    assert result.exit_code == EXIT_OK and len(backend.queries) == 2      # 25 per query (QB_QUERY_CHUNK_SIZE)
    assert all(plan.result == UNCHANGED for plan in result.plans)


# ════════════════════════════════════════════════════════════════════════════════════════════════
# QuickBooks: the ETA field
# ════════════════════════════════════════════════════════════════════════════════════════════════
async def test_no_eta_field_known_is_reported_before_the_prompt(backend: FakeBackend, run_file: RunFile) -> None:
    backend.add_invoice("EBKG17208602", eta_field=False)
    backend.add_booking("EBKG17208602")
    result, _ = await run_file("EBKG17208602,,,,12/25/2026\n")
    plan = plans(result)["EBKG17208602"]
    assert plan.quickbooks.status is Step.PROBLEM
    assert plan.quickbooks.message.startswith("Cannot determine the QuickBooks ETA custom field.")
    assert plan.vship.status is Step.UPDATED                      # the invoice exists, so VShip is still updated
    assert plan.result == PARTIAL and result.exit_code == EXIT_INCOMPLETE
    assert backend.invoice_updates == []


async def test_a_configured_field_id_is_used_when_no_invoice_shows_the_field(
        backend: FakeBackend, run_file: RunFile, make_settings: Callable[..., Settings]) -> None:
    backend.add_invoice("EBKG17208602", eta_field=False, container=None)
    backend.add_booking("EBKG17208602")
    result, _ = await run_file("EBKG17208602,,,,12/25/2026\n",
                               use=make_settings(QB_ETA_DEFINITION_ID=ETA_DEFINITION_ID))
    assert result.exit_code == EXIT_OK
    (body,) = backend.invoice_updates
    assert body["CustomField"] == [{"DefinitionId": ETA_DEFINITION_ID, "Name": "ETA", "Type": "DateType",
                                    "DateValue": "2026-12-25"}]


async def test_the_field_is_learned_from_any_invoice_of_the_file(backend: FakeBackend, run_file: RunFile) -> None:
    backend.add_invoice("EBKG17208602", eta_field=False)          # this one does not show the field ...
    backend.add_invoice("267546627", eta="2026-12-01")            # ... this one does
    backend.add_booking("EBKG17208602")
    backend.add_booking("267546627")
    result, _ = await run_file("EBKG17208602,,,,12/25/2026\n267546627,,,,12/26/2026\n")
    assert result.exit_code == EXIT_OK
    assert backend.invoice_eta("EBKG17208602") == "2026-12-25" and backend.invoice_eta("267546627") == "2026-12-26"


async def test_a_text_eta_field_is_read_and_written_in_the_quickbooks_format(backend: FakeBackend,
                                                                           run_file: RunFile) -> None:
    backend.add_invoice("EBKG17208602", eta="12/25/2026", eta_type="StringType")
    backend.add_invoice("267546627", eta="TBD", eta_type="StringType")
    backend.add_booking("EBKG17208602", eta="2026-12-25T00:00:00")
    backend.add_booking("267546627", eta="2026-12-26T00:00:00")
    result, _ = await run_file("EBKG17208602,,,,12/25/2026\n267546627,,,,12/26/2026\n")
    same, changed = plans(result)["EBKG17208602"], plans(result)["267546627"]
    assert same.quickbooks.status is Step.UNCHANGED
    assert changed.quickbooks.before == "TBD (not a date)" and changed.quickbooks.status is Step.UPDATED
    assert backend.invoice_eta("267546627") == "12/26/2026"


# ════════════════════════════════════════════════════════════════════════════════════════════════
# VShip: which booking
# ════════════════════════════════════════════════════════════════════════════════════════════════
async def test_no_vship_booking(backend: FakeBackend, run_file: RunFile) -> None:
    backend.add_invoice("EBKG17208602")
    backend.add_booking("EBKG17208999")
    result, _ = await run_file("EBKG17208602,,,,12/25/2026\n")
    plan = plans(result)["EBKG17208602"]
    assert states(plan) == (Step.UPDATED, Step.PROBLEM) and plan.result == PARTIAL
    assert plan.vship.message == "no VShip booking matches 'EBKG17208602' (candidates: none)"
    assert backend.booking_patches == [] and result.exit_code == EXIT_INCOMPLETE


async def test_the_exact_booking_wins_over_copies(backend: FakeBackend, run_file: RunFile) -> None:
    backend.add_invoice("EBKG17208602")
    backend.add_booking("EBKG17208602_Copy_76099", booking_id=90001)
    backend.add_booking("EBKG17208602", booking_id=72892)
    backend.add_booking("XEBKG17208602", booking_id=90002)
    result, _ = await run_file("EBKG17208602,,,,12/25/2026\n")
    assert [booking_id for booking_id, _ in backend.booking_patches] == ["72892"]
    assert plans(result)["EBKG17208602"].warnings == []


async def test_a_carrier_booking_number_may_match_a_copy_like_in_the_eta_tool(backend: FakeBackend,
                                                                             run_file: RunFile) -> None:
    backend.add_invoice("EBKG17208602 A")
    backend.add_booking("EBKG17208602_Copy_76099", booking_id=90001)
    result, text = await run_file("EBKG17208602 A,,,,12/25/2026\n")
    plan = plans(result)["EBKG17208602 A"]
    assert states(plan) == (Step.UPDATED, Step.UPDATED)
    assert plan.warnings == ["VShip has no booking numbered exactly 'EBKG17208602'; the closest one, "
                             "'EBKG17208602_Copy_76099', is updated (the eta tool picks the same one)"]
    assert "Warnings:" in text and "EBKG17208602_Copy_76099" in text
    assert [booking_id for booking_id, _ in backend.booking_patches] == ["90001"]
    assert result.exit_code == EXIT_OK


async def test_an_unknown_kind_of_number_needs_an_exact_vship_booking(backend: FakeBackend,
                                                                     run_file: RunFile) -> None:
    """"1001" is contained in EBKG17210012: an ordinary invoice number must never patch that booking."""
    backend.add_invoice("1001")
    backend.add_booking("EBKG17210012", booking_id=5)
    result, _ = await run_file("1001,,,,12/25/2026\n")
    plan = plans(result)["1001"]
    assert states(plan) == (Step.UPDATED, Step.PROBLEM)
    assert plan.vship.message == (
        "no VShip booking is numbered '1001' (closest: 'EBKG17210012') - not updated: this number is not a known "
        "carrier's booking number, so only an exact match counts")
    assert backend.booking_patches == []

    backend.add_booking("1001", booking_id=6)                     # with an exact booking it is updated
    result, _ = await run_file("1001,,,,12/26/2026\n")
    assert [booking_id for booking_id, _ in backend.booking_patches] == ["6"]
    assert result.exit_code == EXIT_OK


async def test_a_longer_number_that_starts_the_same_is_a_different_booking(backend: FakeBackend,
                                                                          run_file: RunFile) -> None:
    """VShip's search finds 2675466271 for 267546627. The eta tool's ranking would take it; here it is refused."""
    backend.add_invoice("267546627")
    backend.add_booking("2675466271", booking_id=1)
    backend.add_booking("1267546627", booking_id=2)
    result, _ = await run_file("267546627,,,,12/25/2026\n")
    plan = plans(result)["267546627"]
    assert states(plan) == (Step.UPDATED, Step.PROBLEM)
    assert plan.vship.message == ("no VShip booking is numbered '267546627' (closest: '2675466271', '1267546627') "
                                  "- not updated: the ones found are different numbers")
    assert backend.booking_patches == []

    backend.add_booking("267546627_Copy_9", booking_id=3)          # an annotated copy of the booking itself
    result, _ = await run_file("267546627,,,,12/26/2026\n")
    assert [booking_id for booking_id, _ in backend.booking_patches] == ["3"]
    assert "the closest one, '267546627_Copy_9', is updated" in plans(result)["267546627"].warnings[0]


async def test_a_mistyped_booking_number_cannot_reach_a_similar_booking(backend: FakeBackend,
                                                                       run_file: RunFile) -> None:
    """One digit short, and an invoice with that number happens to exist: the real booking that merely starts
    with it is not patched."""
    backend.add_invoice("EBKG1720860")
    backend.add_booking("EBKG17208602")
    result, _ = await run_file("EBKG1720860,,,,12/25/2026\n")
    assert plans(result)["EBKG1720860"].vship.status is Step.PROBLEM
    assert backend.booking_patches == []


async def test_an_invoice_number_without_a_booking_number_updates_quickbooks_only(backend: FakeBackend,
                                                                                 run_file: RunFile) -> None:
    backend.add_invoice("HLCU1234567 C")
    backend.add_booking("HLCU1234567")
    result, _ = await run_file("HLCU1234567 C,,,,12/25/2026\n")
    plan = plans(result)["HLCU1234567 C"]
    assert states(plan) == (Step.UPDATED, Step.PROBLEM) and plan.result == PARTIAL
    assert plan.vship.message == "not updated: no booking number recognised in invoice number 'HLCU1234567 C'"
    assert backend.searches == [] and backend.booking_patches == []
    assert backend.invoice_eta("HLCU1234567 C") == "2026-12-25"


async def test_several_vship_bookings_with_the_same_number(backend: FakeBackend, run_file: RunFile) -> None:
    backend.add_invoice("EBKG17208602")
    backend.add_booking("EBKG17208602", booking_id=11)
    backend.add_booking("EBKG17208602", booking_id=12)
    result, _ = await run_file("EBKG17208602,,,,12/25/2026\n")
    assert plans(result)["EBKG17208602"].warnings == [
        "VShip has 2 bookings numbered 'EBKG17208602'; the first one (id 11) is updated"]
    assert [booking_id for booking_id, _ in backend.booking_patches] == ["11"]


async def test_two_invoices_of_one_booking_are_written_to_vship_once(backend: FakeBackend,
                                                                    run_file: RunFile) -> None:
    backend.add_invoice("EBKG17208602")
    backend.add_invoice("EBKG17208602 C 2")
    backend.add_booking("EBKG17208602", booking_id=72892)
    result, _ = await run_file("EBKG17208602,,,,12/25/2026\nEBKG17208602 C 2,,,,12/25/2026\n")
    assert result.exit_code == EXIT_OK
    assert backend.booking_patches == [("72892", {"booking_Id": "72892",
                                                  "expected_Arrival_Date": "2026-12-25T00:00:00"})]
    assert len(backend.invoice_updates) == 2 and len(backend.searches) == 1
    assert all(states(plan) == (Step.UPDATED, Step.UPDATED) for plan in result.plans)


async def test_two_invoices_of_one_booking_that_disagree_do_not_touch_vship(backend: FakeBackend,
                                                                           run_file: RunFile) -> None:
    backend.add_invoice("EBKG17208602")
    backend.add_invoice("EBKG17208602 C 2")
    backend.add_booking("EBKG17208602")
    result, _ = await run_file("EBKG17208602,,,,12/25/2026\nEBKG17208602 C 2,,,,12/26/2026\n")
    for plan in result.plans:
        assert states(plan) == (Step.UPDATED, Step.PROBLEM)
        assert plan.vship.message == ("not updated: rows 2, 3 give different ETAs for VShip booking "
                                      "'EBKG17208602'")
    assert backend.booking_patches == [] and len(backend.invoice_updates) == 2
    assert result.exit_code == EXIT_INCOMPLETE


async def test_a_failed_vship_search_is_reported_for_that_row_only(backend: FakeBackend, run_file: RunFile) -> None:
    backend.add_invoice("EBKG17208602")
    backend.add_booking("EBKG17208602")
    backend.search_answers = [httpx.Response(500, text="down")] * 4
    result, _ = await run_file("EBKG17208602,,,,12/25/2026\n")
    plan = plans(result)["EBKG17208602"]
    assert states(plan) == (Step.UPDATED, Step.PROBLEM)
    assert plan.vship.message.startswith("booking lookup failed: vship: unexpected HTTP 500")


# ════════════════════════════════════════════════════════════════════════════════════════════════
# VShip: the current value
# ════════════════════════════════════════════════════════════════════════════════════════════════
async def test_both_systems_already_up_to_date_needs_no_prompt(backend: FakeBackend, run_file: RunFile) -> None:
    backend.add_invoice("EBKG17208602", eta="2026-12-25")
    backend.add_booking("EBKG17208602", eta="2026-12-25T00:00:00")
    result, text = await run_file("EBKG17208602,,,,12/25/2026\n", yes=False)      # not a TTY, no --yes
    plan = plans(result)["EBKG17208602"]
    assert states(plan) == (Step.UNCHANGED, Step.UNCHANGED) and plan.result == UNCHANGED
    assert result.exit_code == EXIT_OK and backend.writes == []
    assert "0 row(s) updated, 1 already up to date, 0 with problems" in text


@pytest.mark.parametrize("key", ["expected_Arrival_Date", "expectedArrivalDate", "ExpectedArrivalDate",
                                 "expected_arrival_date"])
async def test_the_current_vship_eta_is_found_however_the_field_is_spelled(backend: FakeBackend, run_file: RunFile,
                                                                         key: str) -> None:
    backend.eta_key_in_get = key
    backend.add_invoice("EBKG17208602", eta="2026-12-25")
    backend.add_booking("EBKG17208602", eta="2026-12-25T00:00:00")
    result, _ = await run_file("EBKG17208602,,,,12/25/2026\n")
    assert plans(result)["EBKG17208602"].vship.status is Step.UNCHANGED and backend.booking_patches == []


@pytest.mark.parametrize("current", [None, "0001-01-01T00:00:00", "soon", ""])
async def test_an_unreadable_current_vship_eta_means_the_update_is_made(backend: FakeBackend, run_file: RunFile,
                                                                       current: str | None) -> None:
    backend.add_invoice("EBKG17208602", eta="2026-12-25")
    backend.add_booking("EBKG17208602", eta=current)
    result, text = await run_file("EBKG17208602,,,,12/25/2026\n")
    plan = plans(result)["EBKG17208602"]
    assert plan.vship.status is Step.UPDATED and plan.vship.before == "(unknown)"
    assert len(backend.booking_patches) == 1 and "(unknown) -> 2026-12-25" in text


async def test_a_vship_answer_without_the_eta_or_a_failed_read_still_updates(backend: FakeBackend,
                                                                            run_file: RunFile) -> None:
    backend.eta_key_in_get = ""
    backend.add_invoice("EBKG17208602")
    backend.add_invoice("267546627")
    backend.add_booking("EBKG17208602", booking_id=1)
    backend.add_booking("267546627", booking_id=2)
    backend.booking_answers["2"] = [httpx.Response(500, text="down")] * 4
    result, _ = await run_file("EBKG17208602,,,,12/25/2026\n267546627,,,,12/26/2026\n")
    assert result.exit_code == EXIT_OK
    assert sorted(booking_id for booking_id, _ in backend.booking_patches) == ["1", "2"]


async def test_a_date_only_eta_keeps_a_time_vship_already_has_on_that_day(backend: FakeBackend,
                                                                         run_file: RunFile) -> None:
    backend.add_invoice("EBKG17208602", eta="2026-12-25")
    backend.add_booking("EBKG17208602", eta="2026-12-25T14:00:00")
    result, _ = await run_file("EBKG17208602,,,,12/25/2026\n")
    plan = plans(result)["EBKG17208602"]
    assert plan.vship.status is Step.UNCHANGED and plan.vship.before == "2026-12-25 14:00"
    assert backend.booking("EBKG17208602")["expected_Arrival_Date"] == "2026-12-25T14:00:00"


async def test_an_eta_with_a_time_is_written_with_it_to_vship_and_as_a_date_to_quickbooks(backend: FakeBackend,
                                                                                        run_file: RunFile) -> None:
    backend.add_invoice("EBKG17208602", eta="2026-12-25")
    backend.add_booking("EBKG17208602", eta="2026-12-25T00:00:00")
    result, _ = await run_file("EBKG17208602,,,,12/25/2026 2:30 PM\n")
    plan = plans(result)["EBKG17208602"]
    assert states(plan) == (Step.UNCHANGED, Step.UPDATED)
    assert backend.booking("EBKG17208602")["expected_Arrival_Date"] == "2026-12-25T14:30:00"
    assert backend.invoice_updates == []


# ════════════════════════════════════════════════════════════════════════════════════════════════
# Rows that are not applied, and row selection
# ════════════════════════════════════════════════════════════════════════════════════════════════
async def test_rows_with_input_problems_are_reported_and_cause_no_lookup(backend: FakeBackend,
                                                                        run_file: RunFile) -> None:
    backend.add_invoice("EBKG17208602")
    backend.add_booking("EBKG17208602")
    result, text = await run_file(
        "EBKG17208602,,,,12/25/2026\n"
        "NOETA1,,,,\n"
        "BADDATE1,,,,25/12/2026\n"
        "TWICE1,,,,1/1/2027\nTWICE1,,,,1/2/2027\n"
        "EBKG17208602,,,,12/25/2026\n")
    by_line = {plan.row.line_no: plan for plan in result.plans}
    assert [by_line[n].result for n in (2, 3, 4, 5, 6, 7)] == ["OK", SKIPPED, FAILED, FAILED, FAILED, SKIPPED]
    assert backend.queries == ["SELECT * FROM Invoice WHERE DocNumber IN ('EBKG17208602') MAXRESULTS 1000"]
    assert "Skipped ...... 2 (no ETA given: 1, duplicate: 1)" in text
    assert "row 4  BADDATE1: ETA: '25/12/2026' is not a month-first date" in text
    assert "row 5  TWICE1: invoice TWICE1 has different ETAs in this file (rows 5, 6)" in text
    assert result.exit_code == EXIT_INCOMPLETE


async def test_an_eta_in_the_wrong_year_is_not_applied(backend: FakeBackend, run_file: RunFile) -> None:
    """Today is 2026-12-14 in the tests. 12/25/62 is what a slip of the finger makes of 12/25/26."""
    for number in ("EBKG17208601", "EBKG17208602", "EBKG17208603", "EBKG17208604", "EBKG17208605"):
        backend.add_invoice(number)
        backend.add_booking(number)
    result, text = await run_file(
        "EBKG17208601,,,,12/25/62\n"            # 2062
        "EBKG17208602,,,,12/25/2023\n"          # three years ago
        "EBKG17208603,,,,12/25/2025\n"          # last year: allowed, with a warning
        "EBKG17208604,,,,3/1/2028\n"            # more than a year out: allowed, with a warning
        "EBKG17208605,,,,12/25/2026\n")
    by = plans(result)
    assert by["EBKG17208601"].result == FAILED and by["EBKG17208602"].result == FAILED
    assert by["EBKG17208601"].message == ("ETA 2062-12-25 is more than two years from today (2026-12-14) - check "
                                          "the year")
    assert by["EBKG17208603"].warnings == ["the ETA 2025-12-25 is 354 days in the past"]
    assert by["EBKG17208604"].warnings == ["the ETA 2028-03-01 is 443 days from today"]
    assert by["EBKG17208605"].warnings == []
    assert [by[n].result for n in ("EBKG17208603", "EBKG17208604", "EBKG17208605")] == ["OK", "OK", "OK"]
    assert backend.invoice_eta("EBKG17208601") is None and backend.invoice_eta("EBKG17208602") is None
    assert "EBKG17208601" not in backend.queries[0] and "EBKG17208602" not in backend.queries[0]
    assert "Warnings:" in text and "354 days in the past" in text
    assert result.exit_code == EXIT_INCOMPLETE


async def test_a_file_with_nothing_to_apply_does_not_sign_in(backend: FakeBackend, run_file: RunFile,
                                                            state_dir: Path) -> None:
    result, text = await run_file("NOETA1,,,,\nBADDATE1,,,,nonsense\n")
    assert backend.requests == []                                 # no token refresh, no login
    assert not (state_dir / "run.lock").exists() and not (state_dir / "tokens.json").exists()
    assert "Nothing in this file can be applied." in text
    assert result.exit_code == EXIT_INCOMPLETE and result.report_csv is not None

    result, text = await run_file("NOETA1,,,,\n")                 # only skipped rows: nothing is wrong
    assert result.exit_code == EXIT_OK and backend.requests == []


async def test_a_file_without_data_rows(backend: FakeBackend, run_file: RunFile) -> None:
    result, text = await run_file("")
    assert result.exit_code == EXIT_OK and backend.requests == []
    assert "eta.csv has no data rows - nothing to do." in text


async def test_only_and_limit(backend: FakeBackend, run_file: RunFile) -> None:
    for number in ("EBKG17208601", "EBKG17208602", "EBKG17208603", "267546627"):
        backend.add_invoice(number if number != "EBKG17208603" else "EBKG17208603 A")
        backend.add_booking(number)
    rows = ("EBKG17208601,,,,12/25/2026\nEBKG17208602,,,,12/25/2026\nEBKG17208603 A,,,,12/25/2026\n"
            "267546627,,,,12/25/2026\n")
    result, _ = await run_file(rows, only=["ebkg17208602", "EBKG17208603", " "])     # invoice or booking number
    assert sorted(plans(result)) == ["EBKG17208602", "EBKG17208603 A"]
    assert len(backend.invoice_updates) == 2

    result, _ = await run_file(rows, limit=1)
    assert list(plans(result)) == ["EBKG17208601"]

    result, _ = await run_file(rows, only=["267546627", "EBKG17208601"], limit=1)   # --limit after --only
    assert list(plans(result)) == ["EBKG17208601"]

    requests = len(backend.requests)
    result, text = await run_file(rows, only=["NOSUCH1"])
    assert result.exit_code == EXIT_OK and result.plans == [] and len(backend.requests) == requests
    assert "No row of eta.csv matches --only / --limit - nothing to do." in text


async def test_a_rejected_stale_query_is_not_a_crash(backend: FakeBackend, run_file: RunFile) -> None:
    """QuickBooks refusing the query for one number (HTTP 200 with a Fault) reads as "not found"."""
    backend.add_invoice("EBKG17208602")
    backend.query_answers = [httpx.Response(200, json=fault("4001", "Invalid query"))]
    result, _ = await run_file("EBKG17208602,,,,12/25/2026\n")
    assert plans(result)["EBKG17208602"].quickbooks.status is Step.PROBLEM
    assert result.exit_code == EXIT_INCOMPLETE and backend.writes == []
