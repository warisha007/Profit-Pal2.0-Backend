"""Reading uploaded CSV and Excel (.xlsx) files into a header row and text cells.

Hard limits keep a hostile or broken file from exhausting the server: file size, rows, columns,
cell length, and (for .xlsx, which is a zip) the total unpacked size. Excel files are opened in
read-only mode, and openpyxl uses defusedxml against XML entity attacks.
"""

import csv
import io
import re
import zipfile
from dataclasses import dataclass
from datetime import date, datetime, time
from typing import Any

from openpyxl import load_workbook

from app.core.exceptions import UnprocessableError

MAX_FILE_BYTES = 5 * 1024 * 1024
MAX_ROWS = 10_000
MAX_COLUMNS = 50
MAX_CELL_CHARS = 1000
HEADER_SEARCH_ROWS = 30
_NUMBER = re.compile(r"[-+]?[\d,]+(\.\d+)?")
MAX_UNZIPPED_BYTES = 60 * 1024 * 1024
_ZIP_SIGNATURE = b"PK\x03\x04"


@dataclass(frozen=True, slots=True)
class Table:
    headers: list[str]  # unique, non-empty
    rows: list[tuple[int, list[str]]]  # (line number in the file, cells), one cell per header


def _fail(message: str) -> UnprocessableError:
    return UnprocessableError(
        message, details=[{"field": "file", "message": message, "type": "invalid"}]
    )


def _cell_text(value: object) -> str:
    """Excel values as the text a person would type (dates as YYYY-MM-DD, no float noise)."""
    if value is None:
        return ""
    if isinstance(value, datetime):
        return value.date().isoformat() if value.time() == time.min else value.isoformat(sep=" ")
    if isinstance(value, date):
        return value.isoformat()
    if isinstance(value, float):
        return str(int(value)) if value.is_integer() else repr(value)
    return str(value)


def _unique_headers(raw: list[str]) -> list[str]:
    headers: list[str] = []
    for index, name in enumerate(raw, start=1):
        base = name.strip() or f"Column {index}"
        candidate, suffix = base, 2
        while candidate in headers:
            candidate, suffix = f"{base} ({suffix})", suffix + 1
        headers.append(candidate[:100])
    return headers


def _trim(cells: list[str]) -> list[str]:
    """Without trailing empty cells (Excel rows come padded to the column limit)."""
    end = len(cells)
    while end and not cells[end - 1].strip():
        end -= 1
    return cells[:end]


def _filled(cells: list[str]) -> int:
    return sum(1 for cell in cells if cell.strip())


def _header_index(rows: list[tuple[int, list[str]]]) -> int:
    """The first row, among the first few, that looks like column names: at least two names,
    half as many as the fullest row has, and no plain numbers (an account number line)."""
    window = rows[:HEADER_SEARCH_ROWS]
    widest = max(_filled(cells) for _, cells in window)
    for index, (_, cells) in enumerate(window):
        filled = _filled(cells)
        if (
            filled >= 2
            and filled * 2 >= widest
            and not any(_NUMBER.fullmatch(c.strip()) for c in cells)
        ):
            return index
    return 0


def _table(lines: list[tuple[int, list[str]]]) -> Table:
    lines = [(line, _trim(cells)) for line, cells in lines]
    rows = [
        (line, [cell.strip()[:MAX_CELL_CHARS] for cell in cells])
        for line, cells in lines
        if any(c.strip() for c in cells)
    ]
    if not rows:
        raise _fail("The file is empty.")
    # Bank statements often start with title lines (bank name, account number) above the table.
    start = _header_index(rows)
    (_, header_cells), *data = rows[start:]
    rows = rows[start:]
    # As wide as the widest row: a column with data but no header name becomes "Column N".
    width = max(len(cells) for _, cells in rows)
    if width > MAX_COLUMNS:
        raise _fail(f"The file has more than {MAX_COLUMNS} columns.")
    if len(data) > MAX_ROWS:
        raise _fail(f"The file has more than {MAX_ROWS:,} rows. Split it into smaller files.")
    if not data:
        raise _fail("The file has a header row but no data rows.")
    headers = _unique_headers(header_cells + [""] * (width - len(header_cells)))
    return Table(headers, [(line, (cells + [""] * width)[:width]) for line, cells in data])


def _read_csv(data: bytes) -> Table:
    for encoding in ("utf-8-sig", "cp1252"):
        try:
            text = data.decode(encoding)
            break
        except UnicodeDecodeError:
            continue
    else:  # pragma: no cover - cp1252 decodes almost anything
        raise _fail("The file's text encoding isn't supported. Save it as UTF-8 CSV.")
    if "\x00" in text:
        raise _fail("This doesn't look like a CSV file.")
    try:
        delimiter = csv.Sniffer().sniff(text[:8192], delimiters=",;\t|").delimiter
    except csv.Error:
        delimiter = ","
    reader = csv.reader(io.StringIO(text), delimiter=delimiter)
    lines: list[tuple[int, list[str]]] = []
    try:
        for line, cells in enumerate(reader, start=1):
            if len(lines) > MAX_ROWS + 1:
                raise _fail(
                    f"The file has more than {MAX_ROWS:,} rows. Split it into smaller files."
                )
            lines.append((line, cells[: MAX_COLUMNS + 1]))
    except csv.Error as error:
        raise _fail(f"The CSV file couldn't be read ({error}).") from None
    return _table(lines)


def _read_xlsx(data: bytes) -> Table:
    try:
        with zipfile.ZipFile(io.BytesIO(data)) as archive:
            if sum(info.file_size for info in archive.infolist()) > MAX_UNZIPPED_BYTES:
                raise _fail("The Excel file is too large once unpacked.")
        workbook = load_workbook(io.BytesIO(data), read_only=True, data_only=True)
    except zipfile.BadZipFile, KeyError, ValueError, OSError:
        raise _fail("The Excel file couldn't be read. Save it again as .xlsx or CSV.") from None
    try:
        sheets = [_read_sheet(sheet) for sheet in workbook.worksheets]
    finally:
        workbook.close()
    # The first sheet with a table; a cover or notes sheet before it is passed over.
    for lines in sheets:
        if sum(1 for _, cells in lines if any(c.strip() for c in cells)) >= 2:
            return _table(lines)
    return _table(sheets[0] if sheets else [])


def _read_sheet(sheet: Any) -> list[tuple[int, list[str]]]:
    # Many exporters store a wrong sheet size (often just "A1"), which read-only mode would
    # trust and stop after the first row; read what is actually there instead.
    sheet.reset_dimensions()
    lines: list[tuple[int, list[str]]] = []
    for line, values in enumerate(
        sheet.iter_rows(values_only=True, max_col=MAX_COLUMNS + 1), start=1
    ):
        if len(lines) > MAX_ROWS + 1:
            raise _fail(f"The file has more than {MAX_ROWS:,} rows. Split it into smaller files.")
        lines.append((line, [_cell_text(value) for value in values]))
    return lines


def read_table(data: bytes) -> Table:
    if not data:
        raise _fail("The file is empty.")
    if len(data) > MAX_FILE_BYTES:
        raise _fail(f"Files can be at most {MAX_FILE_BYTES // (1024 * 1024)} MB.")
    if data.startswith(_ZIP_SIGNATURE):
        return _read_xlsx(data)
    if data.startswith(b"\xd0\xcf\x11\xe0"):
        raise _fail("Old Excel files (.xls) aren't supported. Save it as .xlsx or CSV.")
    return _read_csv(data)
