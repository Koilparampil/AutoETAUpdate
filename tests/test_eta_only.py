"""The promise in the name: this program writes the ETA and nothing else.

Checked three ways: (1) every HTTP request of a run that exercises every kind of row is one of eight allowed
kinds, and the two writes carry exactly the expected fields; (2) the program's own source never mentions the
e-mail, comment, preference or invoice-number operations of the copied clients; (3) the QuickBooks client is built
so that its e-mail code cannot be reached.
"""

from __future__ import annotations

import ast
import copy
import json
import re
from pathlib import Path

import httpx
from conftest import RunFile
from fake_services import COMPANY, ETA_DEFINITION_ID, TOKEN_URL, VSHIP_BASE, FakeBackend, fault

import auto_eta_update
from auto_eta_update._vendor.eta_automations.config import Settings
from auto_eta_update._vendor.eta_automations.token_store import TokenStore
from auto_eta_update.updater import EXIT_INCOMPLETE, open_services

ALLOWED = [
    ("POST", re.compile(re.escape(TOKEN_URL) + r"$")),                             # QuickBooks token refresh
    ("GET", re.compile(re.escape(COMPANY) + r"/query\?")),                         # invoice lookup
    ("GET", re.compile(re.escape(COMPANY) + r"/invoice/\d+\?")),                   # re-read (stale / verification)
    ("POST", re.compile(re.escape(COMPANY) + r"/invoice\?")),                      # THE QuickBooks write
    ("POST", re.compile(re.escape(VSHIP_BASE) + r"/Auth/login$")),                 # VShip login
    ("GET", re.compile(re.escape(VSHIP_BASE) + r"/Bookings/searchBooking\?")),     # booking lookup
    ("GET", re.compile(re.escape(VSHIP_BASE) + r"/Bookings/\d+$")),                # booking detail
    ("PATCH", re.compile(re.escape(VSHIP_BASE) + r"/Bookings/\d+$")),              # THE VShip write
]

SOURCE_DIR = Path(auto_eta_update.__file__).parent
OWN_MODULES = sorted(p for p in SOURCE_DIR.glob("*.py"))


def without_eta(fields: list[dict[str, object]]) -> list[dict[str, object]]:
    return [f for f in fields if f.get("DefinitionId") != ETA_DEFINITION_ID
            and any(f.get(k) not in (None, "") for k in ("StringValue", "DateValue", "NumberValue", "BooleanValue"))]


async def test_every_request_of_a_run_is_a_lookup_or_one_of_the_two_eta_writes(
        backend: FakeBackend, run_file: RunFile, state_dir: Path) -> None:
    # a crashed eta run left its e-mail template file behind: the eta tool would now write QuickBooks preferences
    (state_dir / "qbo_email_template_recovery.json").write_text(
        json.dumps({"realm_id": "1234567890", "original_subject": "Invoice [Invoice No.]"}), encoding="utf-8")
    backend.add_invoice("EBKG17208601", eta="2026-12-01", invoice_id="1")              # plain update
    backend.add_booking("EBKG17208601", eta="2026-12-01T00:00:00", booking_id=101)
    backend.add_invoice("EBKG17208602 A", invoice_id="2")                               # notice suffix
    backend.add_booking("EBKG17208602", booking_id=102)
    backend.add_invoice("267546627/$150/RlsR", invoice_id="3", container="MRKU7654321")  # annotated
    backend.add_booking("267546627", booking_id=103)
    backend.add_invoice("NAM1234567", eta="2026-12-25", invoice_id="4")                 # already up to date
    backend.add_booking("NAM1234567", eta="2026-12-25T00:00:00", booking_id=104)
    backend.add_invoice("S312345678", invoice_id="5")                                   # stale once, then fine
    backend.add_booking("S312345678_Copy_1", booking_id=105)                            # inexact VShip match
    backend.add_invoice("EBKG17208606", invoice_id="6")                                 # QuickBooks rejects
    backend.add_booking("EBKG17208606", booking_id=106)
    backend.add_invoice("EBKG17208607", invoice_id="7")                                 # VShip fails
    backend.add_booking("EBKG17208607", booking_id=107)
    backend.add_invoice("HLCU1234567 C", invoice_id="8")                                # no booking number
    backend.add_invoice("EBKG17208609", invoice_id="9")                                 # no VShip booking
    backend.add_invoice("TWIN1", invoice_id="10")                                       # not unique in QuickBooks
    backend.add_invoice("TWIN1", invoice_id="11")
    backend.update_answers["5"] = [httpx.Response(400, json=fault("5010", "Stale Object Error"))]
    backend.update_answers["6"] = [httpx.Response(400, json=fault("6000", "A business validation error"))]
    backend.patch_answers["107"] = [httpx.Response(500, text="down")]
    before = copy.deepcopy(backend.invoices)

    result, _ = await run_file(
        "EBKG17208601,A,MSC,x,12/25/2026\n"
        "EBKG17208602 A,B,MSC,x,12/25/2026 2:30 PM\n"
        '"267546627/$150/RlsR",C,Maersk,x,12/25/2026\n'
        "NAM1234567,D,CMA,x,12/25/2026\n"
        "S312345678,E,Grimaldi,x,12/25/2026\n"
        "EBKG17208606,F,MSC,x,12/25/2026\n"
        "EBKG17208607,G,MSC,x,12/25/2026\n"
        "HLCU1234567 C,H,Hapag,x,12/25/2026\n"
        "EBKG17208609,I,MSC,x,12/25/2026\n"
        "TWIN1,J,,x,12/25/2026\n"
        "NOTTHERE1,K,,x,12/25/2026\n"
        "NOETA1,L,,x,\n"
        "BADDATE1,M,,x,31/12/2026\n")
    assert result.exit_code == EXIT_INCOMPLETE
    assert backend.unexpected == []

    # (1) nothing but the eight allowed kinds of request
    for request in backend.requests:
        assert any(request.method == method and pattern.match(str(request.url)) for method, pattern in ALLOWED), (
            f"unexpected request: {request.method} {request.url}")
    assert {(r.method, r.url.path) for r in backend.writes} <= (
        {("POST", "/v3/company/1234567890/invoice")} | {("PATCH", f"/api/Bookings/{n}") for n in range(101, 108)})

    # (2) the QuickBooks write: only the sparse-update envelope and the custom fields; of those only the ETA differs
    assert len(backend.invoice_updates) >= 7
    for body in backend.invoice_updates:
        assert set(body) == {"Id", "SyncToken", "sparse", "CustomField"} and body["sparse"] is True
        eta_entries = [f for f in body["CustomField"] if f["DefinitionId"] == ETA_DEFINITION_ID]
        assert eta_entries == [{"DefinitionId": ETA_DEFINITION_ID, "Name": "ETA", "Type": "DateType",
                                "DateValue": "2026-12-25"}]
        assert without_eta(body["CustomField"]) == without_eta(before[body["Id"]]["CustomField"])

    # (3) the VShip write: the booking id and the date, nothing else
    assert len(backend.booking_patches) == 6
    for booking_id, body in backend.booking_patches:
        assert set(body) == {"booking_Id", "expected_Arrival_Date"} and body["booking_Id"] == booking_id
        assert body["expected_Arrival_Date"] in ("2026-12-25T00:00:00", "2026-12-25T14:30:00")

    # (4) in QuickBooks nothing but the ETA field and the version counter changed, on any invoice
    for invoice_id, old in before.items():
        new = backend.invoices[invoice_id]
        for key in set(old) | set(new):
            if key not in ("CustomField", "SyncToken"):
                assert new.get(key) == old.get(key), f"invoice {invoice_id}: {key} changed"
        assert without_eta(new["CustomField"]) == without_eta(old["CustomField"])
    # (5) the e-mail template file of the eta tool is untouched
    assert (state_dir / "qbo_email_template_recovery.json").exists()


# ════════════════════════════════════════════════════════════════════════════════════════════════
# The program's own source
# ════════════════════════════════════════════════════════════════════════════════════════════════
FORBIDDEN_NAMES = {
    "send_invoice", "prepare_for_sending", "recover_email_template", "mark_email_sent", "update_preferences",
    "get_preferences", "get_invoice_pdf", "get_invoice_link", "post_comment", "get_internal_comments",
    "build_qbo", "build_emailer", "_post_send", "_post_update",
}


def test_the_program_never_names_an_operation_other_than_the_two_eta_writes() -> None:
    assert len(OWN_MODULES) >= 9
    for path in OWN_MODULES:
        tree = ast.parse(path.read_text(encoding="utf-8"))
        for node in ast.walk(tree):
            name = node.attr if isinstance(node, ast.Attribute) else node.id if isinstance(node, ast.Name) else None
            assert name not in FORBIDDEN_NAMES, f"{path.name}:{node.lineno} uses {name}"       # type: ignore[attr-defined]
            if isinstance(node, ast.alias):
                assert node.name.split(".")[-1] not in FORBIDDEN_NAMES, f"{path.name} imports {node.name}"


def test_update_invoice_is_only_ever_called_with_an_eta() -> None:
    """`update_invoice(inv, eta=..., doc_number=...)` can also rename an invoice: that argument is never passed."""
    calls = []
    for path in OWN_MODULES:
        for node in ast.walk(ast.parse(path.read_text(encoding="utf-8"))):
            if isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute):
                if node.func.attr == "update_invoice":
                    assert len(node.args) == 1 and [k.arg for k in node.keywords] == ["eta"], path.name
                    calls.append(path.name)
                if node.func.attr == "patch_expected_arrival":
                    assert len(node.args) == 2 and node.keywords == [], path.name
                    calls.append(path.name)
    assert calls == ["updater.py", "updater.py"]              # one place for each write, both in updater.py


def test_only_the_updater_talks_to_the_services() -> None:
    """Every other module of the program is free of the copied HTTP clients."""
    for path in OWN_MODULES:
        if path.name in ("updater.py", "model.py"):
            continue
        source = path.read_text(encoding="utf-8")
        assert "qbo.client" not in source and "vship.client" not in source, path.name


# ════════════════════════════════════════════════════════════════════════════════════════════════
# How the clients are built
# ════════════════════════════════════════════════════════════════════════════════════════════════
async def test_the_quickbooks_client_is_built_without_any_way_to_its_email_code(
        backend: FakeBackend, settings: Settings, token_store: TokenStore, state_dir: Path) -> None:
    recovery = state_dir / "qbo_email_template_recovery.json"
    recovery.write_text(json.dumps({"realm_id": "1234567890", "original_subject": "x"}), encoding="utf-8")
    async with open_services(settings, token_store, read_only=False) as services:
        qbo = services.qbo
        assert qbo.state_dir is None and qbo.email_settings is None and qbo.token_store is None
        assert qbo.emailer is None and qbo.read_only is False
        assert services.vship.read_only is False
    assert backend.requests == []                              # closing the clients asked QuickBooks nothing
    assert recovery.exists()


async def test_read_only_clients_refuse_both_writes(backend: FakeBackend, settings: Settings,
                                                    token_store: TokenStore) -> None:
    import datetime

    import pytest

    invoice = backend.add_invoice("EBKG17208602")
    backend.add_booking("EBKG17208602", booking_id=7)
    async with open_services(settings, token_store, read_only=True) as services:
        found = await services.qbo.find_invoices_by_doc_numbers(["EBKG17208602"])
        with pytest.raises(RuntimeError, match="read-only"):
            await services.qbo.update_invoice(found["EBKG17208602"], eta=datetime.date(2026, 12, 25))
        with pytest.raises(RuntimeError, match="read-only"):
            await services.vship.patch_expected_arrival("7", datetime.datetime(2026, 12, 25))
    assert backend.writes == [] and invoice["SyncToken"] == "0"
