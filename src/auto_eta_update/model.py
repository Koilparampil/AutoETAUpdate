"""What a run knows about each input row: one state per system (QuickBooks, VShip) and the overall result."""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import datetime
from enum import StrEnum
from typing import TYPE_CHECKING

from .booking import BookingNumber
from .csv_input import InputRow
from .dates import ParsedEta

if TYPE_CHECKING:
    from ._vendor.eta_automations.qbo.client import InvoiceSnapshot

__all__ = [
    "FAILED",
    "INTERRUPTED",
    "OK",
    "PARTIAL",
    "SKIPPED",
    "TO_UPDATE",
    "UNCHANGED",
    "RowPlan",
    "Step",
    "SystemState",
    "VShipTarget",
    "needs_attention",
]


class Step(StrEnum):
    """Where one system stands for one row."""

    PLANNED = "PLANNED"                # will be written (plan stage)
    UNCHANGED = "UNCHANGED"            # already holds this ETA: nothing to write
    NOT_ATTEMPTED = "NOT ATTEMPTED"    # deliberately left alone because of a problem elsewhere in the row
    PROBLEM = "PROBLEM"                # cannot be written; found while planning
    UPDATED = "UPDATED"                # written
    FAILED = "FAILED"                  # the write was tried and failed
    INTERRUPTED = "INTERRUPTED"        # planned, but the run was stopped before this write started


_BAD = frozenset({Step.PROBLEM, Step.FAILED, Step.NOT_ATTEMPTED})

# Overall result of a row (report column "result").
OK = "OK"                    # everything asked for was written
UNCHANGED = "UNCHANGED"      # both systems already had this ETA
TO_UPDATE = "TO UPDATE"      # plan stage / dry run: will be written
PARTIAL = "PARTIAL"          # one system is fine, the other could not be updated
FAILED = "FAILED"            # nothing could be updated for this row
SKIPPED = "SKIPPED"          # nothing to do by design (no ETA given, duplicate row)
INTERRUPTED = "INTERRUPTED"  # the run was stopped (Ctrl+C) before this row was finished


@dataclass(slots=True)
class SystemState:
    status: Step = Step.NOT_ATTEMPTED
    message: str = ""
    before: str = ""       # the value found there ("" = not read, "(empty)" = no ETA, "(unknown)" = unreadable)
    after: str = ""        # the value planned / written

    def set(self, status: Step, message: str = "") -> None:
        self.status = status
        self.message = message


@dataclass(slots=True)
class VShipTarget:
    """One VShip booking to patch. Several input rows (invoices of one booking) can share it: it is written once."""

    booking_id: str
    booking_no: str
    exact: bool                               # the booking number matched exactly
    current: datetime | None = None           # expected arrival date read from VShip (None: could not be read)
    eta: ParsedEta | None = None              # the value to write
    status: Step = Step.NOT_ATTEMPTED
    message: str = ""
    rows: list[RowPlan] = field(default_factory=list)


@dataclass(slots=True)
class RowPlan:
    row: InputRow
    quickbooks: SystemState = field(default_factory=SystemState)
    vship: SystemState = field(default_factory=SystemState)
    booking: BookingNumber | None = None
    invoice: InvoiceSnapshot | None = None
    target: VShipTarget | None = None
    warnings: list[str] = field(default_factory=list)

    @property
    def result(self) -> str:
        """The overall result of the row, from the two system states."""
        if self.row.problem is not None:
            return FAILED
        if self.row.skip_reason is not None:
            return SKIPPED
        states = (self.quickbooks.status, self.vship.status)
        bad = [s in _BAD for s in states]
        if all(bad):
            return FAILED
        if Step.INTERRUPTED in states:
            return INTERRUPTED
        if any(bad):
            return PARTIAL
        if Step.PLANNED in states:
            return TO_UPDATE
        return OK if Step.UPDATED in states else UNCHANGED

    @property
    def message(self) -> str:
        """Every problem of the row in one line."""
        if self.row.problem is not None:
            return self.row.problem
        if self.row.skip_reason is not None:
            return self.row.skip_reason
        parts = []
        if self.quickbooks.message:
            parts.append(f"QuickBooks: {self.quickbooks.message}")
        if self.vship.message:
            parts.append(f"VShip: {self.vship.message}")
        return " | ".join(parts)


def needs_attention(plan: RowPlan) -> bool:
    """A row the user has to look at: it was not (or will not be) fully applied."""
    return plan.result in (FAILED, PARTIAL, INTERRUPTED)
