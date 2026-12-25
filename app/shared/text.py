"""Rules for user-entered names and labels."""

import unicodedata
from typing import Annotated

from pydantic import AfterValidator

# Control (Cc) and invisible format (Cf, e.g. zero-width or bidi override) characters.
_FORBIDDEN_CATEGORIES = frozenset({"Cc", "Cf"})


def has_forbidden_characters(value: str) -> bool:
    return any(unicodedata.category(char) in _FORBIDDEN_CATEGORIES for char in value)


def _printable(value: str) -> str:
    if has_forbidden_characters(value):
        raise ValueError("must not contain control or invisible characters")
    return value


# Use with Field(min_length=..., max_length=...); RequestSchema already trims whitespace.
PrintableText = Annotated[str, AfterValidator(_printable)]


def _multiline(value: str) -> str:
    # Line breaks and tabs are allowed in messages; other control characters are not.
    if has_forbidden_characters(value.replace("\r\n", "\n").replace("\n", "").replace("\t", "")):
        raise ValueError("must not contain control or invisible characters")
    return value.replace("\r\n", "\n")


# Longer text such as support messages: like PrintableText, but keeps line breaks.
MultilineText = Annotated[str, AfterValidator(_multiline)]
