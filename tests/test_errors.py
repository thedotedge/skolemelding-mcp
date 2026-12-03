import json

import httpx
import pydantic
import pytest

from skolemelding_mcp.auth.portal import NotSignedIn
from skolemelding_mcp.config import InvalidArgument, InvalidSetting
from skolemelding_mcp.errors import BAD_DATA, INVALID_VALUE, NETWORK_ERROR, describe_error
from skolemelding_mcp.http import ResponseTooLarge

SECRET = "secret-token-12345678901"


def _status_error(code: int) -> httpx.HTTPStatusError:
    request = httpx.Request("GET", f"https://portal.example/api?token={SECRET}")
    response = httpx.Response(code, request=request, text=SECRET)
    return httpx.HTTPStatusError(SECRET, request=request, response=response)


def _validation_error() -> pydantic.ValidationError:
    class M(pydantic.BaseModel):
        x: int

    try:
        M.model_validate({"x": SECRET})
    except pydantic.ValidationError as exc:
        return exc
    raise AssertionError("unreachable")


@pytest.mark.parametrize(
    ("exc", "expected"),
    [
        (_status_error(503), "Skolemelding returned HTTP 503."),
        (httpx.ConnectError(SECRET), NETWORK_ERROR),
        (httpx.ReadTimeout(SECRET), NETWORK_ERROR),
        (httpx.DecodingError(SECRET), "Request to Skolemelding failed (DecodingError)."),
        (_validation_error(), BAD_DATA),
        (json.JSONDecodeError(SECRET, SECRET, 0), BAD_DATA),
        (InvalidArgument("since must be YYYY-MM-DD"), "since must be YYYY-MM-DD"),
        (InvalidSetting("SKOLEMELDING_TOKEN_STORE bad"), "SKOLEMELDING_TOKEN_STORE bad"),
        (ValueError(SECRET), INVALID_VALUE),
        (UnicodeDecodeError("utf-8", SECRET.encode(), 0, 1, SECRET), INVALID_VALUE),
        (ResponseTooLarge("Attachment too large"), "Attachment too large"),
    ],
)
def test_describe_error_is_secret_free(exc: BaseException, expected: str) -> None:
    text = describe_error(exc) or ""
    assert text == expected
    assert SECRET not in text


def test_describe_error_domain_and_unknown() -> None:
    assert "Not signed in" in (describe_error(NotSignedIn()) or "")
    assert describe_error(RuntimeError(SECRET)) is None
