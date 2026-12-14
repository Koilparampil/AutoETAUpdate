"""Plan -> confirm -> apply: one run of AutoETAUpdate.

    preflight   run lock (the same one the eta tool takes), the one-.env check, sign-in to QuickBooks and VShip
    plan        read-only: one batched QuickBooks lookup of every invoice number, then the VShip bookings
    review      the plan report is written and shown; --dry-run stops here; otherwise [y/N]
    apply       QuickBooks: update_invoice(invoice, eta=...)      VShip: patch_expected_arrival(booking, eta)
    report      the result per row, on the console and in reports/eta_update_<run_id>.csv / .json

The ONLY things this module ever asks the copied clients to write are those two calls. It never passes a
DocNumber, never posts a VShip comment, never sends an e-mail and never touches QuickBooks preferences; the
QuickBooks client is built without a state folder and without e-mail settings, so its e-mail code cannot even be
reached (see `open_services`).

Rules that decide what is touched:

- QuickBooks is looked up with the invoice number exactly as written (the client also accepts a single match that
  differs only in upper/lower case). Not found or not unique -> the row is reported and NOTHING is written for it,
  VShip included: the invoice is what proves the row names a real shipment.
- VShip gets the booking number contained in the invoice number (`booking.py`), and only a VShip booking that
  carries that very number is accepted (`booking.is_same_booking`). Rows that share one booking are written
  once; rows that share one booking but disagree on the ETA are not written to VShip at all.
- An ETA more than two years from today is a typing mistake in the year and is not applied.
- A system that already holds the ETA is left alone, so running the same file twice changes nothing the second
  time.
- QuickBooks and VShip are independent: when one of them fails, the other is still updated and the row is
  reported as PARTIAL.
"""

from __future__ import annotations

import asyncio
import contextlib
import logging
import re
import signal
import sys
from collections.abc import AsyncIterator, Awaitable, Callable, Collection, Mapping, Sequence
from contextlib import AsyncExitStack, asynccontextmanager
from dataclasses import dataclass, field, replace
from datetime import datetime
from functools import partial
from pathlib import Path
from types import FrameType
from typing import Any, TextIO

import httpx

from . import __version__
from ._vendor.eta_automations.clock import Clock, SystemClock
from ._vendor.eta_automations.config import Settings, require
from ._vendor.eta_automations.errors import AuthError, ConfigError, RunLockedError, ServiceError
from ._vendor.eta_automations.prompt import read_line
from ._vendor.eta_automations.qbo.auth import QboAuth
from ._vendor.eta_automations.qbo.client import (
    CANNOT_DETERMINE_ETA_FIELD,
    VALUE_KEYS,
    InvoiceSnapshot,
    QboClient,
    ambiguous_invoice_error,
)
from ._vendor.eta_automations.qbo.email import RECOVERY_FILE_NAME
from ._vendor.eta_automations.run_lock import run_lock
from ._vendor.eta_automations.token_store import TokenStore
from ._vendor.eta_automations.vship.client import VShipClient, build_vship
from ._vendor.eta_automations.vship.logic import best_match, match_rank
from .booking import BookingNumber, booking_number, is_same_booking
from .csv_input import InputFile
from .dates import ParsedEta
from .envfile import check_shared_sign_in
from .model import RowPlan, Step, VShipTarget, needs_attention
from .report import counts, final_lines, plan_lines, write_report

__all__ = [
    "EXIT_ABORTED",
    "EXIT_CONFIG",
    "EXIT_CRASH",
    "EXIT_INCOMPLETE",
    "EXIT_OK",
    "RunResult",
    "Services",
    "current_vship_eta",
    "open_services",
    "run",
]

log = logging.getLogger("eta.update")

EXIT_OK = 0            # everything in the file was applied or was already up to date (also: dry run, nothing to do)
EXIT_CRASH = 1         # unexpected error
EXIT_CONFIG = 2        # settings, sign-in, run lock or input file
EXIT_ABORTED = 3       # declined at the prompt, not interactive without --yes, Ctrl+C
EXIT_INCOMPLETE = 5    # finished, but at least one row could not be fully applied (4 is the eta tool's e-mail code)

_YES = frozenset({"y", "yes"})
_CREDENTIAL_STATUSES = frozenset({400, 401, 403})
# A failed request with one of these answers was refused before anything was changed.
_REFUSED_STATUSES = frozenset({400, 401, 403, 404, 429, 503})
_NEVER_SENT = (httpx.ConnectError, httpx.ConnectTimeout, httpx.PoolTimeout)
_SUFFIX_VARIANTS = ("{0}", "{0} A", "{0}A", "{0} AA", "{0}AA")      # the eta tool's notice suffixes
_VSHIP_ETA_KEY = "expectedarrivaldate"
_VSHIP_DATETIME = re.compile(r"^\s*(\d{4})-(\d{2})-(\d{2})(?:[T ](\d{2}):(\d{2})(?::(\d{2}))?)?")
_CANDIDATES_SHOWN = 5
_MAX_DAYS_AWAY = 730           # an ETA further from today than this is a wrong year, not an ETA
_PAST_WARNING_DAYS = 120       # worth a second look: a shipment that arrived long ago ...
_FUTURE_WARNING_DAYS = 365     # ... or one that is a year out
_UNKNOWN = "(unknown)"
_EMPTY = "(empty)"
_RETRY_NOTE = " - it may or may not have been saved; run the same file again to check"
_NOT_EITHER = "not updated either"       # VShip is never touched for an invoice QuickBooks could not pin down


# ════════════════════════════════════════════════════════════════════════════════════════════════
# Services
# ════════════════════════════════════════════════════════════════════════════════════════════════
@dataclass(slots=True)
class Services:
    qbo: QboClient
    vship: VShipClient


async def _close_quietly(name: str, closer: Callable[[], Awaitable[None]]) -> None:
    try:
        await closer()
    except Exception as exc:  # noqa: BLE001 - cleanup must go on
        log.warning("Closing the %s failed: %s", name, exc)


@asynccontextmanager
async def open_services(settings: Settings, token_store: TokenStore, *, read_only: bool) -> AsyncIterator[Services]:
    """The QuickBooks and VShip clients of the eta tool, closed on exit.

    QboClient is built directly, NOT through build_qbo(): without a state folder its aclose() cannot restore the
    invoice e-mail template (a QuickBooks Preferences write the eta tool does after a crashed e-mail run), and
    without e-mail settings and a token store no e-mail strategy can be created. `read_only=True` (dry run) makes
    both clients refuse every write."""
    if settings.qbo is None:
        raise ConfigError("QuickBooks is not configured")
    async with AsyncExitStack() as stack:
        qbo = QboClient(settings.qbo, QboAuth(settings.qbo, token_store), token_store=None, state_dir=None,
                        email_settings=None, read_only=read_only)
        stack.push_async_callback(_close_quietly, "QuickBooks client", qbo.aclose)
        vship = build_vship(settings, token_store, read_only=read_only)
        stack.push_async_callback(_close_quietly, "VShip client", vship.aclose)
        yield Services(qbo=qbo, vship=vship)


# ════════════════════════════════════════════════════════════════════════════════════════════════
# Small helpers
# ════════════════════════════════════════════════════════════════════════════════════════════════
def current_vship_eta(booking: Mapping[str, Any]) -> datetime | None:
    """The booking's expected arrival date as VShip returns it, or None when it cannot be read.

    The PATCH field `expected_Arrival_Date` is what the eta tool has always written; the name of the same value in
    the GET answer is not documented, so any key spelled like it (ignoring case and underscores) is accepted. The
    text is read as written (`2026-11-10T00:00:00`); .NET's "no date" value (year 1) counts as empty."""
    for key, value in booking.items():
        if isinstance(key, str) and key.replace("_", "").lower() == _VSHIP_ETA_KEY and isinstance(value, str):
            match = _VSHIP_DATETIME.match(value)
            if match is None:
                return None
            year, month, day, hour, minute, second = (int(g) if g else 0 for g in match.groups())
            if year < 1900:
                return None
            try:
                return datetime(year, month, day, hour, minute, second)
            except ValueError:
                return None
    return None


def _show(value: datetime) -> str:
    return value.strftime("%Y-%m-%d") if value.time() == datetime.min.time() else value.strftime("%Y-%m-%d %H:%M")


def _same_eta(current: datetime, eta: ParsedEta) -> bool:
    """A date-only ETA matches any time on that day (a more precise time already in VShip is kept)."""
    return current == eta.value if eta.has_time else current.date() == eta.date


def _may_have_been_saved(exc: BaseException) -> bool:
    """True when a failed write may still have reached the server (timeout after sending, 5xx, an unexpected
    answer). False when it was refused or never sent."""
    current: BaseException | None = exc
    seen: set[int] = set()
    while current is not None and id(current) not in seen:
        seen.add(id(current))
        if isinstance(current, AuthError):
            return False
        if isinstance(current, ServiceError) and current.status is not None:
            return current.status not in _REFUSED_STATUSES
        if isinstance(current, _NEVER_SENT):
            return False
        if isinstance(current, httpx.RequestError):
            return True
        current = current.__cause__
    return False


def _one_line(text: str, limit: int = 400) -> str:
    flat = " ".join(str(text).split())
    return flat if len(flat) <= limit else flat[: limit - 1] + "…"


def _default_is_tty() -> bool:
    stream = sys.stdin
    try:
        return bool(stream is not None and stream.isatty())
    except (AttributeError, ValueError, OSError):
        return False


async def _finish_shielded(task: asyncio.Future[Any]) -> None:
    """Wait for `task` although this task is being cancelled: a write that has started always finishes."""
    while not task.done():
        with contextlib.suppress(asyncio.CancelledError):
            await asyncio.shield(task)


class _SigintGuard:
    """Ctrl+C while changes are being written (the eta tool's guard, pipeline._SigintGuard, in short).

    asyncio.run() answers the first Ctrl+C by cancelling the run and turns any later one into KeyboardInterrupt,
    which would also cancel the writes this run is still waiting for. From the start of the apply phase this
    handler takes over: the first Ctrl+C is passed on (the run stops as described in `_apply`), every further one
    only repeats the "please wait" message. Uses only signal.signal and call_soon_threadsafe, which work the same
    on Windows and POSIX; outside the main thread nothing is installed."""

    def __init__(self, loop: asyncio.AbstractEventLoop, task: asyncio.Task[Any], warn: Callable[[], None]) -> None:
        self._loop = loop
        self._task = task
        self._warn = warn
        self._previous: Callable[[int, FrameType | None], Any] | None = None
        self._passed_on = False

    def install(self) -> None:
        try:
            previous = signal.getsignal(signal.SIGINT)
            if not callable(previous):
                return
            self._previous = previous
            signal.signal(signal.SIGINT, self._handle)
        except (ValueError, OSError, RuntimeError):
            self._previous = None

    def _handle(self, signum: int, frame: FrameType | None) -> None:
        previous = self._previous
        if previous is not None and not self._passed_on and not self._task.cancelling():
            self._passed_on = True
            previous(signum, frame)
            return
        with contextlib.suppress(RuntimeError):
            self._loop.call_soon_threadsafe(self._warn)

    def restore(self) -> None:
        previous = self._previous
        if previous is None:
            return
        with contextlib.suppress(ValueError, OSError, RuntimeError, TypeError):
            if signal.getsignal(signal.SIGINT) == self._handle:
                signal.signal(signal.SIGINT, previous)
        self._previous = None


# ════════════════════════════════════════════════════════════════════════════════════════════════
# Result
# ════════════════════════════════════════════════════════════════════════════════════════════════
@dataclass(slots=True)
class RunResult:
    run_id: str
    exit_code: int = EXIT_OK
    dry_run: bool = False
    message: str = ""                         # why the run stopped early (exit 2 / 3), else ""
    plans: list[RowPlan] = field(default_factory=list)
    report_csv: Path | None = None
    report_json: Path | None = None
    log_file: Path | None = None


# ════════════════════════════════════════════════════════════════════════════════════════════════
# One run
# ════════════════════════════════════════════════════════════════════════════════════════════════
class _Run:
    def __init__(self, settings: Settings, input_file: InputFile, *, dry_run: bool, assume_yes: bool,
                 only: Collection[str] | None, limit: int | None, allow_env_mismatch: bool, clock: Clock,
                 input_fn: Callable[[str], str], is_tty: Callable[[], bool], out: TextIO | None,
                 log_file: Path | None) -> None:
        self.settings = settings
        self.input = input_file
        self.dry_run = dry_run
        self.assume_yes = assume_yes
        self.only = only
        self.limit = limit
        self.allow_env_mismatch = allow_env_mismatch
        self.input_fn = input_fn
        self.is_tty = is_tty
        self.out = out
        self.started = clock.now()
        self.run_id = self.started.strftime("%Y%m%d_%H%M%S")
        self.stage = "plan"
        self.plans: list[RowPlan] = []
        self.targets: list[VShipTarget] = []
        self.result = RunResult(run_id=self.run_id, dry_run=dry_run, log_file=log_file)
        self._services: Services | None = None
        self._sigint_guard: _SigintGuard | None = None
        self._console_best_effort = False
        self._console_failed = False

    # ── shortcuts ──
    @property
    def qbo(self) -> QboClient:
        assert self._services is not None
        return self._services.qbo

    @property
    def vship(self) -> VShipClient:
        assert self._services is not None
        return self._services.vship

    def _print(self, text: str = "") -> None:
        """One console line, also in the log file. Once changes are being written a console that fails (a closed
        pipe, a full disk) no longer stops the run; before that it does, while nothing has been changed."""
        log.debug("%s", text)
        try:
            print(text, file=self.out if self.out is not None else sys.stdout, flush=True)
        except (OSError, ValueError) as exc:
            if not self._console_best_effort:
                raise
            if not self._console_failed:
                self._console_failed = True
                log.warning("Console output failed (%s: %s); the run goes on - see the report and the log file.",
                            type(exc).__name__, exc)

    def _stop(self, code: int, message: str) -> RunResult:
        """Early end (exit 2 / 3): nothing was changed."""
        if code == EXIT_CONFIG:
            log.error("%s", message)
        else:
            self._print(message)
        self.result.exit_code = code
        self.result.message = message
        self.result.plans = self.plans
        return self.result

    # ════════════════════════════════════════════════════════════════════════════════════════════
    # Preflight
    # ════════════════════════════════════════════════════════════════════════════════════════════
    async def execute(self) -> RunResult:
        try:
            return await self._preflight()
        finally:
            if self._sigint_guard is not None:
                self._sigint_guard.restore()

    async def _preflight(self) -> RunResult:
        run = self.settings.run
        try:
            require(self.settings, "qbo", "vship")
        except ConfigError as exc:
            return self._stop(EXIT_CONFIG, str(exc))
        try:
            for directory in (run.output_dir, run.output_dir / "reports"):
                directory.mkdir(parents=True, exist_ok=True)
        except OSError as exc:
            return self._stop(EXIT_CONFIG, (
                f"The output folder {run.output_dir} cannot be used ({type(exc).__name__}: {exc}). "
                "Check ETA_OUTPUT_DIR in .env."))
        self._select()
        if not self.plans:
            if self.input.rows:
                self._print(f"No row of {self.input.path.name} matches --only / --limit - nothing to do.")
            else:
                self._print(f"{self.input.path.name} has no data rows - nothing to do.")
            return self.result
        if not any(plan.row.actionable for plan in self.plans):
            # Nothing can be applied: no sign-in, no lock - just say why.
            return self._finish(apply_ran=False)
        with contextlib.ExitStack() as locks:
            try:
                run.state_dir.mkdir(parents=True, exist_ok=True, mode=0o700)
                # The eta tool's own lock: the two programs share the QuickBooks sign-in and must never run
                # together (two token refreshes at the same time can invalidate the sign-in). Also held in a dry
                # run, which still signs in.
                locks.enter_context(run_lock(run.state_dir))
            except RunLockedError as exc:
                return self._stop(EXIT_CONFIG, (
                    f"{exc}\nAutoETAUpdate and the eta tool share one QuickBooks sign-in and never run at the "
                    "same time. Let the other run finish (or answer its prompt), then start again."))
            except OSError as exc:
                return self._stop(EXIT_CONFIG, (
                    f"The state folder {run.state_dir} cannot be used ({type(exc).__name__}: {exc}). "
                    "Check ETA_STATE_DIR in .env."))
            return await self._locked()
        raise AssertionError("unreachable")  # pragma: no cover

    def _select(self) -> None:
        rows = list(self.input.rows)
        total = len(rows)
        if self.only is not None:
            wanted = {text.strip().casefold() for text in self.only if text and text.strip()}
            rows = [row for row in rows
                    if row.invoice_no.casefold() in wanted
                    or (booking_number(row.invoice_no).value or "").casefold() in wanted]
        if self.limit is not None:
            rows = rows[: max(0, self.limit)]
        if len(rows) != total:
            log.info("Processing %d of %d row(s) (--only / --limit).", len(rows), total)
        self.plans = [RowPlan(row=row) for row in rows]
        today = self.started.date()
        for plan in self.plans:
            eta = plan.row.eta
            if eta is None or not plan.row.actionable:
                continue
            days = (eta.date - today).days
            if abs(days) > _MAX_DAYS_AWAY:
                plan.row = replace(plan.row, problem=(
                    f"ETA {eta.display()} is more than two years from today ({today.isoformat()}) - check the year"))
            elif days < -_PAST_WARNING_DAYS:
                plan.warnings.append(f"the ETA {eta.display()} is {-days} days in the past")
            elif days > _FUTURE_WARNING_DAYS:
                plan.warnings.append(f"the ETA {eta.display()} is {days} days from today")

    async def _locked(self) -> RunResult:
        token_store = TokenStore(self.settings.run.state_dir / "tokens.json")
        check = check_shared_sign_in(self.settings, token_store)
        if not check.ok:
            if not self.allow_env_mismatch:
                return self._stop(EXIT_CONFIG, check.message)
            log.warning("Going on although the QuickBooks sign-in check failed (--allow-env-mismatch): %s",
                        check.message.splitlines()[0])
        async with open_services(self.settings, token_store, read_only=self.dry_run) as services:
            self._services = services
            return await self._with_services()

    async def _sign_in(self) -> str | None:
        """QuickBooks and VShip tokens now, so that a bad password stops the run before anything is looked up."""
        env_file = self.settings.qbo.env_file if self.settings.qbo is not None else None
        where = f" in {env_file}" if env_file is not None else " in .env"
        checks: tuple[tuple[str, Any, str], ...] = (
            ("QuickBooks", self.qbo.auth,
             f"Check QB_CLIENT_ID / QB_CLIENT_SECRET / QB_REALM_ID / QB_REFRESH_TOKEN{where}. With the eta tool "
             "installed, `eta qbo-auth` connects QuickBooks again and `eta probe qbo` shows details."),
            ("VShip", self.vship.auth, f"Check VSHIP_USER_NAME / VSHIP_PASSWORD{where}."),
        )
        for name, auth, hint in checks:
            try:
                await auth.get_token()
            except (AuthError, ConfigError, ServiceError) as exc:
                # The HTTP answer behind the failure, if there was one (VShip wraps it in an AuthError).
                answer = exc if isinstance(exc, ServiceError) else exc.__cause__
                if isinstance(answer, ServiceError) and answer.status is None:
                    advice = (f"{name} could not be reached: check the network connection and the proxy settings "
                              "(HTTPS_PROXY), then try again.")
                elif isinstance(answer, ServiceError) and answer.status not in _CREDENTIAL_STATUSES:
                    advice = f"{name} answered HTTP {answer.status}: try again later."
                else:
                    advice = hint
                return f"{name} sign-in failed: {exc}\n{advice}"
            except OSError as exc:
                return (f"{name} sign-in failed: the sign-in could not be saved in "
                        f"{self.settings.run.state_dir} ({type(exc).__name__}: {exc}).")
        return None

    def _warn_about_email_template(self) -> None:
        recovery = self.settings.run.state_dir / RECOVERY_FILE_NAME
        if recovery.exists():
            log.warning("A crashed eta run left the QuickBooks invoice e-mail subject modified (%s). AutoETAUpdate "
                        "never changes e-mail settings: run `eta probe qbo --restore-template` (or the next real "
                        "`eta run`) to restore it.", recovery)

    async def _with_services(self) -> RunResult:
        problem = await self._sign_in()
        if problem is not None:
            return self._stop(EXIT_CONFIG, problem)
        self._warn_about_email_template()
        try:
            await self._plan()
            code = await self._review()
        except asyncio.CancelledError:
            self._console_best_effort = True
            self._print("\nInterrupted before anything was changed.")
            if self.result.report_csv is not None:
                self.stage = "aborted"
                self._rewrite_report(EXIT_ABORTED)
            raise
        if code is not None:
            self.result.exit_code = code
            self.result.plans = self.plans
            return self.result
        try:
            await self._apply()
        except asyncio.CancelledError:
            self.stage = "interrupted"
            self._print("\nInterrupted: what had not been written yet is marked INTERRUPTED in the report.")
            self._finish(apply_ran=True, code=EXIT_ABORTED)
            raise
        return self._finish(apply_ran=True)

    # ════════════════════════════════════════════════════════════════════════════════════════════
    # Plan (read-only)
    # ════════════════════════════════════════════════════════════════════════════════════════════
    async def _plan(self) -> None:
        active = [plan for plan in self.plans if plan.row.actionable]
        log.info("Looking up %d invoice(s) in QuickBooks...", len(active))
        await self._plan_quickbooks(active)
        anchored = [plan for plan in active if plan.invoice is not None]
        if anchored:
            log.info("Looking up the VShip booking(s) of %d invoice(s)...", len(anchored))
            await self._plan_vship(anchored)

    async def _plan_quickbooks(self, active: Sequence[RowPlan]) -> None:
        try:
            found = await self.qbo.find_invoices_by_doc_numbers([plan.row.invoice_no for plan in active])
        except asyncio.CancelledError:
            raise
        except Exception as exc:  # noqa: BLE001 - network / sign-in: no row can be checked
            log.error("QuickBooks invoice lookup failed: %s", exc)
            for plan in active:
                plan.quickbooks.set(Step.PROBLEM, f"invoice lookup failed: {exc}")
                plan.vship.set(Step.NOT_ATTEMPTED, _NOT_EITHER)
            return
        ambiguous = dict(self.qbo.ambiguous)
        missing: list[RowPlan] = []
        for plan in active:
            number = plan.row.invoice_no
            ids = ambiguous.get(number)
            if ids:
                plan.quickbooks.set(Step.PROBLEM, str(ambiguous_invoice_error(number, tuple(ids))))
                plan.vship.set(Step.NOT_ATTEMPTED, _NOT_EITHER)
                continue
            invoice = found.get(number)
            if invoice is None:
                missing.append(plan)
            else:
                plan.invoice = invoice
        hints = await self._suffix_hints(missing)
        for plan in missing:
            hint = hints.get(id(plan), "")
            plan.quickbooks.set(Step.PROBLEM, f"invoice {plan.row.invoice_no!r} not found in QuickBooks{hint}")
            plan.vship.set(Step.NOT_ATTEMPTED, _NOT_EITHER)

        qbo_settings = self.settings.qbo
        field_known = self.qbo.eta_field is not None or bool(
            qbo_settings is not None and (qbo_settings.eta_definition_id or "").strip())
        for plan in active:
            invoice = plan.invoice
            if invoice is None:
                continue
            assert plan.row.eta is not None
            wanted = plan.row.eta.date
            plan.quickbooks.before = self._invoice_eta_text(invoice)
            plan.quickbooks.after = wanted.isoformat()
            if invoice.eta_value == wanted:
                plan.quickbooks.set(Step.UNCHANGED)
            elif not field_known:
                # No invoice of this file shows the ETA field and none is configured: every update would be
                # refused by the client with this message. Say so now, before the prompt.
                plan.quickbooks.set(Step.PROBLEM, CANNOT_DETERMINE_ETA_FIELD)
            else:
                plan.quickbooks.set(Step.PLANNED)

    def _invoice_eta_text(self, invoice: InvoiceSnapshot) -> str:
        if invoice.eta_value is not None:
            return invoice.eta_value.isoformat()
        spec = self.qbo.eta_field
        if spec is not None:
            for entry in invoice.custom_fields:
                if str(entry.get("DefinitionId")) == spec.definition_id:
                    raw = next((entry[key] for key in VALUE_KEYS if entry.get(key) not in (None, "")), None)
                    if raw is not None:
                        return f"{raw} (not a date)"
        return _EMPTY

    async def _suffix_hints(self, missing: Sequence[RowPlan]) -> dict[int, str]:
        """For invoices that were not found: does QuickBooks know the same booking with or without the eta
        tool's notice suffix (` A`, ` AA`)? Only to say so in the message - nothing is ever matched by guess."""
        variants: dict[int, list[str]] = {}
        for plan in missing:
            base = booking_number(plan.row.invoice_no).value
            if not base:
                continue
            own = plan.row.invoice_no.casefold()
            variants[id(plan)] = [text for text in (pattern.format(base) for pattern in _SUFFIX_VARIANTS)
                                  if text.casefold() != own]
        wanted = sorted({text for texts in variants.values() for text in texts})
        if not wanted:
            return {}
        try:
            found = await self.qbo.find_invoices_by_doc_numbers(wanted)
        except asyncio.CancelledError:
            raise
        except Exception as exc:  # noqa: BLE001 - the hint is a convenience only
            log.debug("Could not look for similar invoice numbers: %s", exc)
            return {}
        several = self.qbo.ambiguous
        hints: dict[int, str] = {}
        for plan in missing:
            names: list[str] = []
            for text in variants.get(id(plan), []):
                if text in found:
                    names.append(found[text].doc_number)
                elif text in several:
                    names.append(text)
            names = list(dict.fromkeys(names))
            if names:
                listed = " and ".join(repr(name) for name in names)
                hints[id(plan)] = (f" (QuickBooks has {listed} for this booking - write the invoice number "
                                   "exactly as it is in QuickBooks)")
        return hints

    async def _plan_vship(self, anchored: Sequence[RowPlan]) -> None:
        keys: dict[str, BookingNumber] = {}
        for plan in anchored:
            plan.booking = booking_number(plan.row.invoice_no)
            if plan.booking.value is None:
                plan.vship.set(Step.PROBLEM, f"not updated: {plan.booking.reason}")
            else:
                keys.setdefault(plan.booking.value, plan.booking)
        if not keys:
            return
        sem = asyncio.Semaphore(max(1, self.settings.run.max_parallel_bookings))

        async def resolve(key: BookingNumber) -> tuple[VShipTarget | None, str, list[str]]:
            async with sem:
                return await self._resolve_booking(key)

        resolved = await asyncio.gather(*(resolve(key) for key in keys.values()))
        by_key = dict(zip(keys, resolved, strict=True))
        by_booking_id: dict[str, VShipTarget] = {}
        for plan in anchored:
            if plan.booking is None or plan.booking.value is None:
                continue
            target, error, warnings = by_key[plan.booking.value]
            if target is None:
                plan.vship.set(Step.PROBLEM, error)
                continue
            target = by_booking_id.setdefault(target.booking_id, target)   # two numbers, one booking: one target
            target.rows.append(plan)
            plan.target = target
            plan.warnings.extend(warnings)
        self.targets = list(by_booking_id.values())
        for target in self.targets:
            self._decide_target(target)

    async def _resolve_booking(self, key: BookingNumber) -> tuple[VShipTarget | None, str, list[str]]:
        """(target, error text, warnings) for one booking number."""
        assert key.value is not None
        wanted = key.value
        try:
            records = await self.vship.search_bookings(wanted)
        except asyncio.CancelledError:
            raise
        except Exception as exc:  # noqa: BLE001 - reported for the rows of this booking
            return None, f"booking lookup failed: {exc}", []
        ranked = sorted(records, key=lambda r: match_rank(str(r.get("bookingNo") or ""), wanted))
        shown = ", ".join(repr(str(r.get("bookingNo") or "")) for r in ranked[:_CANDIDATES_SHOWN]) or "none"
        # VShip's search returns everything that contains the text. Only a booking that carries this very number
        # may be written to; among those the eta tool's ranking picks one (exact first, then the closest).
        best = best_match([r for r in records if is_same_booking(str(r.get("bookingNo") or ""), key)], wanted)
        if best is None:
            if not records:
                return None, f"no VShip booking matches {wanted!r} (candidates: none)", []
            why = ("this number is not a known carrier's booking number, so only an exact match counts"
                   if key.exact_only else "the ones found are different numbers")
            return None, f"no VShip booking is numbered {wanted!r} (closest: {shown}) - not updated: {why}", []
        booking_no = str(best.get("bookingNo") or "")
        exact = match_rank(booking_no, wanted)[0] == 0
        raw_id = best.get("bookingId")
        booking_id = "" if raw_id is None or isinstance(raw_id, bool) else str(raw_id).strip()
        if not booking_id:
            return None, f"VShip returned booking {booking_no!r} without an id", []
        warnings: list[str] = []
        if not exact:
            warnings.append(f"VShip has no booking numbered exactly {wanted!r}; the closest one, {booking_no!r}, "
                            "is updated (the eta tool picks the same one)")
        twins = [r for r in records if match_rank(str(r.get("bookingNo") or ""), wanted)[0] == 0]
        if exact and len(twins) > 1:
            warnings.append(f"VShip has {len(twins)} bookings numbered {booking_no!r}; the first one "
                            f"(id {booking_id}) is updated")
        target = VShipTarget(booking_id=booking_id, booking_no=booking_no, exact=exact)
        try:
            target.current = current_vship_eta(await self.vship.get_booking(booking_id))
        except asyncio.CancelledError:
            raise
        except Exception as exc:  # noqa: BLE001 - the current value is only for the plan; the update is still made
            log.debug("Could not read VShip booking %s (%s): %s", booking_no, booking_id, exc)
        return target, "", warnings

    def _decide_target(self, target: VShipTarget) -> None:
        etas = {plan.row.eta.value: plan.row.eta for plan in target.rows if plan.row.eta is not None}
        before = _show(target.current) if target.current is not None else _UNKNOWN
        if len(etas) > 1:
            rows = ", ".join(str(plan.row.line_no) for plan in target.rows)
            target.status = Step.PROBLEM
            target.message = (f"not updated: rows {rows} give different ETAs for VShip booking "
                              f"{target.booking_no!r}")
            for plan in target.rows:
                plan.vship.before = before
        else:
            target.eta = next(iter(etas.values()))
            unchanged = target.current is not None and _same_eta(target.current, target.eta)
            target.status = Step.UNCHANGED if unchanged else Step.PLANNED
            for plan in target.rows:
                plan.vship.before = before
                plan.vship.after = target.eta.display()
        self._sync_rows(target)

    @staticmethod
    def _sync_rows(target: VShipTarget) -> None:
        for plan in target.rows:
            plan.vship.set(target.status, target.message)

    # ════════════════════════════════════════════════════════════════════════════════════════════
    # Review & confirm
    # ════════════════════════════════════════════════════════════════════════════════════════════
    def _planned(self) -> tuple[int, int]:
        invoices = sum(1 for plan in self.plans if plan.quickbooks.status is Step.PLANNED)
        bookings = sum(1 for target in self.targets if target.status is Step.PLANNED)
        return invoices, bookings

    async def _review(self) -> int | None:
        """An exit code to stop with (dry run / declined), or None to go on."""
        if self.dry_run:
            self.stage = "dry-run"
        try:
            self._write_report()
        except OSError as exc:
            self.result.message = (f"The plan report could not be written in {self.settings.run.output_dir} "
                                   f"({type(exc).__name__}: {exc}): nothing was changed.")
            log.error("%s", self.result.message)
            return EXIT_CONFIG
        for line in plan_lines(self.plans, run_id=self.run_id, input_name=self.input.path.name,
                               notes=self.input.notes):
            self._print(line)
        invoices, bookings = self._planned()
        if self.dry_run:
            self._print(f"Dry run: nothing was changed. Plan saved to {self.result.report_csv}")
            return EXIT_OK
        if invoices == 0 and bookings == 0:
            return None                                   # nothing to write: straight to the final report
        self._print(f"Plan saved to {self.result.report_csv}")
        if self.assume_yes:
            return None
        if not self.is_tty():
            self.stage = "aborted"
            self._rewrite_report(EXIT_ABORTED)
            return self._declined("Not running interactively and --yes was not given: nothing was changed. "
                                  "Run again with --yes to apply the plan.")
        prompt = f"Apply {invoices} QuickBooks update(s) and {bookings} VShip update(s)? [y/N] "
        try:
            answer = await read_line(self.input_fn, prompt)
        except EOFError:
            answer = ""
        if str(answer).strip().lower() not in _YES:
            self.stage = "aborted"
            self._rewrite_report(EXIT_ABORTED)
            return self._declined("Aborted: nothing was changed.")
        return None

    def _declined(self, message: str) -> int:
        self.result.message = message
        self._print(message)
        return EXIT_ABORTED

    # ════════════════════════════════════════════════════════════════════════════════════════════
    # Apply
    # ════════════════════════════════════════════════════════════════════════════════════════════
    async def _apply(self) -> None:
        invoices = [plan for plan in self.plans if plan.quickbooks.status is Step.PLANNED]
        bookings = [target for target in self.targets if target.status is Step.PLANNED]
        if not invoices and not bookings:
            return
        self._console_best_effort = True
        current = asyncio.current_task()
        assert current is not None
        self._sigint_guard = _SigintGuard(asyncio.get_running_loop(), current, self._say_stopping)
        self._sigint_guard.install()
        sem = asyncio.Semaphore(max(1, self.settings.run.max_parallel_bookings))
        tasks = [asyncio.create_task(self._guarded(sem, partial(self._write_invoice, plan))) for plan in invoices]
        tasks += [asyncio.create_task(self._guarded(sem, partial(self._write_booking, target)))
                  for target in bookings]
        try:
            await asyncio.wait(tasks)
        except asyncio.CancelledError:
            # Ctrl+C: writes that have not started stop; writes in flight finish and are recorded.
            for task in tasks:
                task.cancel()
            try:
                self._say_stopping()
            finally:
                while not all(task.done() for task in tasks):
                    with contextlib.suppress(asyncio.CancelledError):
                        await asyncio.wait(tasks)
            self._mark_interrupted()
            raise
        for task in tasks:              # a write reports its own failure; anything else is a bug
            if not task.cancelled() and (error := task.exception()) is not None:
                raise error

    @staticmethod
    async def _guarded(sem: asyncio.Semaphore, write: Callable[[], Awaitable[None]]) -> None:
        """Run one write under the row limit. Cancelled while waiting for its turn: the write never starts.
        Cancelled while writing: the write finishes first (its outcome must be known), then the cancellation
        goes on."""
        async with sem:
            step = asyncio.ensure_future(write())
            try:
                await asyncio.shield(step)
            except asyncio.CancelledError:
                await _finish_shielded(step)
                raise

    async def _write_invoice(self, plan: RowPlan) -> None:
        invoice = plan.invoice
        assert invoice is not None and plan.row.eta is not None
        try:
            updated = await self.qbo.update_invoice(invoice, eta=plan.row.eta.date)
        except asyncio.CancelledError:
            raise
        except Exception as exc:  # noqa: BLE001 - reported for this row; the other rows go on
            note = _RETRY_NOTE if _may_have_been_saved(exc) else ""
            plan.quickbooks.set(Step.FAILED, f"{exc}{note}")
            log.warning("QuickBooks invoice #%s was not updated: %s", plan.row.invoice_no, _one_line(str(exc)))
            return
        plan.invoice = updated
        plan.quickbooks.set(Step.UPDATED)
        if updated.eta_value is not None:
            plan.quickbooks.after = updated.eta_value.isoformat()

    async def _write_booking(self, target: VShipTarget) -> None:
        assert target.eta is not None
        try:
            await self.vship.patch_expected_arrival(target.booking_id, target.eta.value)
        except asyncio.CancelledError:
            raise
        except Exception as exc:  # noqa: BLE001 - reported for the rows of this booking
            note = _RETRY_NOTE if _may_have_been_saved(exc) else ""
            target.status = Step.FAILED
            target.message = f"{exc}{note}"
            log.warning("VShip booking %s was not updated: %s", target.booking_no, _one_line(str(exc)))
        else:
            target.status = Step.UPDATED
            target.message = ""
            log.info("[VShip] Booking %s (id %s): ETA set to %s", target.booking_no, target.booking_id,
                     target.eta.display())
        self._sync_rows(target)

    def _say_stopping(self) -> None:
        self._print("\nStopping (Ctrl+C): finishing the updates already started. Please wait - do not press "
                    "Ctrl+C again.")

    def _mark_interrupted(self) -> None:
        for target in self.targets:
            if target.status is Step.PLANNED:
                target.status = Step.INTERRUPTED
                target.message = "not done: the run was interrupted"
                self._sync_rows(target)
        for plan in self.plans:
            if plan.quickbooks.status is Step.PLANNED:
                plan.quickbooks.set(Step.INTERRUPTED, "not done: the run was interrupted")

    # ════════════════════════════════════════════════════════════════════════════════════════════
    # Report
    # ════════════════════════════════════════════════════════════════════════════════════════════
    def _meta(self, exit_code: int | None) -> dict[str, Any]:
        qbo = self.settings.qbo
        return {
            "program": f"AutoETAUpdate {__version__}",
            "run_id": self.run_id,
            "stage": self.stage,
            "started": self.started.isoformat(timespec="seconds"),
            "input_file": str(self.input.path),
            "input_notes": list(self.input.notes),
            "settings_file": str(qbo.env_file) if qbo is not None and qbo.env_file is not None else None,
            "state_folder": str(self.settings.run.state_dir),
            "quickbooks_company": qbo.realm_id if qbo is not None else None,
            "quickbooks_sandbox": qbo.sandbox if qbo is not None else None,
            "options": {"dry_run": self.dry_run, "yes": self.assume_yes,
                        "only": sorted(self.only) if self.only is not None else None, "limit": self.limit},
            "exit_code": exit_code,
            "counts": counts(self.plans),
            "log_file": str(self.result.log_file) if self.result.log_file is not None else None,
        }

    def _write_report(self, exit_code: int | None = None) -> None:
        self.result.report_csv, self.result.report_json = write_report(
            self.settings.run.output_dir, self.run_id, self.plans, self._meta(exit_code))

    def _rewrite_report(self, exit_code: int) -> None:
        try:
            self._write_report(exit_code)
        except OSError as exc:      # e.g. the report is open in Excel
            log.error("Could not rewrite the report: %s", exc)
            self._print(f"The report could not be rewritten ({exc}); it may still show the plan.")

    def _finish(self, *, apply_ran: bool, code: int | None = None) -> RunResult:
        if self.stage == "plan":
            self.stage = "final"
        if code is None:
            code = EXIT_INCOMPLETE if any(needs_attention(plan) for plan in self.plans) else EXIT_OK
        self._print("")
        if apply_ran:
            lines = final_lines(self.plans, run_id=self.run_id)
        else:
            lines = plan_lines(self.plans, run_id=self.run_id, input_name=self.input.path.name,
                               notes=self.input.notes)
            lines.append("Nothing in this file can be applied.")
        for line in lines:
            self._print(line)
        self._rewrite_report(code)
        if self.result.report_csv is not None:
            self._print(f"Report: {self.result.report_csv} | {self.result.report_json}")
        if self.result.log_file is not None:
            self._print(f"Log: {self.result.log_file}")
        self.result.exit_code = code
        self.result.plans = self.plans
        return self.result


async def run(settings: Settings, input_file: InputFile, *, dry_run: bool = False, assume_yes: bool = False,
              only: Collection[str] | None = None, limit: int | None = None, allow_env_mismatch: bool = False,
              clock: Clock | None = None, input_fn: Callable[[str], str] | None = None,
              is_tty: Callable[[], bool] | None = None, out: TextIO | None = None,
              log_file: Path | None = None) -> RunResult:
    """Run AutoETAUpdate on an input file that was already read (`csv_input.read_input`). Returns a RunResult
    whose exit_code is one of the EXIT_* values. `input_fn` answers the confirmation prompt (default `input`),
    `is_tty` says whether stdin is interactive, `out` receives the console text (default sys.stdout).

    Ctrl+C (cancellation of this task) before the prompt changes nothing; during the apply phase the writes in
    flight finish, the rest is marked INTERRUPTED in the report and the cancellation is re-raised."""
    runner = _Run(settings, input_file, dry_run=dry_run, assume_yes=assume_yes, only=only, limit=limit,
                  allow_env_mismatch=allow_env_mismatch, clock=clock or SystemClock(),
                  input_fn=input_fn or input, is_tty=is_tty or _default_is_tty, out=out, log_file=log_file)
    return await runner.execute()
