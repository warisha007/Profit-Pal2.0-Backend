import io
import uuid
import zipfile
from datetime import date
from decimal import Decimal
from typing import Any

import pytest
from openpyxl import Workbook

from app.core.exceptions import UnprocessableError
from app.modules.categories.models import CategoryKind
from app.modules.exports.csv_safe import safe_cell, to_csv
from app.modules.imports.mapping import (
    CategoryInfo,
    Mapping,
    convert_row,
    duplicate_key,
    guess_date_order,
    parse_amount,
    parse_date,
    suggest_mapping,
)
from app.modules.imports.parsing import read_table


def test_csv_with_semicolons_bom_and_blank_lines() -> None:
    table = read_table(
        "﻿Date;Description;Amount\n\n01/11/2026;Rent;-5000\n02/11/2026;Sale;1200\n".encode()
    )
    assert table.headers == ["Date", "Description", "Amount"]
    assert table.rows == [(3, ["01/11/2026", "Rent", "-5000"]), (4, ["02/11/2026", "Sale", "1200"])]


def test_windows_encoded_csv_and_duplicate_headers() -> None:
    table = read_table("Name,Name,\nCafé,x,y\n".encode("cp1252"))
    assert table.headers == ["Name", "Name (2)", "Column 3"]
    assert table.rows[0][1][0] == "Café"


def test_xlsx_cells_become_text() -> None:
    workbook = Workbook()
    sheet = workbook.active
    sheet.append(["Date", "Amount", "Note"])
    sheet.append([date(2026, 11, 1), 1250.5, None])
    sheet.append([date(2026, 11, 2), 300.0, "=cmd"])
    buffer = io.BytesIO()
    workbook.save(buffer)
    table = read_table(buffer.getvalue())
    # Formulas are never evaluated: only saved values are read (none here, as openpyxl wrote it).
    assert table.rows == [(2, ["2026-11-01", "1250.5", ""]), (3, ["2026-11-02", "300", ""])]


@pytest.mark.parametrize(
    ("data", "message"),
    [
        (b"", "empty"),
        (b"Date,Amount\n", "no data rows"),
        (b"\xd0\xcf\x11\xe0 old excel", ".xls"),
        (b"PK\x03\x04 not really a zip", "couldn't be read"),
        (("a," * 60 + "\n1\n").encode(), "columns"),
        (b"h\n" + b"1\n" * 10_001, "10,000 rows"),
    ],
)
def test_bad_files_are_refused_with_a_reason(data: bytes, message: str) -> None:
    with pytest.raises(UnprocessableError, match=message):
        read_table(data)


def test_zip_bombs_are_refused() -> None:
    buffer = io.BytesIO()
    with zipfile.ZipFile(buffer, "w", zipfile.ZIP_DEFLATED) as archive:
        archive.writestr("xl/huge.xml", b"0" * (61 * 1024 * 1024))
    with pytest.raises(UnprocessableError, match="too large once unpacked"):
        read_table(buffer.getvalue())


@pytest.mark.parametrize(
    ("text", "expected"),
    [
        ("1,250.50", Decimal("1250.50")),
        ("(1,200)", Decimal(-1200)),
        ("Rs 500 Dr", Decimal(-500)),
        ("750 CR", Decimal(750)),
        ("-75", Decimal(-75)),
        ("120-", Decimal(-120)),
        ("₨ 99", Decimal(99)),
        ("", None),
    ],
)
def test_amounts(text: str, expected: Decimal | None) -> None:
    assert parse_amount(text) == expected


def test_not_an_amount() -> None:
    with pytest.raises(ValueError, match="abc"):
        parse_amount("abc")


def test_dates() -> None:
    assert guess_date_order(["05/11/2026", "13/11/2026"]) == "dmy"
    assert guess_date_order(["11/13/2026"]) == "mdy"
    assert guess_date_order(["2026-11-05"]) == "ymd"
    assert parse_date("05/11/2026", "dmy") == date(2026, 11, 5)
    assert parse_date("05/11/2026", "mdy") == date(2026, 5, 11)
    assert parse_date("2026-11-01 10:00:00 +0500", "dmy") == date(2026, 11, 1)  # Shopify
    assert parse_date("29 Nov 2026", "dmy") == date(2026, 11, 29)
    assert parse_date("31/02/2026", "dmy") is None


def test_suggested_mappings_and_presets() -> None:
    bank = suggest_mapping(["Txn Date", "Narration", "Withdrawal", "Deposit", "Balance"])
    assert (bank["amount_mode"], bank["debit_column"], bank["credit_column"]) == (
        "debit_credit",
        "Withdrawal",
        "Deposit",
    )
    shopify = suggest_mapping(["Name", "Created at", "Total", "Financial Status", "Billing Name"])
    assert (shopify["amount_mode"], shopify["amount_column"]) == ("income_only", "Total")


SALES = CategoryInfo(uuid.uuid4(), "Product sales", CategoryKind.INCOME, True)
PACKING = CategoryInfo(uuid.uuid4(), "Packaging", CategoryKind.COST_OF_SALES, True)
OTHER = CategoryInfo(uuid.uuid4(), "Other expenses", CategoryKind.EXPENSE, True)


def convert(cells: dict[str, str], **mapping: object) -> tuple[str, dict[str, Any], str | None]:
    base = {
        "date_column": "Date",
        "amount_mode": "signed",
        "amount_column": "Amount",
        "category_column": "Category",
        "default_income_category_id": SALES.id,
        "default_cost_category_id": OTHER.id,
    }
    result = convert_row(
        cells,
        Mapping.model_validate(base | mapping),
        date_order="dmy",
        currency="PKR",
        categories=[SALES, PACKING, OTHER],
        earliest=date(1990, 1, 1),
        latest=date(2027, 12, 31),
    )
    return result.status, result.parsed or {}, result.error


def test_rows_become_transactions_or_a_reason() -> None:
    status, parsed, _ = convert({"Date": "01/11/2026", "Amount": "-200", "Category": "packaging"})
    assert status == "valid"
    assert (parsed["kind"], parsed["amount"], parsed["category_name"]) == (
        "cost_of_sales",
        "200",
        "Packaging",
    )

    assert (
        convert({"Date": "01/11/2026", "Amount": "1500", "Category": ""})[1]["category_name"]
        == "Product sales"
    )
    assert (
        convert({"Date": "01/11/2026", "Amount": "10.555", "Category": ""})[2]
        == "PKR amounts can have at most 2 decimal places"
    )
    assert convert({"Date": "soon", "Amount": "10", "Category": ""})[2] == '"soon" is not a date'
    assert convert({"Date": "01/11/2026", "Amount": "", "Category": ""})[0] == "skipped"
    assert (
        convert({"Date": "01/11/2026", "Amount": "ten", "Category": ""})[2]
        == '"ten" is not an amount'
    )
    assert (
        convert({"Date": "01/11/2091", "Amount": "10", "Category": ""})[2]
        == "The date is too far in the past or future"
    )


def test_shopify_rows() -> None:
    preset = {
        "amount_mode": "income_only",
        "payment_column": "Status",
        "unpaid_values": ["pending"],
        "skip_values": ["refunded"],
    }
    assert (
        convert(
            {"Date": "2026-11-01", "Amount": "900", "Category": "", "Status": "pending"}, **preset
        )[1]["payment_status"]
        == "unpaid"
    )
    assert (
        convert(
            {"Date": "2026-11-01", "Amount": "900", "Category": "", "Status": "refunded"}, **preset
        )[0]
        == "skipped"
    )


def test_duplicate_key_ignores_case_spacing_and_trailing_zeros() -> None:
    a = {
        "occurred_on": "2026-11-01",
        "amount": "1200.50",
        "counterparty": "Ali  Traders",
        "description": "Rent",
    }
    b = {
        "occurred_on": "2026-11-01",
        "amount": "1200.5",
        "counterparty": "ali traders",
        "description": " rent ",
    }
    assert duplicate_key(a) == duplicate_key(b)


def test_csv_cells_cannot_become_formulas() -> None:
    assert safe_cell('=HYPERLINK("http://x")') == '\'=HYPERLINK("http://x")'
    assert safe_cell("@SUM(A1)") == "'@SUM(A1)"
    assert safe_cell("-150.50") == "-150.50"  # a plain number stays a number
    assert safe_cell(None) == ""
    assert to_csv(["a"], [["+cmd"]]).startswith("﻿a\r\n'+cmd")


def _xlsx(rows_by_sheet: list[list[list[Any]]], dimension: str | None = None) -> bytes:
    import re
    import zipfile

    from openpyxl import Workbook

    workbook = Workbook()
    workbook.remove(workbook.active)
    for index, rows in enumerate(rows_by_sheet):
        sheet = workbook.create_sheet(f"Sheet{index + 1}")
        for row in rows:
            sheet.append(row)
    buffer = io.BytesIO()
    workbook.save(buffer)
    if dimension is None:
        return buffer.getvalue()
    source = zipfile.ZipFile(io.BytesIO(buffer.getvalue()))
    out = io.BytesIO()
    with zipfile.ZipFile(out, "w") as archive:
        for item in source.infolist():
            data = source.read(item.filename)
            if item.filename.startswith("xl/worksheets/"):
                data = re.sub(
                    rb'<dimension ref="[^"]+"', f'<dimension ref="{dimension}"'.encode(), data
                )
            archive.writestr(item, data)
    return out.getvalue()


def test_xlsx_with_wrong_stored_size_reads_all_rows() -> None:
    rows: list[list[Any]] = [
        ["Date", "Description", "Amount"],
        *[["01/11/2026", f"Sale {i}", 100 + i] for i in range(5)],
    ]
    table = read_table(_xlsx([rows], dimension="A1"))
    assert table.headers == ["Date", "Description", "Amount"]
    assert len(table.rows) == 5


def test_title_lines_above_the_table_are_skipped() -> None:
    rows: list[list[Any]] = [
        ["Meezan Bank - Account Statement"],
        ["Account No:", "0123456"],
        [],
        ["Date", "Narration", "Debit", "Credit", "Balance"],
        ["01/11/2026", "Rent", 5000, None, 1000],
    ]
    table = read_table(_xlsx([rows]))
    assert table.headers == ["Date", "Narration", "Debit", "Credit", "Balance"]
    assert table.rows[0][0] == 5  # original line number kept for the error report


def test_cover_sheet_is_passed_over() -> None:
    cover: list[list[Any]] = [["Exported by MyBank"]]
    data: list[list[Any]] = [["Date", "Amount"], ["01/11/2026", 10]]
    assert read_table(_xlsx([cover, data])).headers == ["Date", "Amount"]
