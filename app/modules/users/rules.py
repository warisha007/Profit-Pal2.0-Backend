"""Rules for account fields, shared by request schemas and account provisioning."""

from app.shared.text import has_forbidden_characters

DISPLAY_NAME_MAX_LENGTH = 120


def display_name_from_provider(name: str | None) -> str | None:
    """The sign-up name in a token comes from user-editable metadata, so anyone can put anything
    there. Keep it only if it meets the rules for names set in ProfitPal; otherwise the account
    starts without one and the user can set it in Settings."""
    if name is None or len(name) > DISPLAY_NAME_MAX_LENGTH or has_forbidden_characters(name):
        return None
    return name
