"""Known errors mapped to short, secret-free messages.

Library errors can echo URLs, bodies or tokens, so only their type or HTTP status is shown.
"""

import json
from typing import Final

import httpx
import pydantic

from skolemelding_mcp.auth.portal import AuthError
from skolemelding_mcp.auth.relay import RelayError
from skolemelding_mcp.auth.store import StoreUnavailable
from skolemelding_mcp.children import ChildNotFound, ChildRequired
from skolemelding_mcp.config import InvalidArgument, InvalidSetting
from skolemelding_mcp.http import ForbiddenRequest, ResponseTooLarge

NETWORK_ERROR: Final = (
    "Could not reach Skolemelding (network error). Check your connection and try again."
)
BAD_DATA: Final = "Skolemelding returned data in an unexpected format."
INVALID_VALUE: Final = "An argument or a value from Skolemelding was invalid."

# Our errors: messages built from constants, safe to show.
_DOMAIN_ERRORS: Final = (
    AuthError,
    StoreUnavailable,
    ForbiddenRequest,
    ResponseTooLarge,
    RelayError,
    ChildRequired,
    ChildNotFound,
    InvalidArgument,
    InvalidSetting,
)
# Any other ValueError (int(), unicode decoding, ...) may quote its input: fixed text only.
KNOWN_ERRORS: Final = (*_DOMAIN_ERRORS, ValueError, httpx.HTTPError)


def describe_error(exc: BaseException) -> str | None:
    """None for unknown errors."""
    if isinstance(exc, pydantic.ValidationError | json.JSONDecodeError):
        return BAD_DATA  # their text may echo response data
    if isinstance(exc, httpx.HTTPStatusError):
        return f"Skolemelding returned HTTP {exc.response.status_code}."
    if isinstance(exc, httpx.TransportError):  # includes timeouts
        return NETWORK_ERROR
    if isinstance(exc, httpx.HTTPError):
        return f"Request to Skolemelding failed ({type(exc).__name__})."
    if isinstance(exc, _DOMAIN_ERRORS):
        return str(exc) or type(exc).__name__
    if isinstance(exc, ValueError):
        return INVALID_VALUE
    return None
