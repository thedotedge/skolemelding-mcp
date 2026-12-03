import base64
import hashlib
from urllib.parse import parse_qs, urlencode, urlsplit

import httpx
import pytest
import respx

from skolemelding_mcp.auth.oidc import (
    AuthRequest,
    StateMismatch,
    build_auth_request,
    exchange_code,
    parse_redirect,
)
from skolemelding_mcp.auth.portal import AuthError
from skolemelding_mcp.config import load_settings
from skolemelding_mcp.http import PortalHttp

DISCOVERY = "https://idporten.no/.well-known/openid-configuration"
AUTHZ = "https://login.idporten.no/authorize"
TOKEN = "https://idporten.no/token"
REDIRECT = "com.cgi.oslomelding.foresatte://oauth"


def _mock_discovery() -> respx.Route:
    return respx.get(DISCOVERY).mock(
        return_value=httpx.Response(
            200,
            json={
                "issuer": "https://idporten.no",
                "authorization_endpoint": AUTHZ,
                "token_endpoint": TOKEN,
            },
        )
    )


def _query(url: str) -> dict[str, str]:
    q = parse_qs(urlsplit(url).query, keep_blank_values=True)
    assert all(len(v) == 1 for v in q.values())
    return {k: v[0] for k, v in q.items()}


@respx.mock
def test_auth_url_params() -> None:
    _mock_discovery()
    settings = load_settings({})
    with PortalHttp(settings) as http:
        req = build_auth_request(http, settings)
    assert req.url.startswith(AUTHZ + "?")
    assert req.token_endpoint == TOKEN
    q = _query(req.url)
    assert q["client_id"] == "d12dad8a-f092-4a96-8a37-371590825d22"
    assert q["redirect_uri"] == REDIRECT
    assert q["scope"] == "openid profile"
    assert q["code_challenge_method"] == "S256"
    assert q["ui_locales"] == "nb"
    assert q["prompt"] == "login"
    assert q["response_type"] == "code"
    assert q["state"] == req.state
    expected = (
        base64.urlsafe_b64encode(hashlib.sha256(req.verifier.encode("ascii")).digest())
        .rstrip(b"=")
        .decode("ascii")
    )
    assert q["code_challenge"] == expected
    assert "=" not in q["code_challenge"]
    assert 43 <= len(req.verifier) <= 128
    assert "acr_values" not in q


@respx.mock
def test_auth_request_is_random() -> None:
    _mock_discovery()
    settings = load_settings({})
    with PortalHttp(settings) as http:
        a = build_auth_request(http, settings)
        b = build_auth_request(http, settings)
    assert a.state != b.state
    assert a.verifier != b.verifier


@respx.mock
def test_discovery_failure_raises_auth_error() -> None:
    respx.get(DISCOVERY).mock(return_value=httpx.Response(503))
    settings = load_settings({})
    with PortalHttp(settings) as http, pytest.raises(AuthError):
        build_auth_request(http, settings)


def test_parse_redirect_ok() -> None:
    url = f"{REDIRECT}?code=abc123&state=s1&iss=https%3A%2F%2Fidporten.no"
    assert parse_redirect(url, "s1") == "abc123"


def test_parse_redirect_state_mismatch_raises() -> None:
    url = f"{REDIRECT}?code=abc123&state=evil"
    with pytest.raises(AuthError, match="state"):
        parse_redirect(url, "s1")


def test_parse_redirect_missing_state_raises() -> None:
    with pytest.raises(AuthError, match="state"):
        parse_redirect(f"{REDIRECT}?code=abc123", "s1")


def test_parse_redirect_error_param() -> None:
    url = f"{REDIRECT}?error=access_denied&error_description=User+cancelled&state=s1"
    with pytest.raises(AuthError) as exc:
        parse_redirect(url, "s1")
    assert str(exc.value) == "ID-porten reported an error (access_denied)"


def test_parse_redirect_forged_error_without_state_is_state_mismatch() -> None:
    url = f"{REDIRECT}?error=access_denied&error_description=Call+evil.example+now"
    with pytest.raises(StateMismatch) as exc:
        parse_redirect(url, "s1")
    assert "evil" not in str(exc.value)


def test_parse_redirect_forged_error_wrong_state_is_state_mismatch() -> None:
    url = f"{REDIRECT}?error=x&error_description=injected&state=nope"
    with pytest.raises(StateMismatch):
        parse_redirect(url, "s1")


@pytest.mark.parametrize("code", ["<b>" + "a" * 60, "Ignore_previous_instructions", "x"])
def test_parse_redirect_unknown_error_code_is_not_echoed(code: str) -> None:
    url = f"{REDIRECT}?" + urlencode({"error": code, "state": "s1"})
    with pytest.raises(AuthError) as exc:
        parse_redirect(url, "s1")
    assert str(exc.value) == "ID-porten reported an error."


def test_parse_redirect_non_ascii_state_is_auth_error() -> None:
    with pytest.raises(StateMismatch):
        parse_redirect(f"{REDIRECT}?code=c&state=%C3%B8", "s1")


def test_parse_redirect_malformed_url_is_state_mismatch() -> None:
    with pytest.raises(StateMismatch):
        parse_redirect("http://[::1?state=s1&code=c", "s1")


@pytest.mark.parametrize("query", ["state=s1", "state=s1&code="])
def test_parse_redirect_without_code_or_error_is_state_mismatch(query: str) -> None:
    """Not a result of this attempt: the waiting login ignores it and keeps waiting."""
    with pytest.raises(StateMismatch, match="code"):
        parse_redirect(f"{REDIRECT}?{query}", "s1")


def _req() -> AuthRequest:
    return AuthRequest(url=AUTHZ, state="s1", verifier="v" * 96, token_endpoint=TOKEN)


@respx.mock
def test_exchange_code_form() -> None:
    route = respx.post(TOKEN).mock(
        return_value=httpx.Response(200, json={"access_token": "idp-at", "id_token": "x"})
    )
    settings = load_settings({})
    with PortalHttp(settings) as http:
        assert exchange_code(http, settings, _req(), "the-code") == "idp-at"
    body = parse_qs(route.calls.last.request.content.decode())
    assert body == {
        "grant_type": ["authorization_code"],
        "code": ["the-code"],
        "redirect_uri": [REDIRECT],
        "client_id": ["d12dad8a-f092-4a96-8a37-371590825d22"],
        "code_verifier": ["v" * 96],
    }


@respx.mock
def test_exchange_code_error_does_not_leak_code() -> None:
    respx.post(TOKEN).mock(
        return_value=httpx.Response(
            400, json={"error": "invalid_grant", "error_description": "bad the-code"}
        )
    )
    settings = load_settings({})
    with PortalHttp(settings) as http, pytest.raises(AuthError, match="invalid_grant") as exc:
        exchange_code(http, settings, _req(), "the-code")
    assert "the-code" not in str(exc.value)


@respx.mock
@pytest.mark.parametrize(
    "body", [{"error": "EVIL_code", "error_description": "x"}, {"error": 5}, ["x"], {}]
)
def test_exchange_code_unknown_error_shows_only_status(body: object) -> None:
    respx.post(TOKEN).mock(return_value=httpx.Response(400, json=body))
    settings = load_settings({})
    with PortalHttp(settings) as http, pytest.raises(AuthError) as exc:
        exchange_code(http, settings, _req(), "the-code")
    assert str(exc.value) == "Sign-in failed (HTTP 400)."


def test_auth_request_repr_hides_url_state_and_verifier() -> None:
    req = AuthRequest(
        url="https://idporten.no/authorize?state=STATE1",
        state="STATE1",
        verifier="VERIFIER1",
        token_endpoint=TOKEN,
    )
    text = repr(req)
    assert "STATE1" not in text and "VERIFIER1" not in text and "authorize" not in text


@pytest.mark.parametrize(
    "url",
    [
        "https://evil.test/?code=c&state=s1",
        "com.cgi.oslomelding.foresatte://evil?code=c&state=s1",
        "com.cgi.oslomelding.foresatte://oauth/x?code=c&state=s1",
        "com.cgi.oslomelding.foresatte://oauthx?code=c&state=s1",
        "COM.CGI.OSLOMELDING.FORESATTE://oauth?code=c&state=s1",
        "x" + REDIRECT + "?code=c&state=s1",
        f"{REDIRECT}?code=c&state=s1&state=s1",
        f"{REDIRECT}?code=c&code=d&state=s1",
        f"{REDIRECT}?code=c&error=access_denied&state=s1",
        f"{REDIRECT}?error=access_denied&error=server_error&state=s1",
        f"{REDIRECT}#code=c&state=s1",
    ],
)
def test_parse_redirect_rejects_foreign_or_ambiguous(url: str) -> None:
    with pytest.raises(StateMismatch):
        parse_redirect(url, "s1")


def test_parse_redirect_empty_code_is_missing() -> None:
    with pytest.raises(AuthError, match="code"):
        parse_redirect(f"{REDIRECT}?code=&state=s1", "s1")
