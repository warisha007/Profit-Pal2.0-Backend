"""CSV cells that are safe to open in Excel / Google Sheets.

A cell starting with = + - @ (or tab / carriage return) can run as a formula when the file is
opened ("CSV injection"), e.g. a counterparty named =HYPERLINK(...). Such cells get a leading
apostrophe, which spreadsheets show as plain text. Plain numbers like -150.50 are left alone.
"""

import csv
import io
import re
from collections.abc import Iterable

_FORMULA_START = ("=", "+", "-", "@", "\t", "\r")
_PLAIN_NUMBER = re.compile(r"-?\d+(\.\d+)?")


def safe_cell(value: object) -> str:
    text = "" if value is None else str(value)
    if text.startswith(_FORMULA_START) and not _PLAIN_NUMBER.fullmatch(text):
        return "'" + text
    return text


def to_csv(header: list[str], rows: Iterable[Iterable[object]]) -> str:
    out = io.StringIO()
    writer = csv.writer(out)
    writer.writerow(header)
    for row in rows:
        writer.writerow([safe_cell(value) for value in row])
    # A BOM so Excel opens UTF-8 (Urdu names, ₨) correctly.
    return "﻿" + out.getvalue()
