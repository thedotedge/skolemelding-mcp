"""Browser login orchestration: OS link handler + local relay, with a paste fallback.

stdout is reserved for MCP traffic, so every user-facing line goes to stderr, and
``BackgroundLogin`` (the MCP ``login`` tool) never reads stdin or writes stdout at all.
"""

import getpass
import logging
import sys
import threading
import time
from collections.abc import Callable
from pathlib import Path
from types import TracebackType
from typing import Final, Literal, Protocol, TextIO

import httpx

from skolemelding_mcp.auth.browser import open_url
from skolemelding_mcp.auth.oidc import (
    AuthRequest,
    StateMismatch,
    build_auth_request,
    exchange_code,
    parse_redirect,
)
from skolemelding_mcp.auth.portal import AuthError, PortalTokens
from skolemelding_mcp.auth.relay import Relay
from skolemelding_mcp.auth.scheme import ensure_registered
from skolemelding_mcp.auth.session import Session
from skolemelding_mcp.auth.store import StoreUnavailable
from skolemelding_mcp.config import Settings
from skolemelding_mcp.errors import KNOWN_ERRORS, describe_error

logger = logging.getLogger("skolemelding_mcp.auth.login")

LoginState = Literal["signed_out", "pending", "signed_in", "expired"]
DEFAULT_TIMEOUT_SECONDS: Final = 300.0


class RelayLike(Protocol):
    def __enter__(self) -> RelayLike: ...
    def __exit__(
        self,
        exc_type: type[BaseException] | None,
        exc: BaseException | None,
        tb: TracebackType | None,
    ) -> None: ...
    def wait(self, timeout: float) -> str | None: ...
    def close(self) -> None: ...


RelayFactory = Callable[[Path], RelayLike]
Register = Callable[[Settings], bool]


def _stderr_prompt(text: str) -> str:
    """Read the pasted redirect without echoing it (it carries a sign-in code)."""
    if sys.stdin.isatty():
        return getpass.getpass(text, stream=sys.stderr)
    print(text, end="", file=sys.stderr, flush=True)
    return sys.stdin.readline()


def _try_register(register: Register, settings: Settings) -> bool:
    try:
        return register(settings)
    except Exception as exc:  # registration is an optimisation; paste still works
        logger.warning("link handler registration failed: %s", exc)
        return False


def _try_open(open_browser: Callable[[str], bool], url: str) -> bool:
    try:
        return bool(open_browser(url))
    except Exception:
        return False


def _finish(session: Session, settings: Settings, req: AuthRequest, code: str) -> PortalTokens:
    idporten_token = exchange_code(session.http, settings, req, code)
    return session.complete_login(idporten_token)


def _wait_for_code(relay: RelayLike, req: AuthRequest, timeout: float) -> str | None:
    """Wait for a redirect for ``req``; ignore forged or foreign ones until the deadline.

    Returns the code, or None on timeout/close. A genuine ID-porten error (right ``state``)
    raises AuthError.
    """
    deadline = time.monotonic() + timeout
    while (remaining := deadline - time.monotonic()) > 0:
        url = relay.wait(remaining)
        if url is None:
            return None
        try:
            return parse_redirect(url, req.state)
        except StateMismatch:
            logger.info("ignored a redirect that does not belong to this login attempt")
    return None


def login_interactive(
    session: Session,
    settings: Settings,
    *,
    timeout: float = DEFAULT_TIMEOUT_SECONDS,
    open_browser: Callable[[str], bool] = open_url,
    prompt: Callable[[str], str] = _stderr_prompt,
    register: Register = ensure_registered,
    relay_factory: RelayFactory = Relay,
    out: TextIO | None = None,
) -> PortalTokens:
    """Terminal login. Waits for the OS handler's relay, then falls back to pasting the URL."""
    err = sys.stderr if out is None else out
    registered = _try_register(register, settings)
    req = build_auth_request(session.http, settings)
    with relay_factory(settings.config_dir) as relay:
        if _try_open(open_browser, req.url):
            print("Opened ID-porten in your default browser.", file=err)
            print(f"If the browser didn't open, visit: {req.url}\n", file=err)
        else:
            print(f"Open this URL in your browser to sign in:\n\n  {req.url}\n", file=err)
        print("Finish signing in in your browser (BankID or MinID).", file=err)
        code: str | None = None
        if registered:
            print(
                f"Waiting up to {int(timeout)} s for the browser to hand the sign-in back "
                "(Ctrl+C to cancel)...",
                file=err,
                flush=True,
            )
            code = _wait_for_code(relay, req, timeout)
    if code is None:
        print(
            "\nThe sign-in did not come back automatically. After signing in, the browser "
            f"tries to open a {settings.redirect_uri}?code=... link; copy that full link "
            "(address bar, or DevTools > Network if the page shows an error).",
            file=err,
            flush=True,
        )
        try:
            url = prompt(f"Paste the full {settings.redirect_uri}?... URL (input is hidden): ")
        except EOFError, KeyboardInterrupt:
            raise AuthError("No redirect URL was entered; sign-in cancelled.") from None
        if not url.strip():
            raise AuthError("No redirect URL was entered; sign-in cancelled.")
        code = parse_redirect(url, req.state)
    return _finish(session, settings, req, code)


class BackgroundLogin:
    """Non-blocking login for the MCP ``login`` tool. Thread-safe; never touches stdin/stdout."""

    def __init__(
        self,
        session: Session,
        settings: Settings,
        *,
        open_browser: Callable[[str], bool] = open_url,
        timeout: float = DEFAULT_TIMEOUT_SECONDS,
        register: Register = ensure_registered,
        relay_factory: RelayFactory = Relay,
    ) -> None:
        self._session = session
        self._settings = settings
        self._open_browser = open_browser
        self._timeout = timeout
        self._register = register
        self._relay_factory = relay_factory
        self._lock = threading.Lock()
        self._pending: AuthRequest | None = None
        self._deadline = 0.0  # monotonic time after which a pending attempt counts as stale
        self._relay: RelayLike | None = None
        self._error: str | None = None

    @property
    def last_error(self) -> str | None:
        with self._lock:
            return self._error

    def _claim(self, req: AuthRequest) -> bool:
        """Take ownership of ``req`` so its code is exchanged exactly once.

        False if ``req`` was already claimed or replaced, or its deadline has passed (then it
        is dropped: the ID-porten code would have expired too).
        """
        with self._lock:
            if self._pending is not req:
                return False
            live = time.monotonic() < self._deadline
            self._pending = None
            relay, self._relay = self._relay, None
        if relay is not None:
            relay.close()
        return live

    def _complete(self, req: AuthRequest, code: str) -> str | None:
        """Exchange and finish; returns an error message or None on success."""
        try:
            _finish(self._session, self._settings, req, code)
        except KNOWN_ERRORS as exc:
            message = describe_error(exc) or type(exc).__name__
            logger.warning("sign-in failed: %s", type(exc).__name__)
            with self._lock:
                self._error = message
            return message
        with self._lock:
            self._error = None
        return None

    def _abandon(self, req: AuthRequest, error: str | None = None) -> None:
        """Drop ``req`` if it is still the pending attempt (a superseded one changes nothing)."""
        with self._lock:
            if self._pending is not req:
                return
            self._pending = None
            self._relay = None
            if error is not None:
                self._error = error

    def _watch(self, req: AuthRequest, relay: RelayLike) -> None:
        try:
            try:
                code = _wait_for_code(relay, req, self._timeout)
            except AuthError as exc:
                self._abandon(req, str(exc))
                return
            if code is None:
                self._abandon(req)  # timed out (or superseded/claimed: then this is a no-op)
                return
            # Claim before the relay cleanup, which may wait for a file lock.
            claimed = self._claim(req)
        finally:
            relay.__exit__(None, None, None)
        if claimed:
            self._complete(req, code)

    def _complete_with_url(self, redirect_url: str) -> str:
        with self._lock:
            req = self._pending
            if req is not None and time.monotonic() >= self._deadline:
                req = None  # stale: the ID-porten code would have expired too
        if req is None:
            return (
                "No sign-in is in progress. Call login() first (without redirect_url), finish "
                "signing in in the browser, then call login again with redirect_url if needed."
            )
        try:
            code = parse_redirect(redirect_url, req.state)
        except AuthError as exc:
            return f"Sign-in failed: {exc}"
        if not self._claim(req):
            return (
                "That sign-in was already completed, replaced or timed out. Check auth_status, "
                "or call login() to start again."
            )
        error = self._complete(req, code)
        if error is not None:
            return f"Sign-in failed: {error} Call login() to start again."
        return "Signed in to Skolemelding."

    def start(self, redirect_url: str | None = None) -> str:
        """Start a browser sign-in, or finish one with a pasted ``redirect_url``."""
        if redirect_url is not None and redirect_url.strip():
            return self._complete_with_url(redirect_url)
        registered = _try_register(self._register, self._settings)
        try:
            req = build_auth_request(self._session.http, self._settings)
        except (AuthError, httpx.HTTPError) as exc:
            return f"Could not start the sign-in: {describe_error(exc)}"
        relay: RelayLike | None
        try:
            relay = self._relay_factory(self._settings.config_dir).__enter__()
        except OSError as exc:
            logger.warning("local relay unavailable: %s", exc)
            relay = None
        with self._lock:
            old, self._relay = self._relay, relay
            self._pending = req
            self._deadline = time.monotonic() + self._timeout
            self._error = None
        if old is not None:
            old.close()
        if relay is not None:
            threading.Thread(
                target=self._watch, args=(req, relay), name="skolemelding-login", daemon=True
            ).start()
        opened = _try_open(self._open_browser, req.url)
        lines = [
            "Opened the ID-porten sign-in in your default browser."
            if opened
            else "Open this sign-in URL in your browser:",
            "",
            req.url,
            "",
            "Finish signing in there (BankID or MinID)."
            + (" The sign-in is handed back automatically." if registered and relay else ""),
            "If the browser can't hand the sign-in back automatically, call login again with "
            f"redirect_url=<the {self._settings.redirect_uri}?code=... URL> (copy it from the "
            "browser's address bar or DevTools > Network).",
            "Check progress with auth_status. Running `uvx skolemelding-mcp login` in a "
            "terminal also works.",
        ]
        return "\n".join(lines)

    def state(self) -> LoginState:
        """Valid stored credentials win over a pending attempt: another process (the CLI)
        may have finished signing in. A pending attempt past its deadline is stale."""
        with self._lock:
            pending = self._pending is not None and time.monotonic() < self._deadline
        try:
            creds = self._session.store.load()
        except StoreUnavailable:
            creds = None
        signed_in = creds is not None and creds.signed_in
        if signed_in and not self._session.expired:
            return "signed_in"
        if pending:
            return "pending"
        return "expired" if signed_in else "signed_out"
