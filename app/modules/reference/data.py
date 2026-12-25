"""Countries, timezones and per-country setup defaults.

Country names and each country's timezones come from the IANA tz database (the `tzdata`
package), so they update with it. Defaults are a curated starting point for the setup wizard;
users can change every value.
"""

import importlib.resources
from dataclasses import dataclass
from functools import cache
from zoneinfo import available_timezones


@dataclass(frozen=True, slots=True)
class RegionDefaults:
    currency: str | None
    timezone: str | None
    fiscal_year_start_month: int
    number_locale: str


# currency, timezone, fiscal-year start month, number locale
_CURATED: dict[str, tuple[str, str, int, str]] = {
    "PK": ("PKR", "Asia/Karachi", 7, "en-PK"),
    "IN": ("INR", "Asia/Kolkata", 4, "en-IN"),
    "BD": ("BDT", "Asia/Dhaka", 7, "en-IN"),
    "LK": ("LKR", "Asia/Colombo", 4, "en-LK"),
    "NP": ("NPR", "Asia/Kathmandu", 7, "en-NP"),
    "AF": ("AFN", "Asia/Kabul", 1, "en-AF"),
    "AE": ("AED", "Asia/Dubai", 1, "en-AE"),
    "SA": ("SAR", "Asia/Riyadh", 1, "en-SA"),
    "QA": ("QAR", "Asia/Qatar", 1, "en-QA"),
    "KW": ("KWD", "Asia/Kuwait", 1, "en-KW"),
    "BH": ("BHD", "Asia/Bahrain", 1, "en-BH"),
    "OM": ("OMR", "Asia/Muscat", 1, "en-OM"),
    "JO": ("JOD", "Asia/Amman", 1, "en-JO"),
    "EG": ("EGP", "Africa/Cairo", 7, "en-EG"),
    "TR": ("TRY", "Europe/Istanbul", 1, "tr-TR"),
    "GB": ("GBP", "Europe/London", 4, "en-GB"),
    "IE": ("EUR", "Europe/Dublin", 1, "en-IE"),
    "DE": ("EUR", "Europe/Berlin", 1, "de-DE"),
    "FR": ("EUR", "Europe/Paris", 1, "fr-FR"),
    "NL": ("EUR", "Europe/Amsterdam", 1, "nl-NL"),
    "ES": ("EUR", "Europe/Madrid", 1, "es-ES"),
    "IT": ("EUR", "Europe/Rome", 1, "it-IT"),
    "US": ("USD", "America/New_York", 1, "en-US"),
    "CA": ("CAD", "America/Toronto", 1, "en-CA"),
    "MX": ("MXN", "America/Mexico_City", 1, "es-MX"),
    "BR": ("BRL", "America/Sao_Paulo", 1, "pt-BR"),
    "AU": ("AUD", "Australia/Sydney", 7, "en-AU"),
    "NZ": ("NZD", "Pacific/Auckland", 4, "en-NZ"),
    "SG": ("SGD", "Asia/Singapore", 1, "en-SG"),
    "MY": ("MYR", "Asia/Kuala_Lumpur", 1, "en-MY"),
    "ID": ("IDR", "Asia/Jakarta", 1, "id-ID"),
    "PH": ("PHP", "Asia/Manila", 1, "en-PH"),
    "HK": ("HKD", "Asia/Hong_Kong", 4, "en-HK"),
    "JP": ("JPY", "Asia/Tokyo", 4, "ja-JP"),
    "CN": ("CNY", "Asia/Shanghai", 1, "zh-CN"),
    "NG": ("NGN", "Africa/Lagos", 1, "en-NG"),
    "KE": ("KES", "Africa/Nairobi", 7, "en-KE"),
    "GH": ("GHS", "Africa/Accra", 1, "en-GH"),
    "ZA": ("ZAR", "Africa/Johannesburg", 3, "en-ZA"),
}


def _tz_table(name: str) -> list[list[str]]:
    text = importlib.resources.files("tzdata").joinpath("zoneinfo", name).read_text("utf-8")
    return [line.split("\t") for line in text.splitlines() if line and not line.startswith("#")]


@cache
def country_names() -> dict[str, str]:
    return {row[0]: row[1] for row in _tz_table("iso3166.tab")}


@cache
def country_timezones() -> dict[str, list[str]]:
    zones: dict[str, list[str]] = {}
    for row in _tz_table("zone.tab"):
        zones.setdefault(row[0], []).append(row[2])
    return zones


@cache
def valid_timezones() -> frozenset[str]:
    return frozenset(available_timezones())


def is_country(code: str) -> bool:
    return code in country_names()


def is_timezone(name: str) -> bool:
    return name in valid_timezones()


def region_defaults(country: str) -> RegionDefaults:
    if curated := _CURATED.get(country):
        return RegionDefaults(*curated)
    zones = country_timezones().get(country, [])
    return RegionDefaults(
        currency=None,
        timezone=zones[0] if zones else None,
        fiscal_year_start_month=1,
        number_locale=f"en-{country}",
    )
