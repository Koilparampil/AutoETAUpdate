"""Applying the plan: the exact requests, what happens when a write fails, the prompt, and Ctrl+C."""

from __future__ import annotations

import asyncio
import csv
import json
import logging
from collections.abc import Callable
from pathlib import Path
from typing import Any

import httpx
import pytest
from conftest import RunFile
from fake_services import COMPANY, ETA_DEFINITION_ID, VSHIP_BASE, FakeBackend, fault

from auto_eta_update import updater
from auto_eta_update._vendor.eta_automations.config import Settings
from auto_eta_update._vendor.eta_automations.run_lock import run_lock
from auto_eta_update.model import FAILED, INTERRUPTED, OK, PARTIAL, UNCHANGED, RowPlan, Step
from auto_eta_update.report import REPORT_COLUMNS
from auto_eta_update.updater import EXIT_ABORTED, EXIT_CONFIG, EXIT_INCOMPLETE, EXIT_OK, RunResult

ROWS = ("EBKG17208602,ACME IMPORTS,MSC,11/28/2026,12/25/2026\n"
        "267546627 A,OTHER CO,Maersk,12/1/2026,1/9/2027\n")


def plans(result: RunResult) -> dict[str, RowPlan]:
    return {plan.row.invoice_no: plan for plan in result.plans}


def two_shipments(backend: FakeBackend) -> None:
    backend.add_invoice("EBKG17208602", eta="2026-12-18", invoice_id="190613")
    backend.add_booking("EBKG17208602", eta="2026-12-18T00:00:00", booking_id=72892)
    backend.add_invoice("267546627 A", invoice_id="190700", customer="OTHER CO", container=None)
    backend.add_booking("267546627", booking_id=72893)


def report_rows(result: RunResult) -> list[dict[str, str]]:
    assert result.report_csv is not None
    with open(result.report_csv, encoding="utf-8-sig", newline="") as handle:
        return list(csv.DictReader(handle))


# ════════════════════════════════════════════════════════════════════════════════════════════════
# The happy path, request by request
# ════════════════════════════════════════════════════════════════════════════════════════════════
async def test_updates_both_systems_with_exactly_these_requests(backend: FakeBackend, run_file: RunFile) -> None:
    two_shipments(backend)
    result, text = await run_file(ROWS)

    assert result.exit_code == EXIT_OK
    assert [plan.result for plan in result.plans] == [OK, OK]
    assert backend.unexpected == []

    # QuickBooks: one sparse update per invoice, carrying the invoice's other custom fields as they were and
    # the ETA entry - nothing else (no DocNumber, no e-mail fields)
    assert backend.invoice_updates == [
        {"Id": "190613", "SyncToken": "0", "sparse": True, "CustomField": [
            {"DefinitionId": "1", "Name": "Container No.", "Type": "StringType", "StringValue": "MSCU1234567"},
            {"DefinitionId": ETA_DEFINITION_ID, "Name": "ETA", "Type": "DateType", "DateValue": "2026-12-25"}]},
        {"Id": "190700", "SyncToken": "0", "sparse": True, "CustomField": [
            {"DefinitionId": ETA_DEFINITION_ID, "Name": "ETA", "Type": "DateType", "DateValue": "2027-01-09"}]},
    ]
    for request in backend.requests:
        if request.method == "POST" and str(request.url).startswith(f"{COMPANY}/invoice?"):
            assert request.url.params["minorversion"] == "75"
            assert request.url.params["include"] == "enhancedAllCustomFields"
            assert len(request.url.params["requestid"]) == 32
            assert request.headers["Authorization"] == "Bearer AT-1"

    # VShip: one PATCH per booking with the two fields the eta tool sends
    assert backend.booking_patches == [
        ("72892", {"booking_Id": "72892", "expected_Arrival_Date": "2026-12-25T00:00:00"}),
        ("72893", {"booking_Id": "72893", "expected_Arrival_Date": "2027-01-09T00:00:00"}),
    ]
    assert sorted(backend.searches) == ["267546627", "EBKG17208602"]

    # the stored values
    assert backend.invoice("EBKG17208602")["DocNumber"] == "EBKG17208602"
    assert backend.invoice("267546627 A")["DocNumber"] == "267546627 A"       # the notice suffix stays
    assert backend.invoice("EBKG17208602")["EmailStatus"] == "NeedToSend"
    assert backend.invoice_eta("EBKG17208602") == "2026-12-25"
    assert backend.booking("267546627")["expected_Arrival_Date"] == "2027-01-09T00:00:00"

    assert "Done (run " in text and "2 row(s) updated, 0 already up to date, 0 with problems" in text


async def test_the_report(backend: FakeBackend, run_file: RunFile, output_dir: Path, env_file: Path,
                          state_dir: Path) -> None:
    two_shipments(backend)
    result, _ = await run_file(ROWS)
    assert result.report_csv == output_dir / "reports" / f"eta_update_{result.run_id}.csv"
    assert result.report_csv.read_bytes().startswith(b"\xef\xbb\xbf")         # BOM: Excel reads it as UTF-8
    first, second = report_rows(result)
    assert tuple(first) == REPORT_COLUMNS
    assert first == {
        "row": "2", "invoice_no": "EBKG17208602", "customer": "ACME IMPORTS", "carrier": "MSC",
        "sailing": "11/28/2026", "eta": "2026-12-25", "result": "OK",
        "quickbooks": "UPDATED", "quickbooks_before": "2026-12-18", "quickbooks_after": "2026-12-25",
        "quickbooks_invoice_id": "190613", "quickbooks_customer": "ACME IMPORTS",
        "vship": "UPDATED", "vship_before": "2026-12-18", "vship_after": "2026-12-25",
        "vship_booking_no": "EBKG17208602", "vship_booking_id": "72892", "message": "", "warnings": "",
    }
    assert (second["quickbooks_before"], second["vship_before"], second["vship_booking_no"]) == (
        "(empty)", "(unknown)", "267546627")

    document = json.loads(result.report_json.read_text(encoding="utf-8"))      # type: ignore[union-attr]
    assert document["stage"] == "final" and document["exit_code"] == 0
    assert document["settings_file"] == str(env_file) and document["state_folder"] == str(state_dir)
    assert document["counts"]["results"] == {"OK": 2}
    assert document["counts"]["quickbooks"] == {"UPDATED": 2} and document["counts"]["vship"] == {"UPDATED": 2}
    assert [row["invoice_no"] for row in document["rows"]] == ["EBKG17208602", "267546627 A"]
    text = result.report_json.read_text(encoding="utf-8")                      # type: ignore[union-attr]
    for secret in ("RT-1", "AT-1", "test-qb-client-secret", "test-vship-password", "vship-token"):
        assert secret not in text


async def test_running_the_same_file_again_changes_nothing(backend: FakeBackend, run_file: RunFile) -> None:
    two_shipments(backend)
    await run_file(ROWS)
    written = len(backend.writes)
    result, text = await run_file(ROWS, yes=False)                  # nothing to confirm, so no prompt either
    assert result.exit_code == EXIT_OK and len(backend.writes) == written
    assert [plan.result for plan in result.plans] == [UNCHANGED, UNCHANGED]
    assert "0 row(s) updated, 2 already up to date" in text


@pytest.mark.parametrize(("invoice_no", "booking_no"), [
    ("EBKG17208602 A R", "EBKG17208602"), ("NAM1234567 C", "NAM1234567"), ("267546627/$150/RlsR", "267546627"),
    ("EBKG17208602 AA", "EBKG17208602"), ("S312345678R", "S312345678"),
])
async def test_annotated_invoice_numbers_are_updated_in_both_systems(backend: FakeBackend, run_file: RunFile,
                                                                    invoice_no: str, booking_no: str) -> None:
    """The eta tool skips or sets aside these numbers; an ETA given for them here is applied."""
    backend.add_invoice(invoice_no)
    backend.add_booking(booking_no)
    result, _ = await run_file(f'"{invoice_no}",,,,12/25/2026\n')
    assert result.exit_code == EXIT_OK
    assert backend.invoice_eta(invoice_no) == "2026-12-25"
    assert backend.invoice(invoice_no)["DocNumber"] == invoice_no
    assert backend.booking(booking_no)["expected_Arrival_Date"] == "2026-12-25T00:00:00"
    assert backend.searches == [booking_no]


async def test_many_rows(backend: FakeBackend, run_file: RunFile) -> None:
    rows = ""
    for n in range(60):
        number = f"EBKG{17208600 + n}"
        backend.add_invoice(number, eta="2026-12-01")
        backend.add_booking(number, eta="2026-12-01T00:00:00")
        rows += f"{number},,,,12/{n % 28 + 1}/2026\n"
    result, text = await run_file(rows)
    assert result.exit_code == EXIT_OK
    assert len(backend.invoice_updates) == 57 and len(backend.booking_patches) == 57      # 3 rows keep 12/1
    for n in range(60):
        assert backend.invoice_eta(f"EBKG{17208600 + n}") == f"2026-12-{n % 28 + 1:02d}"
    assert "... and 17 more row(s); every row is in the report" in text


# ════════════════════════════════════════════════════════════════════════════════════════════════
# Failed writes: the other system still gets its update, and the row says what happened
# ════════════════════════════════════════════════════════════════════════════════════════════════
async def test_a_rejected_quickbooks_update_does_not_stop_vship(backend: FakeBackend, run_file: RunFile) -> None:
    two_shipments(backend)
    backend.update_answers["190613"] = [httpx.Response(400, json=fault("6000", "A business validation error",
                                                                       "The transaction is in a closed period"))]
    result, text = await run_file(ROWS)
    failed, fine = plans(result)["EBKG17208602"], plans(result)["267546627 A"]
    assert (failed.quickbooks.status, failed.vship.status, failed.result) == (Step.FAILED, Step.UPDATED, PARTIAL)
    assert failed.quickbooks.message == ("qbo: update rejected: 6000 A business validation error — The transaction "
                                         "is in a closed period (HTTP 400)")
    assert fine.result == OK
    assert backend.invoice_eta("EBKG17208602") == "2026-12-18"
    assert backend.booking("EBKG17208602")["expected_Arrival_Date"] == "2026-12-25T00:00:00"
    assert result.exit_code == EXIT_INCOMPLETE
    assert "1 row(s) updated, 0 already up to date, 1 with problems" in text
    assert "row 2  EBKG17208602: QuickBooks: qbo: update rejected: 6000" in text


async def test_a_failed_vship_patch_does_not_stop_quickbooks(backend: FakeBackend, run_file: RunFile) -> None:
    two_shipments(backend)
    backend.patch_answers["72892"] = [httpx.Response(500, text="Internal Server Error")]
    result, _ = await run_file(ROWS)
    plan = plans(result)["EBKG17208602"]
    assert (plan.quickbooks.status, plan.vship.status, plan.result) == (Step.UPDATED, Step.FAILED, PARTIAL)
    assert plan.vship.message == (
        "vship: unexpected HTTP 500 for PATCH /api/Bookings/72892 (HTTP 500) body: Internal Server Error - it may "
        "or may not have been saved; run the same file again to check")
    assert backend.invoice_eta("EBKG17208602") == "2026-12-25"
    assert len(backend.booking_patches) == 2                        # the 500 was not retried
    assert result.exit_code == EXIT_INCOMPLETE


async def test_a_vship_timeout_is_not_retried_and_the_outcome_is_called_unknown(backend: FakeBackend,
                                                                              run_file: RunFile) -> None:
    two_shipments(backend)
    backend.patch_answers["72892"] = [httpx.ReadTimeout("timed out")]
    result, _ = await run_file(ROWS)
    plan = plans(result)["EBKG17208602"]
    assert plan.vship.status is Step.FAILED
    assert plan.vship.message.startswith("vship: network error: ReadTimeout")
    assert plan.vship.message.endswith("it may or may not have been saved; run the same file again to check")
    assert [booking_id for booking_id, _ in backend.booking_patches].count("72892") == 1

    # ... and running the same file again repairs it
    result, _ = await run_file(ROWS)
    assert result.exit_code == EXIT_OK
    assert backend.booking("EBKG17208602")["expected_Arrival_Date"] == "2026-12-25T00:00:00"


@pytest.mark.parametrize("answer", [httpx.Response(404, json={"message": "Booking not found"}),
                                    httpx.Response(400, json={"message": "bad date"}),
                                    httpx.ConnectError("no route to host")])
async def test_a_refused_or_never_sent_vship_patch_is_plainly_failed(backend: FakeBackend, run_file: RunFile,
                                                                   answer: Any) -> None:
    two_shipments(backend)
    backend.patch_answers["72892"] = [answer] * 4
    result, _ = await run_file(ROWS)
    plan = plans(result)["EBKG17208602"]
    assert plan.vship.status is Step.FAILED and "may or may not" not in plan.vship.message


async def test_an_unexpected_error_in_one_write_does_not_stop_the_others(backend: FakeBackend,
                                                                        run_file: RunFile) -> None:
    two_shipments(backend)
    backend.patch_answers["72892"] = [RuntimeError("something nobody thought of")]
    result, _ = await run_file(ROWS)
    assert plans(result)["EBKG17208602"].vship.message == "something nobody thought of"
    assert plans(result)["267546627 A"].result == OK and result.exit_code == EXIT_INCOMPLETE


async def test_an_invoice_edited_meanwhile_is_read_again_and_updated(backend: FakeBackend,
                                                                    run_file: RunFile) -> None:
    two_shipments(backend)
    backend.update_answers["190613"] = [httpx.Response(400, json=fault("5010", "Stale Object Error"))]
    result, _ = await run_file(ROWS)
    assert result.exit_code == EXIT_OK and backend.invoice_eta("EBKG17208602") == "2026-12-25"
    assert [body["Id"] for body in backend.invoice_updates].count("190613") == 2


async def test_quickbooks_accepting_but_not_storing_the_eta_is_a_failure(backend: FakeBackend,
                                                                        run_file: RunFile) -> None:
    """The known risk of the QuickBooks API (date custom fields that can be read but not written)."""
    two_shipments(backend)
    backend.ignore_eta_writes = True
    result, _ = await run_file(ROWS)
    plan = plans(result)["EBKG17208602"]
    assert plan.quickbooks.status is Step.FAILED
    assert "QuickBooks accepted the update but the ETA custom field did not change" in plan.quickbooks.message
    assert "may or may not" not in plan.quickbooks.message
    assert plan.vship.status is Step.UPDATED and result.exit_code == EXIT_INCOMPLETE


async def test_a_quickbooks_outage_while_writing(backend: FakeBackend, run_file: RunFile) -> None:
    two_shipments(backend)
    backend.update_answers["190613"] = [httpx.Response(500, text="oops")] * 5
    result, _ = await run_file(ROWS)
    plan = plans(result)["EBKG17208602"]
    assert plan.quickbooks.status is Step.FAILED and plan.quickbooks.message.endswith(
        "it may or may not have been saved; run the same file again to check")
    assert [body["Id"] for body in backend.invoice_updates].count("190613") == 5     # retried with one requestid
    request_ids = {r.url.params["requestid"] for r in backend.requests
                   if r.method == "POST" and "/invoice?" in str(r.url) and b'"190613"' in r.content}
    assert len(request_ids) == 1


# ════════════════════════════════════════════════════════════════════════════════════════════════
# The prompt
# ════════════════════════════════════════════════════════════════════════════════════════════════
@pytest.mark.parametrize("answer", ["y", "Y", " yes ", "YES"])
async def test_yes_at_the_prompt_applies(backend: FakeBackend, run_file: RunFile, answer: str) -> None:
    two_shipments(backend)
    asked: list[str] = []

    def reply(prompt: str) -> str:
        asked.append(prompt)
        return answer

    result, _ = await run_file(ROWS, yes=False, is_tty=lambda: True, input_fn=reply)
    assert asked == ["Apply 2 QuickBooks update(s) and 2 VShip update(s)? [y/N] "]
    assert result.exit_code == EXIT_OK and len(backend.invoice_updates) == 2


@pytest.mark.parametrize("answer", ["", "n", "no", "yep", "j", "1"])
async def test_anything_else_changes_nothing(backend: FakeBackend, run_file: RunFile, answer: str) -> None:
    two_shipments(backend)
    result, text = await run_file(ROWS, yes=False, is_tty=lambda: True, input_fn=lambda _prompt: answer)
    assert result.exit_code == EXIT_ABORTED and backend.writes == []
    assert result.message == "Aborted: nothing was changed." and "Aborted: nothing was changed." in text
    document = json.loads(result.report_json.read_text(encoding="utf-8"))      # type: ignore[union-attr]
    assert document["stage"] == "aborted" and document["exit_code"] == EXIT_ABORTED


async def test_end_of_input_at_the_prompt_changes_nothing(backend: FakeBackend, run_file: RunFile) -> None:
    two_shipments(backend)

    def closed(_prompt: str) -> str:
        raise EOFError

    result, _ = await run_file(ROWS, yes=False, is_tty=lambda: True, input_fn=closed)
    assert result.exit_code == EXIT_ABORTED and backend.writes == []


async def test_not_interactive_without_yes_changes_nothing(backend: FakeBackend, run_file: RunFile) -> None:
    two_shipments(backend)

    def never(_prompt: str) -> str:
        raise AssertionError("must not prompt without a terminal")

    result, text = await run_file(ROWS, yes=False, is_tty=lambda: False, input_fn=never)
    assert result.exit_code == EXIT_ABORTED and backend.writes == []
    assert "Not running interactively and --yes was not given: nothing was changed." in text


async def test_the_plan_is_on_disk_before_the_prompt(backend: FakeBackend, run_file: RunFile,
                                                    output_dir: Path) -> None:
    two_shipments(backend)
    seen: list[str] = []

    def look(_prompt: str) -> str:
        (report,) = (output_dir / "reports").glob("eta_update_*.json")
        seen.append(json.loads(report.read_text(encoding="utf-8"))["stage"])
        assert backend.writes == []
        return "y"

    await run_file(ROWS, yes=False, is_tty=lambda: True, input_fn=look)
    assert seen == ["plan"]


# ════════════════════════════════════════════════════════════════════════════════════════════════
# Preflight: the lock, the one-.env check, sign-in
# ════════════════════════════════════════════════════════════════════════════════════════════════
async def test_another_run_holding_the_lock_stops_this_one(backend: FakeBackend, run_file: RunFile,
                                                          state_dir: Path) -> None:
    two_shipments(backend)
    with run_lock(state_dir):                                       # what a running `eta run` holds
        result, _ = await run_file(ROWS)
        dry, _ = await run_file(ROWS, dry_run=True)                  # a dry run signs in too, so it waits as well
    for outcome in (result, dry):
        assert outcome.exit_code == EXIT_CONFIG
        assert outcome.message.startswith("Another ETAutomationsAPI run is in progress (lock: ")
        assert "never run at the same time" in outcome.message
    assert backend.requests == []
    result, _ = await run_file(ROWS)                                 # released: now it runs
    assert result.exit_code == EXIT_OK


async def test_the_lock_is_released_after_the_run(backend: FakeBackend, run_file: RunFile, state_dir: Path) -> None:
    two_shipments(backend)
    await run_file(ROWS)
    with run_lock(state_dir):
        pass


async def test_an_env_file_that_does_not_match_the_saved_sign_in_stops_before_any_request(
        backend: FakeBackend, run_file: RunFile, token_store: Any) -> None:
    two_shipments(backend)
    token_store.put("qbo", {"access_token": "AT-0", "expires_at": 0.0, "refresh_token": "RT-2",
                            "refresh_token_seed": "RT-1", "realm_id": "1234567890"})
    result, _ = await run_file(ROWS)
    assert result.exit_code == EXIT_CONFIG and backend.requests == []
    assert "holds an older QB_REFRESH_TOKEN" in result.message and "--allow-env-mismatch" in result.message

    result, _ = await run_file(ROWS, allow_env_mismatch=True)
    assert result.exit_code == EXIT_OK


async def test_a_rotated_refresh_token_goes_to_tokens_json_and_back_into_the_env_file(
        backend: FakeBackend, run_file: RunFile, token_store: Any, env_file: Path,
        make_settings: Callable[..., Settings]) -> None:
    two_shipments(backend)
    backend.next_refresh_token = "RT-2"
    result, _ = await run_file(ROWS)
    assert result.exit_code == EXIT_OK
    assert token_store.get("qbo")["refresh_token"] == "RT-2"
    assert "QB_REFRESH_TOKEN=RT-2\n" in env_file.read_text(encoding="utf-8")
    # the next run, started from that same file, passes the check and reuses the saved access token
    result, _ = await run_file(ROWS, use=make_settings(QB_REFRESH_TOKEN="RT-2"))
    assert result.exit_code == EXIT_OK and backend.refreshes == 1


@pytest.mark.parametrize(("answer", "says"), [
    (httpx.Response(400, json={"error": "invalid_grant"}), "QuickBooks rejected the refresh token"),
    (httpx.Response(401, json={"error": "invalid_client"}), "QB_CLIENT_ID / QB_CLIENT_SECRET were rejected"),
])
async def test_a_rejected_quickbooks_sign_in_stops_the_run(backend: FakeBackend, run_file: RunFile, env_file: Path,
                                                          answer: httpx.Response, says: str) -> None:
    two_shipments(backend)
    backend.token_answer = answer
    result, _ = await run_file(ROWS)
    assert result.exit_code == EXIT_CONFIG and backend.writes == []
    assert result.message.startswith("QuickBooks sign-in failed: ") and says in result.message
    assert f"Check QB_CLIENT_ID / QB_CLIENT_SECRET / QB_REALM_ID / QB_REFRESH_TOKEN in {env_file}" in result.message
    assert backend.queries == []


async def test_a_rejected_vship_login_stops_the_run(backend: FakeBackend, run_file: RunFile, env_file: Path) -> None:
    two_shipments(backend)
    backend.login_answer = httpx.Response(401, json={"message": "Invalid credentials"})
    result, _ = await run_file(ROWS)
    assert result.exit_code == EXIT_CONFIG and backend.writes == [] and backend.queries == []
    assert result.message.startswith("VShip sign-in failed: VShip login failed (HTTP 401)")
    assert f"Check VSHIP_USER_NAME / VSHIP_PASSWORD in {env_file}" in result.message
    assert "test-vship-password" not in result.message


async def test_no_network_at_sign_in(backend: FakeBackend, run_file: RunFile) -> None:
    two_shipments(backend)
    backend.router.post("https://oauth.platform.intuit.com/oauth2/v1/tokens/bearer").mock(
        side_effect=httpx.ConnectError("no route"))
    result, _ = await run_file(ROWS)
    assert result.exit_code == EXIT_CONFIG
    assert "QuickBooks could not be reached: check the network connection" in result.message


async def test_vship_unreachable_at_sign_in_is_called_a_network_problem(backend: FakeBackend,
                                                                      run_file: RunFile) -> None:
    two_shipments(backend)
    backend.router.post(f"{VSHIP_BASE}/Auth/login").mock(side_effect=httpx.ConnectError("no route"))
    result, _ = await run_file(ROWS)
    assert result.exit_code == EXIT_CONFIG and backend.writes == []
    assert result.message.startswith("VShip sign-in failed: VShip login failed: network error")
    assert "VShip could not be reached: check the network connection" in result.message
    assert "VSHIP_PASSWORD" not in result.message


async def test_a_service_that_is_down_at_sign_in_is_not_blamed_on_the_password(backend: FakeBackend,
                                                                              run_file: RunFile) -> None:
    two_shipments(backend)
    backend.login_answer = httpx.Response(502, text="Bad Gateway")
    result, _ = await run_file(ROWS)
    assert result.exit_code == EXIT_CONFIG
    assert result.message.endswith("VShip answered HTTP 502: try again later.")


async def test_settings_without_a_service_stop_the_run(backend: FakeBackend, run_file: RunFile,
                                                      make_settings: Callable[..., Settings]) -> None:
    two_shipments(backend)
    result, _ = await run_file(ROWS, use=make_settings(VSHIP_PASSWORD=None))
    assert result.exit_code == EXIT_CONFIG and backend.requests == []
    assert result.message.startswith("Missing required settings: vship needs VSHIP_PASSWORD")


async def test_missing_quickbooks_refresh_token(backend: FakeBackend, run_file: RunFile,
                                               make_settings: Callable[..., Settings]) -> None:
    two_shipments(backend)
    result, _ = await run_file(ROWS, use=make_settings(QB_REFRESH_TOKEN=None))
    assert result.exit_code == EXIT_CONFIG and "No QuickBooks refresh token" in result.message
    assert backend.requests == []


async def test_a_crashed_eta_run_s_email_template_file_is_only_warned_about(
        backend: FakeBackend, run_file: RunFile, state_dir: Path, caplog: pytest.LogCaptureFixture) -> None:
    """The eta tool would now rewrite the QuickBooks e-mail preferences; this program must not."""
    two_shipments(backend)
    recovery = state_dir / "qbo_email_template_recovery.json"
    recovery.write_text(json.dumps({"realm_id": "1234567890", "original_subject": "Invoice [Invoice No.]",
                                    "swapped_subject": "ETA 11/04"}), encoding="utf-8")
    before = recovery.read_bytes()
    with caplog.at_level(logging.WARNING, logger="eta"):
        result, _ = await run_file(ROWS)
    assert result.exit_code == EXIT_OK
    assert "never changes e-mail settings" in caplog.text and "eta probe qbo --restore-template" in caplog.text
    assert recovery.read_bytes() == before
    assert backend.unexpected == [] and not any("preferences" in str(r.url) for r in backend.requests)


async def test_an_output_folder_that_cannot_be_used_stops_before_any_request(
        backend: FakeBackend, run_file: RunFile, make_settings: Callable[..., Settings], tmp_path: Path) -> None:
    two_shipments(backend)
    blocker = tmp_path / "a-file"
    blocker.write_text("x")
    result, _ = await run_file(ROWS, use=make_settings(ETA_OUTPUT_DIR=str(blocker / "out")))
    assert result.exit_code == EXIT_CONFIG and backend.requests == []
    assert "output folder" in result.message and "ETA_OUTPUT_DIR" in result.message


# ════════════════════════════════════════════════════════════════════════════════════════════════
# Ctrl+C
# ════════════════════════════════════════════════════════════════════════════════════════════════
async def test_ctrl_c_before_the_prompt_changes_nothing(backend: FakeBackend, run_file: RunFile) -> None:
    two_shipments(backend)
    waiting = asyncio.Event()

    async def hang(_request: httpx.Request) -> httpx.Response:
        waiting.set()
        await asyncio.Event().wait()
        raise AssertionError("unreachable")

    backend.search_answers = [hang, hang]
    task = asyncio.ensure_future(run_file(ROWS))
    await waiting.wait()
    task.cancel()                                                   # what asyncio.run() does on Ctrl+C
    with pytest.raises(asyncio.CancelledError):
        await task
    assert backend.writes == []


async def test_ctrl_c_at_the_prompt_changes_nothing_and_the_report_says_so(
        backend: FakeBackend, run_file: RunFile, output_dir: Path) -> None:
    import threading

    from auto_eta_update._vendor.eta_automations.prompt import pending_reader

    two_shipments(backend)
    asked, answered = threading.Event(), threading.Event()

    def thinking(_prompt: str) -> str:
        asked.set()
        answered.wait(30)                                           # the user has not typed anything yet
        return "y"

    task = asyncio.ensure_future(run_file(ROWS, yes=False, is_tty=lambda: True, input_fn=thinking))
    try:
        while not asked.is_set():
            await asyncio.sleep(0.01)
        task.cancel()                                               # Ctrl+C at the [y/N] prompt
        with pytest.raises(asyncio.CancelledError):
            await task
    finally:
        reader = pending_reader()
        answered.set()                                              # let the prompt's reader thread end
        if reader is not None:
            reader.join(10)
    assert backend.writes == []                                     # a late "y" applies nothing
    (report,) = (output_dir / "reports").glob("eta_update_*.json")
    document = json.loads(report.read_text(encoding="utf-8"))
    assert document["stage"] == "aborted" and document["exit_code"] == EXIT_ABORTED


async def test_ctrl_c_while_writing_finishes_the_write_in_flight_and_reports_the_rest(
        backend: FakeBackend, run_file: RunFile, make_settings: Callable[..., Settings], output_dir: Path) -> None:
    two_shipments(backend)
    in_flight, release = asyncio.Event(), asyncio.Event()

    async def slow(request: httpx.Request) -> httpx.Response:
        in_flight.set()
        await release.wait()
        return backend.apply_update(request)

    backend.update_answers["190613"] = [slow]
    one_at_a_time = make_settings(ETA_MAX_PARALLEL_BOOKINGS="1")
    task = asyncio.ensure_future(run_file(ROWS, use=one_at_a_time))
    await in_flight.wait()
    task.cancel()                                                   # Ctrl+C
    for _ in range(5):
        await asyncio.sleep(0)
    assert not task.done()                                          # it waits for the write that has started
    release.set()
    with pytest.raises(asyncio.CancelledError):
        await task

    assert backend.invoice_eta("EBKG17208602") == "2026-12-25"      # the write in flight was completed ...
    assert [body["Id"] for body in backend.invoice_updates] == ["190613"]
    assert backend.booking_patches == []                            # ... and nothing else was started
    (report,) = (output_dir / "reports").glob("eta_update_*.json")
    document = json.loads(report.read_text(encoding="utf-8"))
    assert document["stage"] == "interrupted" and document["exit_code"] == EXIT_ABORTED
    first, second = document["rows"]
    assert (first["quickbooks"], first["vship"], first["result"]) == ("UPDATED", "INTERRUPTED", INTERRUPTED)
    assert (second["quickbooks"], second["vship"], second["result"]) == ("INTERRUPTED", "INTERRUPTED", INTERRUPTED)
    assert second["message"] == ("QuickBooks: not done: the run was interrupted | "
                                 "VShip: not done: the run was interrupted")


async def test_the_sigint_guard_passes_on_the_first_ctrl_c_and_only_warns_afterwards() -> None:
    import signal

    previous_calls: list[int] = []
    warnings: list[str] = []
    original = signal.getsignal(signal.SIGINT)
    signal.signal(signal.SIGINT, lambda signum, frame: previous_calls.append(signum))
    try:
        task = asyncio.current_task()
        assert task is not None
        guard = updater._SigintGuard(asyncio.get_running_loop(), task, lambda: warnings.append("please wait"))
        guard.install()
        handler = signal.getsignal(signal.SIGINT)
        assert callable(handler)
        handler(signal.SIGINT, None)                                # first Ctrl+C: handed to asyncio.run()'s handler
        handler(signal.SIGINT, None)                                # further ones only repeat the message
        handler(signal.SIGINT, None)
        await asyncio.sleep(0)
        assert previous_calls == [signal.SIGINT] and warnings == ["please wait", "please wait"]
        guard.restore()
        assert signal.getsignal(signal.SIGINT) is not handler
    finally:
        signal.signal(signal.SIGINT, original)


async def test_the_handler_is_back_to_normal_after_a_run(backend: FakeBackend, run_file: RunFile) -> None:
    import signal

    two_shipments(backend)
    before = signal.getsignal(signal.SIGINT)
    await run_file(ROWS)
    assert signal.getsignal(signal.SIGINT) is before


# ════════════════════════════════════════════════════════════════════════════════════════════════
# Report edge cases
# ════════════════════════════════════════════════════════════════════════════════════════════════
async def test_failed_rows_in_the_report(backend: FakeBackend, run_file: RunFile) -> None:
    backend.add_invoice("EBKG17208602")
    result, _ = await run_file("EBKG17208602,ACME,MSC,x,12/25/2026\nNOPE1,B,,,12/26/2026\nNOETA1,C,,,\n"
                               "BAD1,D,,,soon\n")
    rows = {row["invoice_no"]: row for row in report_rows(result)}
    assert (rows["EBKG17208602"]["result"], rows["EBKG17208602"]["quickbooks"], rows["EBKG17208602"]["vship"]) == (
        PARTIAL, "UPDATED", "PROBLEM")
    assert rows["EBKG17208602"]["message"] == "VShip: no VShip booking matches 'EBKG17208602' (candidates: none)"
    assert (rows["NOPE1"]["result"], rows["NOPE1"]["quickbooks"], rows["NOPE1"]["vship"]) == (
        FAILED, "PROBLEM", "NOT ATTEMPTED")
    assert (rows["NOETA1"]["result"], rows["NOETA1"]["quickbooks"], rows["NOETA1"]["message"]) == (
        "SKIPPED", "", "no ETA given")
    assert (rows["BAD1"]["result"], rows["BAD1"]["eta"]) == (FAILED, "soon")
    assert rows["BAD1"]["message"].startswith("ETA: could not read 'soon' as a date")


async def test_a_report_open_in_excel_gets_a_second_file(backend: FakeBackend, run_file: RunFile,
                                                        monkeypatch: pytest.MonkeyPatch) -> None:
    import os

    two_shipments(backend)
    real_replace = os.replace
    calls = {"csv": 0}

    def replace(src: Any, dst: Any) -> None:
        if str(dst).endswith(".csv") and "_final" not in str(dst):
            calls["csv"] += 1
            if calls["csv"] == 2:                                   # the rewrite at the end: Excel holds the file
                raise PermissionError(13, "The process cannot access the file", str(dst))
        real_replace(src, dst)

    monkeypatch.setattr("auto_eta_update.report.os.replace", replace)
    result, _ = await run_file(ROWS)
    assert result.exit_code == EXIT_OK
    assert result.report_csv is not None and result.report_csv.name == f"eta_update_{result.run_id}_final.csv"
    assert report_rows(result)[0]["result"] == OK
    assert not list(result.report_csv.parent.glob(".*.tmp"))


def test_vship_base_url_is_the_eta_tools_default() -> None:
    assert VSHIP_BASE == "https://vship2000-prod-api.azurewebsites.net/api"
