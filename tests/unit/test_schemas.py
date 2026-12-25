import pytest
from pydantic import ValidationError

from app.shared.schemas import MAX_PAGE_LIMIT, ApiSchema, Page, PageParams, RequestSchema


class _Item(ApiSchema):
    display_name: str


class _CreateRequest(RequestSchema):
    display_name: str


def test_responses_serialize_as_camel_case() -> None:
    assert _Item(display_name="A").model_dump(by_alias=True) == {"displayName": "A"}


def test_requests_reject_unknown_fields() -> None:
    with pytest.raises(ValidationError, match="extra"):
        _CreateRequest.model_validate({"displayName": "A", "ownerUserId": "someone-else"})


def test_requests_trim_whitespace() -> None:
    assert _CreateRequest.model_validate({"displayName": "  A  "}).display_name == "A"


def test_page_shape() -> None:
    page = Page[_Item](items=[_Item(display_name="A")], total=1, limit=50, offset=0)
    assert page.model_dump(by_alias=True) == {
        "items": [{"displayName": "A"}],
        "total": 1,
        "limit": 50,
        "offset": 0,
    }


def test_page_params_bounds() -> None:
    assert PageParams().limit == 50
    with pytest.raises(ValidationError):
        PageParams(limit=MAX_PAGE_LIMIT + 1)
    with pytest.raises(ValidationError):
        PageParams(offset=-1)
