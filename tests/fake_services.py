"""A small stateful stand-in for QuickBooks Online and VShipCRM, behind respx.

The tests drive the REAL copied clients (QboClient, QboAuth, VShipClient) against it, so they can assert on the
exact HTTP requests the program makes. Every request to either service is answered here; one that the program
has no business making (an e-mail send, a preferences write, a VShip comment) is recorded and answered with
HTTP 500, and `unexpected` lists it.
"""

from __future__ import annotations

import json
import re
from collections.abc import Awaitable, Callable
from typing import Any
from urllib.parse import parse_qs

import httpx
import respx

QBO_BASE = "https://quickbooks.api.intuit.com"
REALM = "1234567890"
COMPANY = f"{QBO_BASE}/v3/company/{REALM}"
TOKEN_URL = "https://oauth.platform.intuit.com/oauth2/v1/tokens/bearer"
VSHIP_BASE = "https://vship2000-prod-api.azurewebsites.net/api"
ETA_DEFINITION_ID = "1000000003"

Answer = httpx.Response | Exception | Callable[[httpx.Request], Awaitable[httpx.Response]]

_QUOTED = re.compile(r"'((?:\\'|[^'])*)'")


def fault(code: str, message: str, detail: str = "") -> dict[str, Any]:
    return {"Fault": {"Error": [{"Message": message, "Detail": detail or message, "code": code, "element": ""}],
                      "type": "ValidationFault"}, "time": "2026-12-14T10:00:00.000-08:00"}


class FakeBackend:
    def __init__(self) -> None:
        self.router = respx.MockRouter(assert_all_called=False, assert_all_mocked=True)
        self.invoices: dict[str, dict[str, Any]] = {}
        self.bookings: dict[str, dict[str, Any]] = {}
        self.requests: list[httpx.Request] = []
        self.unexpected: list[httpx.Request] = []
        self.refreshes = 0
        self.logins = 0
        self.next_refresh_token: str | None = None      # returned once by the next refresh (rotation)
        self.token_answer: httpx.Response | None = None  # e.g. invalid_grant
        self.login_answer: httpx.Response | None = None
        self.ignore_eta_writes = False                  # QuickBooks answers 200 but does not store the ETA
        self.eta_key_in_get = "expected_Arrival_Date"   # name of the ETA value in GET /Bookings/{id}
        # queued answers, used before the normal behaviour
        self.query_answers: list[Answer] = []
        self.update_answers: dict[str, list[Answer]] = {}      # by invoice Id
        self.search_answers: list[Answer] = []
        self.booking_answers: dict[str, list[Answer]] = {}     # GET, by booking id
        self.patch_answers: dict[str, list[Answer]] = {}       # by booking id
        self._next_invoice = 190600
        self._next_booking = 72890
        self._routes()

    # ── data ──
    def add_invoice(self, doc_number: str, *, eta: str | None = None, invoice_id: str | None = None,
                    customer: str = "ACME IMPORTS", eta_field: bool = True, eta_type: str = "DateType",
                    container: str | None = "MSCU1234567") -> dict[str, Any]:
        """An invoice with a `Container No.` text field and (unless eta_field=False) the ETA custom field;
        `eta` is its current value (`YYYY-MM-DD` for a DateType field)."""
        if invoice_id is None:
            self._next_invoice += 1
            invoice_id = str(self._next_invoice)
        fields: list[dict[str, Any]] = []
        if container is not None:
            fields.append({"DefinitionId": "1", "Name": "Container No.", "Type": "StringType",
                           "StringValue": container})
        if eta_field:
            entry: dict[str, Any] = {"DefinitionId": ETA_DEFINITION_ID, "Name": "ETA", "Type": eta_type}
            if eta is not None:
                entry["DateValue" if eta_type == "DateType" else "StringValue"] = eta
            fields.append(entry)
        raw: dict[str, Any] = {
            "Id": invoice_id, "SyncToken": "0", "DocNumber": doc_number, "TotalAmt": 2450.0, "Balance": 2450.0,
            "CustomerRef": {"value": "58", "name": customer}, "BillEmail": {"Address": "ap@example.com"},
            "EmailStatus": "NeedToSend", "CustomField": fields,
        }
        self.invoices[invoice_id] = raw
        return raw

    def add_booking(self, booking_no: str, *, eta: str | None = None, booking_id: int | None = None,
                    customer: str = "ACME IMPORTS") -> dict[str, Any]:
        if booking_id is None:
            self._next_booking += 1
            booking_id = self._next_booking
        raw: dict[str, Any] = {"bookingId": booking_id, "bookingNo": booking_no, "customerName": customer,
                               "expected_Arrival_Date": eta}
        self.bookings[str(booking_id)] = raw
        return raw

    def invoice(self, doc_number: str) -> dict[str, Any]:
        return next(raw for raw in self.invoices.values() if raw["DocNumber"] == doc_number)

    def invoice_eta(self, doc_number: str) -> Any:
        for entry in self.invoice(doc_number)["CustomField"]:
            if entry["DefinitionId"] == ETA_DEFINITION_ID:
                return entry.get("DateValue", entry.get("StringValue"))
        return None

    def booking(self, booking_no: str) -> dict[str, Any]:
        return next(raw for raw in self.bookings.values() if raw["bookingNo"] == booking_no)

    # ── what the program did ──
    def _select(self, method: str, prefix: str) -> list[httpx.Request]:
        return [r for r in self.requests if r.method == method and str(r.url).startswith(prefix)]

    @property
    def writes(self) -> list[httpx.Request]:
        """Every request that is not a GET, the token refresh or the VShip login."""
        skip = (TOKEN_URL, f"{VSHIP_BASE}/Auth/login")
        return [r for r in self.requests if r.method != "GET" and not str(r.url).startswith(skip)]

    @property
    def invoice_updates(self) -> list[dict[str, Any]]:
        return [json.loads(r.content) for r in self._select("POST", f"{COMPANY}/invoice?")]

    @property
    def booking_patches(self) -> list[tuple[str, dict[str, Any]]]:
        return [(r.url.path.rsplit("/", 1)[-1], json.loads(r.content))
                for r in self._select("PATCH", f"{VSHIP_BASE}/Bookings/")]

    @property
    def searches(self) -> list[str]:
        return [r.url.params["searchText"] for r in self._select("GET", f"{VSHIP_BASE}/Bookings/searchBooking")]

    @property
    def queries(self) -> list[str]:
        return [r.url.params["query"] for r in self._select("GET", f"{COMPANY}/query")]

    # ── routes ──
    def _routes(self) -> None:
        r = self.router
        r.post(TOKEN_URL).mock(side_effect=self._token)
        r.get(f"{COMPANY}/query").mock(side_effect=self._query)
        r.get(url__regex=rf"^{re.escape(COMPANY)}/invoice/(?P<invoice_id>[^/?]+)(\?.*)?$").mock(
            side_effect=self._get_invoice)
        r.post(url__regex=rf"^{re.escape(COMPANY)}/invoice(\?.*)?$").mock(side_effect=self._update_invoice)
        r.post(f"{VSHIP_BASE}/Auth/login").mock(side_effect=self._login)
        r.get(f"{VSHIP_BASE}/Bookings/searchBooking").mock(side_effect=self._search)
        r.get(url__regex=rf"^{re.escape(VSHIP_BASE)}/Bookings/(?P<booking_id>[^/?]+)$").mock(
            side_effect=self._get_booking)
        r.patch(url__regex=rf"^{re.escape(VSHIP_BASE)}/Bookings/(?P<booking_id>[^/?]+)$").mock(
            side_effect=self._patch_booking)
        # anything else on these hosts must never be requested
        r.route(url__regex=rf"^({re.escape(QBO_BASE)}|{re.escape(VSHIP_BASE)}|https://oauth\.platform\.intuit\.com)"
                ).mock(side_effect=self._unexpected)

    async def _queued(self, queue: list[Answer] | None, request: httpx.Request) -> httpx.Response | None:
        if not queue:
            return None
        answer = queue.pop(0)
        if isinstance(answer, Exception):
            raise answer
        if isinstance(answer, httpx.Response):
            return answer
        return await answer(request)

    async def _unexpected(self, request: httpx.Request) -> httpx.Response:
        self.requests.append(request)
        self.unexpected.append(request)
        return httpx.Response(500, json={"error": "the program must never request this"})

    async def _token(self, request: httpx.Request) -> httpx.Response:
        self.requests.append(request)
        self.refreshes += 1
        if self.token_answer is not None:
            return self.token_answer
        sent = parse_qs(request.content.decode())["refresh_token"][0]
        new = self.next_refresh_token or sent
        self.next_refresh_token = None
        return httpx.Response(200, json={"token_type": "bearer", "access_token": f"AT-{self.refreshes}",
                                         "expires_in": 3600, "refresh_token": new,
                                         "x_refresh_token_expires_in": 8726400})

    async def _query(self, request: httpx.Request) -> httpx.Response:
        self.requests.append(request)
        if (queued := await self._queued(self.query_answers, request)) is not None:
            return queued
        wanted = {m.replace("\\'", "'").casefold() for m in _QUOTED.findall(request.url.params["query"])}
        found = [raw for raw in self.invoices.values() if raw["DocNumber"].casefold() in wanted]
        body: dict[str, Any] = {"QueryResponse": {}, "time": "2026-12-14T10:00:00.000-08:00"}
        if found:
            body["QueryResponse"] = {"Invoice": found, "startPosition": 1, "maxResults": len(found)}
        return httpx.Response(200, json=json.loads(json.dumps(body)))

    async def _get_invoice(self, request: httpx.Request, invoice_id: str) -> httpx.Response:
        self.requests.append(request)
        raw = self.invoices.get(invoice_id)
        if raw is None:
            return httpx.Response(400, json=fault("610", "Object Not Found"))
        return httpx.Response(200, json={"Invoice": json.loads(json.dumps(raw))})

    async def _update_invoice(self, request: httpx.Request) -> httpx.Response:
        self.requests.append(request)
        body = json.loads(request.content)
        invoice_id = str(body.get("Id"))
        if (queued := await self._queued(self.update_answers.get(invoice_id), request)) is not None:
            return queued
        return self.apply_update(request)

    def apply_update(self, request: httpx.Request) -> httpx.Response:
        """What QuickBooks does with an invoice update (a queued answer may delegate to it after a delay)."""
        body = json.loads(request.content)
        invoice_id = str(body.get("Id"))
        raw = self.invoices.get(invoice_id)
        if raw is None:
            return httpx.Response(400, json=fault("610", "Object Not Found"))
        if str(body.get("SyncToken")) != raw["SyncToken"]:
            return httpx.Response(400, json=fault("5010", "Stale Object Error"))
        if "DocNumber" in body:
            raw["DocNumber"] = body["DocNumber"]
        if "CustomField" in body and not self.ignore_eta_writes:
            raw["CustomField"] = body["CustomField"]          # arrays are replaced wholesale
        raw["SyncToken"] = str(int(raw["SyncToken"]) + 1)
        return httpx.Response(200, json={"Invoice": json.loads(json.dumps(raw))})

    async def _login(self, request: httpx.Request) -> httpx.Response:
        self.requests.append(request)
        self.logins += 1
        if self.login_answer is not None:
            return self.login_answer
        return httpx.Response(200, json={"value": {"token": f"vship-token-{self.logins}"}, "isSuccess": True})

    async def _search(self, request: httpx.Request) -> httpx.Response:
        self.requests.append(request)
        if (queued := await self._queued(self.search_answers, request)) is not None:
            return queued
        text = request.url.params["searchText"].casefold()
        data = [{k: v for k, v in raw.items() if k != "expected_Arrival_Date"}
                for raw in self.bookings.values() if text in str(raw["bookingNo"]).casefold()]
        return httpx.Response(200, json={"value": {"data": data, "totalCount": len(data)}})

    async def _get_booking(self, request: httpx.Request, booking_id: str) -> httpx.Response:
        self.requests.append(request)
        if (queued := await self._queued(self.booking_answers.get(booking_id), request)) is not None:
            return queued
        raw = self.bookings.get(booking_id)
        if raw is None:
            return httpx.Response(404, json={"message": "Booking not found"})
        value = {k: v for k, v in raw.items() if k != "expected_Arrival_Date"}
        if self.eta_key_in_get:
            value[self.eta_key_in_get] = raw["expected_Arrival_Date"]
        return httpx.Response(200, json={"value": value})

    async def _patch_booking(self, request: httpx.Request, booking_id: str) -> httpx.Response:
        self.requests.append(request)
        if (queued := await self._queued(self.patch_answers.get(booking_id), request)) is not None:
            return queued
        return self.apply_patch(request, booking_id)

    def apply_patch(self, request: httpx.Request, booking_id: str) -> httpx.Response:
        raw = self.bookings.get(booking_id)
        if raw is None:
            return httpx.Response(404, json={"message": "Booking not found"})
        body = json.loads(request.content)
        raw["expected_Arrival_Date"] = body["expected_Arrival_Date"]
        return httpx.Response(204)
