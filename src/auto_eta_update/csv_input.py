"""Reading the input file: a CSV with the columns Invoice No., Customer, Carrier, Sailing, ETA.

Only `Invoice No.` and `ETA` are used to update anything; `Customer`, `Carrier` and `Sailing` are carried along
so the plan and the report show them. The file is read forgivingly where that is safe (encoding, separator, title
rows above the header, column order, extra columns) and strictly where a guess could write a wrong date (the header
row must be there, dates are parsed by `dates.parse_eta`).

Nothing here touches the network; `read_input()` either returns every row with its verdict or raises `InputError`
for a file that cannot be used at all.
"""

from __future__ import annotations

import csv
import io
import re
from dataclasses import dataclass, field, replace
from pathlib import Path

from .dates import EtaParseError, ParsedEta, parse_eta

__all__ = [
    "COLUMN_LABELS",
    "MAX_HEADER_SEARCH_ROWS",
    "InputError",
    "InputFile",
    "InputRow",
    "read_input",
    "validate_input_path",
]

MAX_HEADER_SEARCH_ROWS = 50
_DELIMITERS = (",", ";", "\t", "|")
_DELIMITER_NAMES = {",": "comma", ";": "semicolon", "\t": "tab", "|": "pipe"}

# Column roles and the header names accepted for them, compared after casefold() with everything that is not a
# letter or digit removed ("Invoice No." -> "invoiceno").
_ALIASES: dict[str, frozenset[str]] = {
    "invoice": frozenset({"invoiceno", "invoicenumber", "invoicenum", "invoice"}),
    "eta": frozenset({"eta"}),
    "customer": frozenset({"customer", "customername"}),
    "carrier": frozenset({"carrier"}),
    "sailing": frozenset({"sailing"}),
}
_REQUIRED = ("invoice", "eta")
COLUMN_LABELS = {"invoice": "Invoice No.", "customer": "Customer", "carrier": "Carrier", "sailing": "Sailing",
                 "eta": "ETA"}
_EXPECTED_HEADER = "Invoice No., Customer, Carrier, Sailing, ETA"
_NOT_ALNUM = re.compile(r"[\W_]+", re.UNICODE)
_EXCEL_TEXT_WRAPPER = re.compile(r'^="(.*)"$', re.DOTALL)
_INVISIBLE = re.compile("[\u200b\u200c\u200d\u2060\ufeff]")      # zero-width characters and stray BOMs

NO_ETA_REASON = "no ETA given"
# What people type into a date column when there is no date yet: the same as an empty cell.
_NO_ETA_TEXTS = frozenset({"tbd", "tba", "tbc", "n/a", "na", "none", "unknown", "pending", "-", "--", "---", "?"})
_WORD = re.compile(r"[a-z0-9]+")


class InputError(Exception):
    """The input file cannot be used at all (missing, not a CSV, no header row, unreadable)."""


@dataclass(frozen=True, slots=True)
class InputRow:
    """One data row. `line_no` is the row number Excel shows for it.

    Exactly one of these holds: `problem` is set (the row cannot be processed and counts as failed), `skip_reason`
    is set (nothing to do for it, by design), or `eta` is set (the row is to be applied).
    """

    line_no: int
    invoice_no: str
    customer: str = ""
    carrier: str = ""
    sailing: str = ""
    eta_text: str = ""
    eta: ParsedEta | None = None
    problem: str | None = None
    skip_reason: str | None = None

    @property
    def actionable(self) -> bool:
        return self.eta is not None and self.problem is None and self.skip_reason is None


@dataclass(frozen=True, slots=True)
class InputFile:
    path: Path
    encoding: str
    delimiter: str
    header_line: int
    rows: tuple[InputRow, ...]
    notes: tuple[str, ...] = field(default_factory=tuple)


def validate_input_path(path: Path) -> None:
    """The input must exist, be a file and end in .csv (any case) - the same three checks as the eta tool."""
    if not path.exists():
        raise InputError(f"Input file not found: {path}")
    if not path.is_file():
        raise InputError(f"Input path is not a file: {path}")
    if path.suffix.lower() != ".csv":
        raise InputError(f"Input file must be a .csv file: {path} (in Excel: File > Save As > CSV)")


def _decode(data: bytes) -> tuple[str, str]:
    """(text, encoding name). UTF-8 (with or without BOM) first; Excel's plain "CSV (Comma delimited)" on Windows
    is Windows-1252, so that is the fallback. Only invoice numbers and dates decide what is written, and those are
    plain ASCII in every one of these encodings."""
    if data.startswith((b"\xff\xfe", b"\xfe\xff")):
        try:
            return data.decode("utf-16"), "UTF-16"
        except UnicodeDecodeError as exc:
            raise InputError(f"the file looks like UTF-16 text but cannot be decoded ({exc.reason})") from exc
    try:
        return data.decode("utf-8-sig"), "UTF-8"
    except UnicodeDecodeError:
        pass
    try:
        return data.decode("cp1252"), "Windows-1252"
    except UnicodeDecodeError:
        return data.decode("latin-1"), "Latin-1"


def _cell(value: str) -> str:
    """A cell as Excel shows it: trimmed (non-breaking spaces too), without the invisible characters that ride
    along when text is pasted from a web page, and without an `="..."` text wrapper."""
    text = _INVISIBLE.sub("", value.replace("\u00a0", " ")).strip()
    wrapped = _EXCEL_TEXT_WRAPPER.match(text)
    if wrapped:
        text = wrapped.group(1).replace('""', '"').strip()
    return text


def _normalized(name: str) -> str:
    return _NOT_ALNUM.sub("", name.casefold())


def _mentions_eta(cell: str) -> bool:
    """`New ETA`, `ETA-Date`, `Updated E.T.A.` - but not `Retailer` or `Beta Code`."""
    lowered = cell.casefold()
    return "eta" in _WORD.findall(lowered) or "eta" in {_normalized(word) for word in lowered.split()}


def _header_columns(cells: list[str]) -> dict[str, int] | str | None:
    """The role -> column index map if `cells` is the header row; an error text if it is a header this program
    must not guess about; None if it is not a header row."""
    found: dict[str, list[int]] = {}
    for index, cell in enumerate(cells):
        name = _normalized(cell)
        for role, aliases in _ALIASES.items():
            if name in aliases:
                found.setdefault(role, []).append(index)
    # "New ETA", "Old ETA", "ETA Date": a column about the ETA that is not named ETA. With one of those around,
    # taking the right column would be a guess - and the wrong one writes old dates over newer ones.
    similar = [cell for cell in cells if _mentions_eta(cell) and _normalized(cell) not in _ALIASES["eta"]]
    if "invoice" in found and similar:
        names = ", ".join(repr(cell) for cell in similar)
        if "eta" in found:
            return (f"the header row has an ETA column and also {names} - keep only the column with the new ETA, "
                    "named ETA")
        return f"the header row has no column named ETA, only {names} - name the column with the new ETA: ETA"
    if any(role not in found for role in _REQUIRED):
        return None
    for role in _ALIASES:
        positions = found.get(role, [])
        if len(positions) > 1:
            names = ", ".join(repr(cells[i]) for i in positions)
            return (f"the header row has more than one {COLUMN_LABELS[role]} column ({names}) - "
                    "keep one of them")
    return {role: positions[0] for role, positions in found.items()}


def _records(text: str, delimiter: str) -> list[list[str]]:
    reader = csv.reader(io.StringIO(text, newline=""), delimiter=delimiter)
    return [[_cell(c) for c in record] for record in reader]


def _find_header(text: str) -> tuple[str, list[list[str]], int, dict[str, int]]:
    """(delimiter, all records, index of the header record, role -> column index)."""
    first_seen: list[str] | None = None
    for delimiter in _DELIMITERS:
        try:
            records = _records(text, delimiter)
        except csv.Error as exc:
            raise InputError(f"the file could not be read as CSV: {exc}") from exc
        seen = 0
        for index, cells in enumerate(records):
            if not any(cells):
                continue
            if first_seen is None:
                first_seen = cells
            seen += 1
            columns = _header_columns(cells)
            if isinstance(columns, str):
                raise InputError(f"row {index + 1}: {columns}")
            if columns is not None:
                return delimiter, records, index, columns
            if seen >= MAX_HEADER_SEARCH_ROWS:
                break
    if first_seen is None:
        raise InputError("the file is empty")
    shown = ", ".join(repr(c) for c in first_seen[:8])
    raise InputError(
        f"no header row found. The file needs a row with the column names {_EXPECTED_HEADER} "
        f"(at least Invoice No. and ETA, spelled like that) above the data. The first row of the file is: {shown}")


def _get(cells: list[str], index: int | None) -> str:
    return cells[index] if index is not None and index < len(cells) else ""


def _parse_row(line_no: int, cells: list[str], columns: dict[str, int]) -> InputRow | None:
    invoice_no = _get(cells, columns["invoice"])
    eta_text = _get(cells, columns["eta"])
    row = InputRow(
        line_no=line_no,
        invoice_no=invoice_no,
        customer=_get(cells, columns.get("customer")),
        carrier=_get(cells, columns.get("carrier")),
        sailing=_get(cells, columns.get("sailing")),
        eta_text=eta_text,
    )
    if not invoice_no and not eta_text:
        return None                                    # separator, subtotal or note rows: nothing to act on
    if not eta_text or eta_text.casefold().strip(". ") in _NO_ETA_TEXTS:
        return replace(row, skip_reason=NO_ETA_REASON)
    if not invoice_no:
        return replace(row, problem="the invoice number is missing")
    try:
        return replace(row, eta=parse_eta(eta_text))
    except EtaParseError as exc:
        return replace(row, problem=f"ETA: {exc}")


def _mark_duplicates(rows: list[InputRow]) -> list[InputRow]:
    """Rows naming the same invoice (compared without case, as QuickBooks does): identical ETAs are applied once,
    different ETAs are a contradiction nobody should guess at - none of them is applied."""
    groups: dict[str, list[int]] = {}
    for index, row in enumerate(rows):
        if row.actionable:
            groups.setdefault(row.invoice_no.casefold(), []).append(index)
    result = list(rows)
    for indexes in groups.values():
        if len(indexes) < 2:
            continue
        values = {eta.value for eta in (rows[i].eta for i in indexes) if eta is not None}
        lines = ", ".join(str(rows[i].line_no) for i in indexes)
        if len(values) > 1:
            for i in indexes:
                result[i] = replace(
                    rows[i], eta=None,
                    problem=f"invoice {rows[i].invoice_no} has different ETAs in this file (rows {lines}) - "
                            "nothing was updated for it; keep one row")
        else:
            first = rows[indexes[0]].line_no
            for i in indexes[1:]:
                result[i] = replace(rows[i], eta=None, skip_reason=f"duplicate of row {first}")
    return result


def read_input(path: Path) -> InputFile:
    """Read and judge every row of the input file (see the module docstring). Raises InputError for a file that
    cannot be used at all."""
    path = Path(path)
    validate_input_path(path)
    try:
        data = path.read_bytes()
    except OSError as exc:
        raise InputError(f"Input file {path} cannot be read: {exc}") from exc
    try:
        text, encoding = _decode(data)
        if "\x00" in text:
            raise InputError("the file is not a text file (is it an Excel workbook saved with a .csv name?)")
        delimiter, records, header_index, columns = _find_header(text)
    except InputError as exc:
        raise InputError(f"Input file {path}: {exc}") from exc

    notes: list[str] = []
    if encoding != "UTF-8":
        notes.append(f"the file is not UTF-8; it was read as {encoding}")
    if delimiter != ",":
        notes.append(f"columns are separated by {_DELIMITER_NAMES[delimiter]}s")
    titles = sum(1 for cells in records[:header_index] if any(cells))
    if titles:
        notes.append(f"{titles} row(s) above the header row were ignored")
    missing = [COLUMN_LABELS[role] for role in ("customer", "carrier", "sailing") if role not in columns]
    if missing:
        notes.append(f"no {' / '.join(missing)} column (not needed for the update)")

    rows: list[InputRow] = []
    for index in range(header_index + 1, len(records)):
        if _header_columns(records[index]) == columns:
            continue                                   # the header again (a report printed over several pages)
        row = _parse_row(index + 1, records[index], columns)
        if row is not None:
            rows.append(row)
    return InputFile(path=path, encoding=encoding, delimiter=delimiter, header_line=header_index + 1,
                     rows=tuple(_mark_duplicates(rows)), notes=tuple(notes))
