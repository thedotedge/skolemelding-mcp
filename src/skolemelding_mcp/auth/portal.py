"""Portal (skoleplattform) token endpoints: app-token exchange, login, refresh, device, logout.

Nothing here logs or puts into exception messages any token, code or response field. Only
HTTP status codes and *recognised* OAuth error codes (mapped to fixed messages) are surfaced.
"""

from dataclasses import dataclass
from typing import Final

import httpx

from skolemelding_mcp.config import Settings
from skolemelding_mcp.http import PortalHttp
from skolemelding_mcp.jsonutil import as_str, json_object

DEFAULT_EXPIRES_IN: Final = 1800
DEVICE_OS_VERSION: Final = "android|34"
_REJECTED_REFRESH: Final = frozenset({"invalid_refresh_token", "invalid_grant"})
# Recognised OAuth error codes -> fixed text. Anything else shows only the HTTP status.
OAUTH_ERRORS: Final[dict[str, str]] = {
    "invalid_grant": "the sign-in was rejected or has expired (invalid_grant)",
    "invalid_refresh_token": "the session is no longer valid (invalid_refresh_token)",
    "invalid_client": "the app client was rejected (invalid_client)",
    "unsupported_grant_type": "the sign-in method was rejected (unsupported_grant_type)",
    "invalid_request": "the sign-in request was rejected (invalid_request)",
    "access_denied": "access was denied (access_denied)",
    "server_error": "the server had an error (server_error)",
    "temporarily_unavailable": "the service is temporarily unavailable (temporarily_unavailable)",
}


def oauth_error(status: int, code: str, *, service: str = "Sign-in") -> str:
    """A fixed message for a recognised OAuth error code; otherwise only the HTTP status."""
    known = OAUTH_ERRORS.get(code)
    if known is None:
        return f"{service} failed (HTTP {status})."
    return f"{service} failed: {known}."


class AuthError(Exception):
    """Authentication failed. Messages never contain secrets."""


class NotSignedIn(AuthError):
    def __init__(self, reason: str = "Not signed in to Skolemelding.") -> None:
        super().__init__(
            f"{reason} Sign in with the `login` tool, or run `uvx skolemelding-mcp login` "
            "in a terminal."
        )


class AppVersionRejected(AuthError):
    def __init__(self, version: str) -> None:
        self.version = version
        super().__init__(
            f"The Skolemelding portal rejected app version {version}. Set "
            "SKOLEMELDING_APP_VERSION to the current version of the Skolemelding app "
            "and restart."
        )


@dataclass(frozen=True)
class PortalTokens:
    access_token: str
    refresh_token: str
    user_name: str
    expires_in: int = DEFAULT_EXPIRES_IN

    def __repr__(self) -> str:  # never print secrets (user_name is a national identity number)
        return f"PortalTokens(expires_in={self.expires_in})"


def _token_error(response: httpx.Response, settings: Settings, *, refreshing: bool) -> AuthError:
    data = json_object(response)
    code = as_str(data.get("error"))
    description = as_str(data.get("error_description"))
    if "no_dependants" in response.text:
        return AuthError(
            "The portal says this account has no linked children (no_dependants). "
            "Sign in with the parent account that has children registered in Skolemelding."
        )
    if "version" in f"{code} {description}".lower():
        return AppVersionRejected(settings.app_version)
    if refreshing and code in _REJECTED_REFRESH:
        return NotSignedIn("The Skolemelding session has expired.")
    return AuthError(oauth_error(response.status_code, code))


def _post_token(
    http: PortalHttp,
    settings: Settings,
    form: dict[str, str],
    *,
    refreshing: bool,
    known_user: str | None = None,
) -> PortalTokens:
    """POST /token. ``known_user`` (refresh only) stands in when the response omits userName."""
    response = http.request("POST", "/token", form=form)
    if response.status_code != 200:
        raise _token_error(response, settings, refreshing=refreshing)
    data = json_object(response)
    access = as_str(data.get("access_token"))
    refresh = as_str(data.get("refresh_token"))
    user = as_str(data.get("userName")) or known_user
    if not (access and refresh and user):
        raise AuthError("Portal token response is missing required fields.")
    expires = data.get("expires_in")
    expires_in = DEFAULT_EXPIRES_IN
    if isinstance(expires, int) and not isinstance(expires, bool) and expires > 0:
        expires_in = expires
    return PortalTokens(
        access_token=access,
        refresh_token=refresh,
        user_name=user,
        expires_in=expires_in,
    )


def portal_login(
    http: PortalHttp, settings: Settings, idporten_access_token: str, scope: str
) -> PortalTokens:
    response = http.request(
        "POST",
        "/api/exchange-app-token",
        json={"accessToken": idporten_access_token, "provider": "idporten"},
    )
    if response.status_code != 200:
        raise AuthError(f"Portal app-token exchange failed: HTTP {response.status_code}.")
    auth_code = as_str(json_object(response).get("authCode"))
    if not auth_code:
        raise AuthError("Portal app-token exchange returned no authCode.")
    form = {
        "grant_type": "password",
        "username": auth_code,
        "password": "code",
        "client_id": settings.portal_client_id,
        "app_version": settings.app_version,
        "scope": scope,
    }
    return _post_token(http, settings, form, refreshing=False)


def portal_refresh(
    http: PortalHttp, settings: Settings, refresh_token: str, user_name: str
) -> PortalTokens:
    form = {
        "grant_type": "refresh_token",
        "refresh_token": refresh_token,
        "client_id": settings.portal_client_id,
        "app_version": settings.app_version,
        "username": user_name,
    }
    return _post_token(http, settings, form, refreshing=True, known_user=user_name)


def register_device(http: PortalHttp, settings: Settings, bearer: str) -> None:
    """Register OS/app version for this login. Required before the first refresh works."""
    response = http.request(
        "POST",
        "/api/deviceinfo/save",
        bearer=bearer,
        json={"OsVersion": DEVICE_OS_VERSION, "AppVersion": settings.app_version},
    )
    if not response.is_success:
        raise AuthError(f"Portal device registration failed: HTTP {response.status_code}.")


def portal_logout(http: PortalHttp, bearer: str) -> None:
    response = http.request("POST", "/api/MyProfile/logout", bearer=bearer, json={})
    if not response.is_success:
        raise AuthError(f"Portal logout failed: HTTP {response.status_code}.")


def app_update_needed(
    http: PortalHttp, settings: Settings, bearer: str, *, version: str | None = None
) -> bool:
    """Whether the portal calls ``version`` (default: the current app version) outdated."""
    response = http.request(
        "GET",
        "/api/myprofile/AppUpdateNeeded",
        bearer=bearer,
        params={"version": settings.app_version if version is None else version},
    )
    if response.status_code != 200:
        raise AuthError(f"App version check failed: HTTP {response.status_code}.")
    return json_object(response).get("UpdateNeeded") is True
