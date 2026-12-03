"""ID-porten OIDC: authorization request (PKCE S256), redirect parsing and code exchange."""

import base64
import hashlib
import secrets
from dataclasses import dataclass, field
from typing import Final
from urllib.parse import parse_qs, urlencode, urlsplit

from skolemelding_mcp.auth.portal import OAUTH_ERRORS, AuthError, oauth_error
from skolemelding_mcp.config import REDIRECT_URI, Settings
from skolemelding_mcp.http import PortalHttp
from skolemelding_mcp.jsonutil import as_str, json_object

SCOPE: Final = "openid profile"
REDIRECT_PREFIX: Final = f"{REDIRECT_URI}?"


@dataclass(frozen=True)
class AuthRequest:
    url: str = field(repr=False)  # carries the state and PKCE challenge
    state: str = field(repr=False)
    verifier: str = field(repr=False)
    token_endpoint: str = ""


def _discovery(http: PortalHttp, settings: Settings) -> tuple[str, str]:
    issuer = settings.idporten_issuer.rstrip("/")
    response = http.request("GET", f"{issuer}/.well-known/openid-configuration")
    if response.status_code != 200:
        raise AuthError(f"ID-porten discovery failed: HTTP {response.status_code}.")
    data = json_object(response)
    authz = data.get("authorization_endpoint")
    token = data.get("token_endpoint")
    if not (isinstance(authz, str) and authz.startswith("https://")):
        raise AuthError("ID-porten discovery has no authorization_endpoint.")
    if not (isinstance(token, str) and token.startswith("https://")):
        raise AuthError("ID-porten discovery has no token_endpoint.")
    return authz, token


def _challenge(verifier: str) -> str:
    digest = hashlib.sha256(verifier.encode("ascii")).digest()
    return base64.urlsafe_b64encode(digest).rstrip(b"=").decode("ascii")


def build_auth_request(http: PortalHttp, settings: Settings) -> AuthRequest:
    authz, token = _discovery(http, settings)
    verifier = secrets.token_urlsafe(64)[:96]
    state = secrets.token_urlsafe(24)
    params = {
        "response_type": "code",
        "client_id": settings.idporten_client_id,
        "redirect_uri": settings.redirect_uri,
        "scope": SCOPE,
        "code_challenge": _challenge(verifier),
        "code_challenge_method": "S256",
        "state": state,
        "ui_locales": "nb",
        "prompt": "login",
    }
    sep = "&" if "?" in authz else "?"
    return AuthRequest(
        url=f"{authz}{sep}{urlencode(params)}",
        state=state,
        verifier=verifier,
        token_endpoint=token,
    )


class StateMismatch(AuthError):
    """The redirect is malformed or not for this login attempt (possibly forged)."""


def parse_redirect(url: str, expected_state: str) -> str:
    """Return the authorization code from the app redirect URL, verifying ``state`` first.

    The URL must start with exactly ``com.cgi.oslomelding.foresatte://oauth?`` and carry
    exactly one ``state`` and exactly one of ``code`` / ``error``; anything else (including
    a matching ``state`` with neither) is a StateMismatch, which a waiting login ignores.
    ``state`` is checked before ``code``/``error``, so a forged ``...://oauth?error=...``
    link (which any web page can trigger) is rejected too.
    ID-porten's ``error_description`` is never surfaced, and ``error`` only when it is a
    recognised code.
    """
    text = url.strip()
    if not text.startswith(REDIRECT_PREFIX):
        raise StateMismatch("The URL is not a Skolemelding sign-in redirect.")
    try:
        query = parse_qs(urlsplit(text).query, keep_blank_values=True)
    except ValueError:
        raise StateMismatch("The redirect URL is malformed.") from None

    states = query.get("state", [])
    if len(states) != 1 or not secrets.compare_digest(
        states[0].encode("utf-8", "surrogateescape"), expected_state.encode()
    ):
        raise StateMismatch(
            "The redirect URL's state does not match this login attempt. Start the login again."
        )
    codes, errors = query.get("code", []), query.get("error", [])
    if len(codes) > 1 or len(errors) > 1 or (codes and errors):
        raise StateMismatch("The redirect URL is ambiguous. Start the login again.")
    if errors:
        if errors[0] in OAUTH_ERRORS:
            raise AuthError(f"ID-porten reported an error ({errors[0]})")
        raise AuthError("ID-porten reported an error.")
    if not codes or not codes[0]:
        raise StateMismatch("The redirect URL has no authorization code.")
    return codes[0]


def exchange_code(http: PortalHttp, settings: Settings, req: AuthRequest, code: str) -> str:
    """Exchange the authorization code at ID-porten (public client) for an access token."""
    if not req.token_endpoint:
        raise AuthError("The login request has no ID-porten token endpoint.")
    response = http.request(
        "POST",
        req.token_endpoint,
        form={
            "grant_type": "authorization_code",
            "code": code,
            "redirect_uri": settings.redirect_uri,
            "client_id": settings.idporten_client_id,
            "code_verifier": req.verifier,
        },
    )
    body = json_object(response)
    if response.status_code != 200:
        raise AuthError(oauth_error(response.status_code, as_str(body.get("error"))))
    token = body.get("access_token")
    if not isinstance(token, str) or not token:
        raise AuthError("ID-porten code exchange returned no access_token.")
    return token
