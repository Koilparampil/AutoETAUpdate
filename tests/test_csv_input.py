"""csv_input.read_input: forgiving about the file format, strict about what a row means."""

from __future__ import annotations

import re
from pathlib import Path

import pytest

from auto_eta_update.csv_input import InputError, InputFile, InputRow, read_input

HEADER = "Invoice No.,Customer,Carrier,Sailing,ETA\r\n"


def read(tmp_path: Path, content: str | bytes, name: str = "eta.csv") -> InputFile:
    path = tmp_path / name
    path.write_bytes(content if isinstance(content, bytes) else content.encode("utf-8"))
    return read_input(path)


def summary(row: InputRow) -> tuple[int, str, str | None, str | None, str | None]:
    return (row.line_no, row.invoice_no, row.eta.display() if row.eta else None, row.skip_reason, row.problem)


def test_plain_file(tmp_path: Path) -> None:
    f = read(tmp_path, HEADER + "EBKG17208602,ACME IMPORTS,MSC,11/28/2026,12/25/2026\r\n"
                                '267546627 A,"Smith, Jones & Co",Maersk,12/1/2026,1/9/2027\r\n')
    assert (f.encoding, f.delimiter, f.header_line, f.notes) == ("UTF-8", ",", 1, ())
    first, second = f.rows
    assert (first.line_no, first.invoice_no, first.customer, first.carrier, first.sailing, first.eta_text) == (
        2, "EBKG17208602", "ACME IMPORTS", "MSC", "11/28/2026", "12/25/2026")
    assert first.eta is not None and first.eta.display() == "2026-12-25" and first.actionable
    assert (second.line_no, second.invoice_no, second.customer) == (3, "267546627 A", "Smith, Jones & Co")
    assert second.eta is not None and second.eta.display() == "2027-01-09"


def test_row_verdicts(tmp_path: Path) -> None:
    f = read(tmp_path, HEADER
             + "EBKG17208602,ACME,MSC,,12/25/2026\r\n"          # 2 ok
             + ",,,,\r\n"                                        # 3 blank: ignored
             + "\r\n"                                            # 4 empty line: ignored
             + "NAM1234567 C,Delta,CMA,,\r\n"                    # 5 no ETA: skipped, not a failure
             + ",Orphan,,,1/2/2027\r\n"                          # 6 ETA without invoice number
             + "EBKG00000001,Bad,MSC,,25/12/2026\r\n"            # 7 day-first date
             + ",Just a note,,,\r\n")                            # 8 neither invoice nor ETA: ignored
    assert [summary(r) for r in f.rows] == [
        (2, "EBKG17208602", "2026-12-25", None, None),
        (5, "NAM1234567 C", None, "no ETA given", None),
        (6, "", None, None, "the invoice number is missing"),
        (7, "EBKG00000001", None, None, f.rows[3].problem),
    ]
    assert f.rows[3].problem is not None and "not a month-first date" in f.rows[3].problem
    assert [r.actionable for r in f.rows] == [True, False, False, False]


@pytest.mark.parametrize("cell", ["TBD", "tba", "N/A", "n/a", "-", "--", "?", "Pending", "TBC.", "unknown"])
def test_no_date_yet_is_the_same_as_an_empty_cell(tmp_path: Path, cell: str) -> None:
    (row,) = read(tmp_path, HEADER + f"EBKG17208602,ACME,MSC,x,{cell}\r\n").rows
    assert (row.skip_reason, row.problem, row.eta_text) == ("no ETA given", None, cell)


@pytest.mark.parametrize("cell", ["#VALUE!", "=TODAY()", "soon", "week 51"])
def test_other_text_in_the_eta_cell_is_a_problem(tmp_path: Path, cell: str) -> None:
    (row,) = read(tmp_path, HEADER + f"EBKG17208602,ACME,MSC,x,{cell}\r\n").rows
    assert row.skip_reason is None and row.problem is not None and "could not read" in row.problem


def test_a_header_repeated_further_down_is_not_a_data_row(tmp_path: Path) -> None:
    f = read(tmp_path, HEADER + "A1,,,,12/25/2026\r\n" + HEADER + "A2,,,,12/26/2026\r\n")
    assert [(r.line_no, r.invoice_no) for r in f.rows] == [(2, "A1"), (4, "A2")]


def test_mac_line_endings_and_an_excel_separator_line(tmp_path: Path) -> None:
    f = read(tmp_path, HEADER.replace("\r\n", "\r") + "A1,,,,12/25/2026\rA2,,,,12/26/2026\r")
    assert [(r.line_no, r.invoice_no) for r in f.rows] == [(2, "A1"), (3, "A2")]
    f = read(tmp_path, "sep=;\nInvoice No.;Customer;Carrier;Sailing;ETA\nA1;Smith, Jones;MSC;x;12/25/2026\n")
    assert (f.delimiter, f.header_line, f.rows[0].customer) == (";", 2, "Smith, Jones")


def test_title_rows_column_order_and_extra_columns(tmp_path: Path) -> None:
    """A report export: title rows above the header, columns in another order, columns this program ignores."""
    f = read(tmp_path, "My Company LLC\r\nOpen invoices\r\n\"As of December 14, 2026\"\r\n\r\n"
                       "Customer,Invoice No,ETA,Notes,Sailing\r\n"
                       "ACME,EBKG17208602,12/25/2026,note,MSC ANNA\r\n"
                       '"Monday, Dec 14, 2026 10:22 AM",,,,\r\n')
    assert f.header_line == 5
    assert "3 row(s) above the header row were ignored" in f.notes
    assert "no Carrier column (not needed for the update)" in f.notes
    (row,) = f.rows                                      # the footer line names no invoice and no ETA
    assert (row.line_no, row.invoice_no, row.customer, row.carrier, row.sailing) == (
        6, "EBKG17208602", "ACME", "", "MSC ANNA")


@pytest.mark.parametrize("header", [
    "Invoice No.,Customer,Carrier,Sailing,ETA", "invoice no,customer,carrier,sailing,eta",
    "INVOICE NO.,CUSTOMER,CARRIER,SAILING,ETA", " Invoice No. , Customer , Carrier , Sailing , ETA ",
    "Invoice Number,Customer,Carrier,Sailing,E.T.A.", "Invoice #,Customer Name,Carrier,Sailing,Eta",
    "Invoice,ETA",
])
def test_header_names_are_matched_loosely(tmp_path: Path, header: str) -> None:
    columns = header.count(",") + 1
    data = "EBKG17208602,ACME,MSC,x,12/25/2026" if columns == 5 else "EBKG17208602,12/25/2026"
    (row,) = read(tmp_path, f"{header}\r\n{data}\r\n").rows
    assert row.invoice_no == "EBKG17208602" and row.eta is not None and row.eta.display() == "2026-12-25"


@pytest.mark.parametrize(("header", "message"), [
    ("Invoice No.,ETA,New ETA", "has an ETA column and also 'New ETA'"),
    ("Invoice No.,Old ETA,ETA", "has an ETA column and also 'Old ETA'"),
    ("Invoice No.,ETA Date", "has no column named ETA, only 'ETA Date'"),
    ("Invoice No.,New ETA", "has no column named ETA, only 'New ETA'"),
    ("Invoice No.,Updated E.T.A.,ETA (old)", "has no column named ETA, only 'Updated E.T.A.', 'ETA (old)'"),
])
def test_a_column_that_only_looks_like_the_eta_column_is_never_guessed_at(tmp_path: Path, header: str,
                                                                         message: str) -> None:
    """"ETA" next to "New ETA": taking the wrong one would write old dates over newer ones."""
    with pytest.raises(InputError, match=re.escape(message)):
        read(tmp_path, f"{header}\r\nEBKG17208602,12/1/2026,12/25/2026\r\n")


def test_words_that_merely_contain_the_letters_eta_are_other_columns(tmp_path: Path) -> None:
    (row,) = read(tmp_path, "Invoice No.,Retailer,Beta Code,ETA\r\nEBKG17208602,a,b,12/25/2026\r\n").rows
    assert row.eta is not None and row.eta.display() == "2026-12-25"


def test_no_header_row_is_refused(tmp_path: Path) -> None:
    """Without the column names nobody knows which date is the ETA: nothing is guessed from the position."""
    with pytest.raises(InputError, match="no header row found") as info:
        read(tmp_path, "EBKG17208602,ACME,MSC,11/28/2026,12/25/2026\r\n")
    assert "Invoice No., Customer, Carrier, Sailing, ETA" in str(info.value)
    assert "'EBKG17208602'" in str(info.value)


@pytest.mark.parametrize(("header", "which"), [
    ("Invoice No.,ETA,Customer,ETA", "ETA"), ("Invoice No.,Invoice Number,ETA", "Invoice No."),
    ("Invoice No.,Customer,Customer Name,ETA", "Customer"),
])
def test_two_columns_with_the_same_meaning_are_refused(tmp_path: Path, header: str, which: str) -> None:
    with pytest.raises(InputError, match=f"more than one {which} column"):
        read(tmp_path, f"{header}\r\nX1,12/25/2026,a,12/26/2026\r\n")


@pytest.mark.parametrize(("content", "message"), [
    ("", "the file is empty"),
    ("\r\n\r\n", "the file is empty"),
    ("Invoice No.,Customer\r\nX,Y\r\n", "no header row found"),          # no ETA column
    ("Customer,ETA\r\nX,12/25/2026\r\n", "no header row found"),         # no invoice column
])
def test_unusable_files(tmp_path: Path, content: str, message: str) -> None:
    with pytest.raises(InputError, match=message):
        read(tmp_path, content)


def test_path_checks(tmp_path: Path) -> None:
    with pytest.raises(InputError, match="Input file not found"):
        read_input(tmp_path / "missing.csv")
    with pytest.raises(InputError, match="not a file"):
        read_input(tmp_path)
    (tmp_path / "eta.xlsx").write_text("x")
    with pytest.raises(InputError, match=r"must be a \.csv file"):
        read_input(tmp_path / "eta.xlsx")
    (tmp_path / "UPPER.CSV").write_text(HEADER + "A1,,,,12/25/2026\n")
    assert len(read_input(tmp_path / "UPPER.CSV").rows) == 1


def test_an_excel_workbook_renamed_to_csv_is_refused(tmp_path: Path) -> None:
    with pytest.raises(InputError, match="not a text file"):
        read(tmp_path, b"PK\x03\x04\x00\x00\x00\x00Invoice No.,ETA\x00\x00")


# ── encodings and separators ──
def test_utf8_with_bom(tmp_path: Path) -> None:
    f = read(tmp_path, (HEADER + "EBKG17208602,Café Zürich,MSC,x,12/25/2026\r\n").encode("utf-8-sig"))
    assert f.encoding == "UTF-8" and f.rows[0].customer == "Café Zürich" and f.notes == ()


def test_windows_1252_as_excel_writes_plain_csv(tmp_path: Path) -> None:
    f = read(tmp_path, (HEADER + "EBKG17208602,Café Zürich,MSC,x,12/25/2026\r\n").encode("cp1252"))
    assert f.encoding == "Windows-1252" and f.rows[0].customer == "Café Zürich"
    assert f.notes == ("the file is not UTF-8; it was read as Windows-1252",)


def test_utf16_tab_separated_as_excel_writes_unicode_text(tmp_path: Path) -> None:
    text = "Invoice No.\tCustomer\tCarrier\tSailing\tETA\r\nEBKG17208602\tCafé\tMSC\tx\t12/25/2026\r\n"
    f = read(tmp_path, text.encode("utf-16"))
    assert (f.encoding, f.delimiter) == ("UTF-16", "\t") and f.rows[0].customer == "Café"


@pytest.mark.parametrize(("delimiter", "name"), [(";", "semicolons"), ("\t", "tabs"), ("|", "pipes")])
def test_other_separators(tmp_path: Path, delimiter: str, name: str) -> None:
    text = delimiter.join(["Invoice No.", "Customer", "Carrier", "Sailing", "ETA"]) + "\n" + \
        delimiter.join(["EBKG17208602", "Smith, Jones", "MSC", "x", "25-Dec-2026"]) + "\n"
    f = read(tmp_path, text)
    assert f.delimiter == delimiter and f.notes == (f"columns are separated by {name}",)
    assert f.rows[0].customer == "Smith, Jones" and f.rows[0].eta is not None


def test_excel_text_wrappers_and_non_breaking_spaces(tmp_path: Path) -> None:
    f = read(tmp_path, HEADER + '="267546627",ACME,Maersk,x,="12/25/2026"\r\n'
                                "\u00a0EBKG17208602\u00a0,ACME,MSC,x,\u00a012/26/2026\r\n")
    assert [(r.invoice_no, r.eta.display() if r.eta else None) for r in f.rows] == [
        ("267546627", "2026-12-25"), ("EBKG17208602", "2026-12-26")]


def test_invisible_characters_from_pasted_text_do_not_change_an_invoice_number(tmp_path: Path) -> None:
    f = read(tmp_path, HEADER + "EBKG17208602\u200b,ACME,MSC,x,12/25/2026\u200b\r\n"
                                "\ufeff267546627,B,,x,12/26/2026\r\n")
    assert [(r.invoice_no, r.eta.display() if r.eta else None) for r in f.rows] == [
        ("EBKG17208602", "2026-12-25"), ("267546627", "2026-12-26")]


def test_cells_with_line_breaks_keep_excel_row_numbers(tmp_path: Path) -> None:
    f = read(tmp_path, HEADER + 'A1,"two\r\nlines",MSC,x,12/25/2026\r\nA2,ACME,MSC,x,12/26/2026\r\n')
    assert [(r.line_no, r.invoice_no) for r in f.rows] == [(2, "A1"), (3, "A2")]


def test_short_and_long_rows(tmp_path: Path) -> None:
    f = read(tmp_path, HEADER + "A1\r\nA2,ACME,MSC,x,12/25/2026,extra,cells\r\n")
    assert [summary(r) for r in f.rows] == [(2, "A1", None, "no ETA given", None),
                                            (3, "A2", "2026-12-25", None, None)]


# ── duplicates ──
def test_the_same_invoice_twice_with_the_same_eta_is_applied_once(tmp_path: Path) -> None:
    f = read(tmp_path, HEADER + "EBKG17208602,a,,,12/25/2026\r\nebkg17208602,b,,,12/25/2026 0:00\r\n"
                                "EBKG17208602,c,,,2026-12-25\r\n")
    assert [summary(r) for r in f.rows] == [
        (2, "EBKG17208602", "2026-12-25", None, None),
        (3, "ebkg17208602", None, "duplicate of row 2", None),
        (4, "EBKG17208602", None, "duplicate of row 2", None),
    ]


def test_the_same_invoice_with_different_etas_is_not_applied_at_all(tmp_path: Path) -> None:
    f = read(tmp_path, HEADER + "267546627,a,,,1/9/2027\r\nOTHER1,b,,,1/9/2027\r\n267546627,c,,,1/10/2027\r\n")
    first, other, third = f.rows
    assert other.actionable
    for row in (first, third):
        assert not row.actionable and row.eta is None
        assert row.problem == ("invoice 267546627 has different ETAs in this file (rows 2, 4) - nothing was "
                               "updated for it; keep one row")


def test_rows_without_an_eta_or_with_a_bad_one_do_not_count_as_duplicates(tmp_path: Path) -> None:
    f = read(tmp_path, HEADER + "A1,,,,\r\nA1,,,,12/25/2026\r\nA1,,,,nonsense\r\n")
    assert [(r.skip_reason, r.actionable, bool(r.problem)) for r in f.rows] == [
        ("no ETA given", False, False), (None, True, False), (None, False, True)]
