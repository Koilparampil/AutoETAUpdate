"""The run report (CSV for Excel + JSON) and the texts printed on the console.

Report files: `<ETA_OUTPUT_DIR>/reports/eta_update_<run_id>.csv` and `.json`, one row per input row. They are
written when the plan is ready (so the plan can be read before answering the prompt) and rewritten at the end.
File conventions follow the eta tool's reports: UTF-8 with a BOM so Excel opens it correctly, written through a
temp file so a rewrite never leaves half a report, and a second file name when Excel holds the first one open.
"""

from __future__ import annotations

import contextlib
import csv
import io
import json
import logging
import os
import tempfile
from collections import Counter
from collections.abc import Mapping, Sequence
from pathlib import Path
from typing import Any

from .model import FAILED, INTERRUPTED, OK, PARTIAL, SKIPPED, TO_UPDATE, UNCHANGED, RowPlan, Step, needs_attention

__all__ = [
    "MAX_LISTED_LINES",
    "MAX_UPDATE_LINES",
    "REPORT_COLUMNS",
    "counts",
    "final_lines",
    "plan_lines",
    "report_paths",
    "report_row",
    "write_report",
]

log = logging.getLogger("eta.update")

UTF8_BOM = "\ufeff"
MAX_UPDATE_LINES = 40
MAX_LISTED_LINES = 40          # problems / warnings shown on the console; the report always has every row

REPORT_COLUMNS: tuple[str, ...] = (
    "row", "invoice_no", "customer", "carrier", "sailing", "eta", "result",
    "quickbooks", "quickbooks_before", "quickbooks_after", "quickbooks_invoice_id", "quickbooks_customer",
    "vship", "vship_before", "vship_after", "vship_booking_no", "vship_booking_id",
    "message", "warnings",
)
_RESULT_ORDER = (OK, TO_UPDATE, UNCHANGED, PARTIAL, FAILED, INTERRUPTED, SKIPPED)


def report_paths(output_dir: Path, run_id: str) -> tuple[Path, Path]:
    reports = Path(output_dir) / "reports"
    return reports / f"eta_update_{run_id}.csv", reports / f"eta_update_{run_id}.json"


def report_row(plan: RowPlan) -> dict[str, str]:
    row = plan.row
    invoice = plan.invoice
    target = plan.target
    actionable = row.problem is None and row.skip_reason is None
    return {
        "row": str(row.line_no),
        "invoice_no": row.invoice_no,
        "customer": row.customer,
        "carrier": row.carrier,
        "sailing": row.sailing,
        "eta": row.eta.display() if row.eta is not None else row.eta_text,
        "result": plan.result,
        "quickbooks": str(plan.quickbooks.status) if actionable else "",
        "quickbooks_before": plan.quickbooks.before,
        "quickbooks_after": plan.quickbooks.after,
        "quickbooks_invoice_id": invoice.id if invoice is not None else "",
        "quickbooks_customer": (invoice.customer_name or "") if invoice is not None else "",
        "vship": str(plan.vship.status) if actionable else "",
        "vship_before": plan.vship.before,
        "vship_after": plan.vship.after,
        "vship_booking_no": target.booking_no if target is not None else "",
        "vship_booking_id": target.booking_id if target is not None else "",
        "message": plan.message,
        "warnings": " | ".join(plan.warnings),
    }


def counts(plans: Sequence[RowPlan]) -> dict[str, Any]:
    """Numbers for the console and the JSON report."""
    active = [p for p in plans if p.row.problem is None and p.row.skip_reason is None]
    results = Counter(p.result for p in plans)
    return {
        "rows": len(plans),
        "results": {name: results[name] for name in _RESULT_ORDER if results.get(name)},
        "quickbooks": dict(Counter(str(p.quickbooks.status) for p in active)),
        "vship": dict(Counter(str(p.vship.status) for p in active)),
        "needs_attention": sum(1 for p in plans if needs_attention(p)),
    }


# ── files ──
def _atomic_write_text(path: Path, text: str, *, newline: str | None = None) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp_name = tempfile.mkstemp(prefix=f".{path.name}.", suffix=".tmp", dir=path.parent)
    try:
        with os.fdopen(fd, "w", encoding="utf-8", newline=newline) as fh:
            fh.write(text)
            fh.flush()
            os.fsync(fh.fileno())
        os.replace(tmp_name, path)
    except BaseException:
        with contextlib.suppress(OSError):
            os.unlink(tmp_name)
        raise


def write_report(output_dir: Path, run_id: str, plans: Sequence[RowPlan], meta: Mapping[str, Any]) -> tuple[Path, Path]:
    """Write (or rewrite) the report; returns (csv path, json path) of the files written. A CSV that cannot be
    replaced because it is open in Excel (PermissionError on Windows) is written next to it as
    `eta_update_<run_id>_<stage>.csv`. Raises the first OSError when a file could not be written at all."""
    csv_path, json_path = report_paths(output_dir, run_id)
    rows = [report_row(plan) for plan in plans]
    buffer = io.StringIO(newline="")
    writer = csv.writer(buffer)
    writer.writerow(REPORT_COLUMNS)
    writer.writerows([row[column] for column in REPORT_COLUMNS] for row in rows)
    csv_text = UTF8_BOM + buffer.getvalue()
    document = {**dict(meta), "rows": rows}
    errors: list[OSError] = []
    try:
        _atomic_write_text(json_path, json.dumps(document, indent=2, ensure_ascii=False, default=str) + "\n")
    except OSError as exc:
        errors.append(exc)
    try:
        _atomic_write_text(csv_path, csv_text, newline="")
    except PermissionError as exc:
        locked = csv_path
        csv_path = locked.with_name(f"{locked.stem}_{meta.get('stage') or 'final'}.csv")
        log.warning("Cannot replace the report %s (%s) - is it open in Excel? Writing %s instead.", locked, exc,
                    csv_path)
        try:
            _atomic_write_text(csv_path, csv_text, newline="")
        except OSError as again:
            errors.append(again)
    except OSError as exc:
        errors.append(exc)
    if errors:
        raise errors[0]
    log.debug("Report written: %s, %s", csv_path, json_path)
    return csv_path, json_path


# ── console texts ──
def _change(before: str, after: str, status: Step) -> str:
    """One system's cell of an update line."""
    if status is Step.UNCHANGED:
        return f"already {before or after}"
    if status in (Step.PLANNED, Step.UPDATED):
        return f"{before or '(unknown)'} -> {after}"
    if status is Step.INTERRUPTED:
        return "not done (interrupted)"
    if status is Step.FAILED:
        return "FAILED"
    return "not updated"


def _system_line(name: str, plans: Sequence[RowPlan], *, final: bool) -> str:
    states = Counter(p.quickbooks.status if name == "QuickBooks" else p.vship.status
                     for p in plans if p.row.problem is None and p.row.skip_reason is None)
    parts = []
    if final:
        parts.append(f"updated {states[Step.UPDATED]}")
        if states[Step.FAILED]:
            parts.append(f"failed {states[Step.FAILED]}")
        if states[Step.INTERRUPTED] or states[Step.PLANNED]:
            parts.append(f"not done {states[Step.INTERRUPTED] + states[Step.PLANNED]}")
    else:
        parts.append(f"to update {states[Step.PLANNED]}")
    parts.append(f"already up to date {states[Step.UNCHANGED]}")
    cannot = states[Step.PROBLEM] + states[Step.NOT_ATTEMPTED]
    if cannot:
        parts.append(f"cannot update {cannot}")
    return f"  {name + ' ':.<14} " + " | ".join(parts)


def _capped(lines: list[str]) -> list[str]:
    if len(lines) <= MAX_LISTED_LINES:
        return lines
    return [*lines[:MAX_LISTED_LINES], f"  ... and {len(lines) - MAX_LISTED_LINES} more; every row is in the report"]


def _attention_lines(plans: Sequence[RowPlan]) -> list[str]:
    lines = []
    for plan in plans:
        if needs_attention(plan):
            label = plan.row.invoice_no or "(no invoice number)"
            lines.append(f"  row {plan.row.line_no}  {label}: {plan.message}")
    return _capped(lines)


def _warning_lines(plans: Sequence[RowPlan]) -> list[str]:
    return _capped([f"  row {plan.row.line_no}  {plan.row.invoice_no}: {warning}"
                    for plan in plans for warning in plan.warnings])


def _skipped_line(plans: Sequence[RowPlan]) -> str | None:
    reasons = Counter((p.row.skip_reason or "").split(" of row ")[0] for p in plans if p.result == SKIPPED)
    if not reasons:
        return None
    detail = ", ".join(f"{reason}: {count}" for reason, count in reasons.items())
    return f"  {'Skipped ':.<14} {sum(reasons.values())} ({detail})"


def _update_table(plans: Sequence[RowPlan], statuses: frozenset[Step]) -> list[str]:
    changing = [p for p in plans if p.quickbooks.status in statuses or p.vship.status in statuses]
    if not changing:
        return []
    width = min(28, max(len("invoice no."), *(len(p.row.invoice_no) for p in changing)))
    lines = [f"  {'row':>5}  {'invoice no.':<{width}}  {'ETA':<16}  {'QuickBooks':<28}  VShip"]
    for plan in changing[:MAX_UPDATE_LINES]:
        eta = plan.row.eta.display() if plan.row.eta is not None else ""
        lines.append(
            f"  {plan.row.line_no:>5}  {plan.row.invoice_no:<{width}}  {eta:<16}  "
            f"{_change(plan.quickbooks.before, plan.quickbooks.after, plan.quickbooks.status):<28}  "
            f"{_change(plan.vship.before, plan.vship.after, plan.vship.status)}")
    if len(changing) > MAX_UPDATE_LINES:
        lines.append(f"  ... and {len(changing) - MAX_UPDATE_LINES} more row(s); every row is in the report")
    return lines


def plan_lines(plans: Sequence[RowPlan], *, run_id: str, input_name: str, notes: Sequence[str] = ()) -> list[str]:
    """The plan as shown before the confirmation prompt."""
    lines = [f"Plan (run {run_id}) for {input_name}: {len(plans)} row(s)"]
    lines.extend(f"  Note: {note}" for note in notes)
    lines.append(_system_line("QuickBooks", plans, final=False))
    lines.append(_system_line("VShip", plans, final=False))
    skipped = _skipped_line(plans)
    if skipped:
        lines.append(skipped)
    table = _update_table(plans, frozenset({Step.PLANNED}))
    if table:
        lines.append("Updates:")
        lines.extend(table)
    attention = _attention_lines(plans)
    if attention:
        lines.append("Problems (these rows will not be fully updated):")
        lines.extend(attention)
    warnings = _warning_lines(plans)
    if warnings:
        lines.append("Warnings:")
        lines.extend(warnings)
    return lines


def final_lines(plans: Sequence[RowPlan], *, run_id: str) -> list[str]:
    """The result as shown at the end of a run that applied something (or tried to)."""
    results = Counter(p.result for p in plans)
    parts = [f"{results[OK]} row(s) updated", f"{results[UNCHANGED]} already up to date"]
    if results[SKIPPED]:
        parts.append(f"{results[SKIPPED]} skipped")
    if results[INTERRUPTED]:
        parts.append(f"{results[INTERRUPTED]} interrupted")
    problems = results[PARTIAL] + results[FAILED]
    parts.append(f"{problems} with problems")
    lines = [f"Done (run {run_id}): " + ", ".join(parts)]
    lines.append(_system_line("QuickBooks", plans, final=True))
    lines.append(_system_line("VShip", plans, final=True))
    attention = _attention_lines(plans)
    if attention:
        lines.append("Problems (these rows were not fully updated):")
        lines.extend(attention)
    return lines
