"""Allowlisted HTTP client: the single chokepoint for every network call.

Read-only forever: anything not on ALLOWLIST raises ForbiddenRequest before sending. The
allowlist is checked twice: on the requested path, and on the final URL httpx built (scheme,
host, port, user info and the normalised path), so URL normalisation can't widen it. The
Bearer token only ever goes to the configured portal origin.

Responses are streamed with a byte cap per kind of endpoint and an overall deadline, so a
misbehaving server can't exhaust memory or hold a tool call forever.

httpx honours the standard proxy environment variables (``HTTPS_PROXY``, ``ALL_PROXY``,
``NO_PROXY``) and ``SSL_CERT_FILE``; that is deliberate (corporate proxies), and a proxy you
configure can see your traffic like any proxy can.
"""

import logging
import re
import time
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from types import TracebackType
from typing import Final
from urllib.parse import urlsplit

import httpx

from skolemelding_mcp.config import Settings, is_portal_host

logger = logging.getLogger("skolemelding_mcp.http")

TIMEOUT_SECONDS: Final = 30.0  # per connect/read/write operation
DEADLINE_SECONDS: Final = 120.0  # whole request, including reading the body
PLAY_DEADLINE_SECONDS: Final = 10.0
MAX_JSON_BYTES: Final = 10 * 1024 * 1024
MAX_ATTACHMENT_BYTES: Final = 50 * 1024 * 1024
MAX_PLAY_BYTES: Final = 2 * 1024 * 1024
_IDPORTEN_HOST: Final = "idporten.no"
_IDPORTEN: Final = f"https://{_IDPORTEN_HOST}"
_PLAY_HOST: Final = "play.google.com"
# The public Google Play page of the parent app, read only for app-version discovery.
PLAY_STORE_URL: Final = (
    f"https://{_PLAY_HOST}/store/apps/details?id=com.cgi.oslomelding.foresatte&hl=en"
)
BROWSER_USER_AGENT: Final = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36"
)
ATTACHMENT_LABEL: Final = "/globalassets/…"  # logged instead of a (server-chosen) file path


def _p(pattern: str) -> re.Pattern[str]:
    return re.compile(pattern, re.IGNORECASE)


# One attachment path segment: not empty, not "." or "..", no "/", "\\", "?", "#", and "%"
# only as an escape that is not an encoded ".", "/", "\\" or "%" (no double decoding tricks).
_SEGMENT: Final = r"(?!\.\.?(?:/|\Z))(?:[^/\\?#%]|%(?!2e|2f|5c|25)[0-9a-f]{2})+"
ATTACHMENT_PATTERN: Final = _p(rf"/globalassets/(?![^/]*:){_SEGMENT}(?:/{_SEGMENT})*")

# Matched with fullmatch against the target: the portal path (query/fragment stripped), the
# full URL without query for ID-porten, or the full URL *with* query for Google Play.
ALLOWLIST: Final[tuple[tuple[str, re.Pattern[str]], ...]] = (
    ("GET", _p(r"/api/v1/mobilesettings")),
    ("GET", _p(r"/api/MyProfile/GetChildInfo")),
    ("GET", _p(r"/api/MyProfile/GetChildsParent")),
    ("POST", _p(r"/api/messagesearchmobile/")),
    ("GET", _p(r"/api/message/GetMessageWithId")),
    ("GET", _p(r"/api/MyChildsTeachers")),
    ("GET", _p(r"/api/MyTeachers/GetTeachers")),
    ("GET", _p(r"/api/myprofile/AppUpdateNeeded")),
    # Attachments: validated segment by segment (see _SEGMENT); no ":" in the first segment
    # (a scheme) and no query string. Dots and colons inside a filename are fine.
    ("GET", ATTACHMENT_PATTERN),
    ("POST", _p(r"/api/exchange-app-token")),
    ("POST", _p(r"/token")),
    ("POST", _p(r"/api/deviceinfo/save")),
    ("POST", _p(r"/api/MyProfile/logout")),
    ("GET", _p(re.escape(f"{_IDPORTEN}/.well-known/openid-configuration"))),
    ("POST", _p(re.escape(f"{_IDPORTEN}/token"))),
    # Public web page, no auth: never sent with the Bearer token or any cookie.
    ("GET", _p(re.escape(PLAY_STORE_URL))),
)


class ForbiddenRequest(Exception):
    """Raised for any request that is not on the allowlist. Nothing was sent."""


class ResponseTooLarge(Exception):
    """The response body exceeded its size cap; it was not read further."""


@dataclass(frozen=True)
class _Target:
    kind: str  # "portal", "idporten" or "play"
    match: str  # what the allowlist is matched against
    url: str  # what is sent
    label: str  # what may be logged
    attachment: bool = False


def _allowed(verb: str, target: str) -> bool:
    return any(m == verb and pat.fullmatch(target) for m, pat in ALLOWLIST)


def _resolve(base_url: str, path: str) -> _Target:
    """Classify the request target or raise ForbiddenRequest. Messages never echo the path."""
    if path.startswith("/") and not path.startswith("//"):
        bare = re.split(r"[?#]", path, maxsplit=1)[0]
        attachment = bare.lower().startswith("/globalassets/") or bare.lower() == "/globalassets"
        if attachment and bare != path:
            raise ForbiddenRequest("Request blocked: attachment paths take no query string.")
        label = ATTACHMENT_LABEL if attachment else bare
        return _Target("portal", bare, base_url + path, label, attachment)
    if path.lower().startswith("https://"):
        parts = urlsplit(path)
        if (
            parts.hostname not in (_IDPORTEN_HOST, _PLAY_HOST)
            or parts.username is not None
            or parts.password is not None
            or parts.port is not None
        ):
            raise ForbiddenRequest("Request blocked: host not allowed.")
        if parts.hostname == _PLAY_HOST:
            if parts.fragment:
                raise ForbiddenRequest("Request blocked: fragment not allowed.")
            bare = f"https://{_PLAY_HOST}{parts.path}"
            return _Target("play", f"{bare}?{parts.query}", path, bare)
        bare = f"{_IDPORTEN}{parts.path}"
        return _Target("idporten", bare, path, bare)
    raise ForbiddenRequest("Request blocked: path not allowed.")


def _check_final(request: httpx.Request, target: _Target, verb: str, portal_host: str) -> None:
    """Re-check the URL httpx will actually send (after its own normalisation)."""
    url = request.url
    host = {"portal": portal_host, "idporten": _IDPORTEN_HOST, "play": _PLAY_HOST}[target.kind]
    if (
        url.scheme != "https"
        or url.host != host
        or (target.kind == "portal" and not is_portal_host(host))
        or url.port is not None
        or url.userinfo
        or url.fragment
    ):
        raise ForbiddenRequest("Request blocked: final URL is not on the allowlist.")
    raw_path = url.raw_path.decode("ascii")
    path, _, query = raw_path.partition("?")
    if target.kind == "portal":
        final = path
        if target.attachment and query:
            raise ForbiddenRequest("Request blocked: attachment paths take no query string.")
    elif target.kind == "play":
        final = f"https://{host}{path}?{query}"
    else:
        final = f"https://{host}{path}"
    if not _allowed(verb, final):
        raise ForbiddenRequest("Request blocked: final URL is not on the allowlist.")


def _origin_host(base_url: str) -> str:
    return (urlsplit(base_url).hostname or "").lower()


class PortalHttp:
    def __init__(
        self,
        settings: Settings,
        transport: httpx.BaseTransport | None = None,
        *,
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        self._base_url = settings.base_url.rstrip("/")
        self._portal_host = _origin_host(self._base_url)
        self._user_agent = settings.user_agent
        self._transport = transport
        self._clock = clock
        self._client = httpx.Client(transport=transport, timeout=TIMEOUT_SECONDS)

    def request(
        self,
        method: str,
        path: str,
        *,
        bearer: str | None = None,
        params: Mapping[str, str] | None = None,
        json: object = None,
        form: Mapping[str, str] | None = None,
    ) -> httpx.Response:
        verb = method.upper()
        target = _resolve(self._base_url, path)
        if not _allowed(verb, target.match):
            raise ForbiddenRequest(f"Request blocked: {verb} to this path is not on the allowlist.")
        started = self._clock()
        if target.kind == "play":
            if bearer is not None or params or json is not None or form is not None:
                raise ForbiddenRequest("Request blocked: a public page takes no token or body.")
            response = self._public_get(target)
        else:
            if bearer is not None and target.kind != "portal":
                raise ForbiddenRequest("Request blocked: the token only goes to the portal.")
            headers = {"User-Agent": self._user_agent, "Accept": "application/json"}
            if bearer is not None:
                headers["Authorization"] = f"Bearer {bearer}"
            request = self._client.build_request(
                verb, target.url, headers=headers, params=params, json=json, data=form
            )
            _check_final(request, target, verb, self._portal_host)
            limit = MAX_ATTACHMENT_BYTES if target.attachment else MAX_JSON_BYTES
            response = self._send(
                self._client,
                request,
                limit=limit,
                deadline=started + DEADLINE_SECONDS,
                attachment=target.attachment,
            )
        logger.debug(
            "%s %s -> %d in %.0f ms",
            verb,
            target.label,
            response.status_code,
            (self._clock() - started) * 1000,
        )
        return response

    def _send(
        self,
        client: httpx.Client,
        request: httpx.Request,
        *,
        limit: int,
        deadline: float,
        attachment: bool = False,
    ) -> httpx.Response:
        """Send with a streamed, capped body read and an overall deadline."""
        response = client.send(request, stream=True)
        try:
            declared = response.headers.get("content-length", "")
            if declared.isdigit() and int(declared) > limit:
                raise self._too_large(attachment, limit)
            chunks: list[bytes] = []
            size = 0
            for chunk in response.iter_bytes():
                size += len(chunk)
                if size > limit:
                    raise self._too_large(attachment, limit)
                if self._clock() > deadline:
                    raise httpx.ReadTimeout("request deadline exceeded", request=request)
                chunks.append(chunk)
            if self._clock() > deadline:
                raise httpx.ReadTimeout("request deadline exceeded", request=request)
        finally:
            response.close()
        # The body is already decoded: drop the headers that would make httpx decode it again.
        headers = [
            (k, v)
            for k, v in response.headers.multi_items()
            if k.lower() not in ("content-encoding", "content-length", "transfer-encoding")
        ]
        return httpx.Response(
            response.status_code,
            headers=headers,
            content=b"".join(chunks),
            request=request,
            extensions={"http_version": response.extensions.get("http_version", b"HTTP/1.1")},
        )

    @staticmethod
    def _too_large(attachment: bool, limit: int) -> ResponseTooLarge:
        mb = limit // (1024 * 1024)
        if attachment:
            return ResponseTooLarge(f"Attachment too large to download (> {mb} MB).")
        return ResponseTooLarge(f"Skolemelding sent a response that is too large (> {mb} MB).")

    def _public_get(self, target: _Target) -> httpx.Response:
        """GET a third-party public page with a fresh client: no portal cookies or headers."""
        client = httpx.Client(transport=self._transport, timeout=PLAY_DEADLINE_SECONDS)
        try:
            request = client.build_request(
                "GET", target.url, headers={"User-Agent": BROWSER_USER_AGENT, "Accept": "text/html"}
            )
            _check_final(request, target, "GET", self._portal_host)
            deadline = self._clock() + PLAY_DEADLINE_SECONDS
            return self._send(client, request, limit=MAX_PLAY_BYTES, deadline=deadline)
        finally:
            if self._transport is None:  # never close a transport the caller owns
                client.close()

    def close(self) -> None:
        self._client.close()

    def __enter__(self) -> PortalHttp:
        return self

    def __exit__(
        self,
        exc_type: type[BaseException] | None,
        exc: BaseException | None,
        tb: TracebackType | None,
    ) -> None:
        self.close()
