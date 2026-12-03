"""Command line entry point: ``skolemelding-mcp [command]``.

With no command it serves MCP over stdio (stdout carries protocol traffic only). The other
commands are ordinary CLI tools whose results go to stdout; ``login`` prompts on stderr.
``handle-redirect`` is hidden: the OS link handler runs it with the ID-porten redirect URL.
"""

import argparse
import logging
import os
import sys
from collections.abc import Callable, Generator
from contextlib import contextmanager

from skolemelding_mcp.api.client import SkolemeldingApi
from skolemelding_mcp.api.models import Child
from skolemelding_mcp.appversion import check_update_needed, maybe_discover
from skolemelding_mcp.auth.login import login_interactive
from skolemelding_mcp.auth.relay import RelayError, forward
from skolemelding_mcp.auth.session import Session
from skolemelding_mcp.auth.store import open_store
from skolemelding_mcp.config import Settings, load_settings
from skolemelding_mcp.errors import KNOWN_ERRORS, describe_error
from skolemelding_mcp.http import PortalHttp
from skolemelding_mcp.server import build_server

Command = Callable[[argparse.Namespace], int]
logger = logging.getLogger("skolemelding_mcp.cli")

SIGN_IN_HINT = "Not signed in. Run: uvx skolemelding-mcp login"


@contextmanager
def _session(settings: Settings) -> Generator[Session]:
    with PortalHttp(settings) as http:
        session = Session(http, settings, open_store(settings))
        try:
            yield session
        finally:
            if session.save_warning:
                print(f"⚠ {session.save_warning}", file=sys.stderr)


def _names(children: list[Child]) -> str:
    return ", ".join(c.first_name for c in children) or "none"


def _error_text(exc: BaseException) -> str:
    """A one-line, secret-free description of a known error."""
    if isinstance(exc, KeyboardInterrupt):
        return "cancelled"
    return describe_error(exc) or type(exc).__name__


def _fail(exc: BaseException, *, to_stdout: bool = False) -> int:
    """Print a friendly message for a known error and return 1."""
    print(_error_text(exc), file=sys.stdout if to_stdout else sys.stderr)
    return 1


# Errors from talking to the portal are reported as a line, never as a traceback.
_KNOWN = (*KNOWN_ERRORS, KeyboardInterrupt)


def _display_name(api: SkolemeldingApi) -> str | None:
    """The parent's display name, best effort. Never the portal userName (a national ID)."""
    try:
        return api.parent_name()
    except KNOWN_ERRORS as exc:
        logger.debug("could not read the parent's name: %s", type(exc).__name__)
        return None


def _version_line(settings: Settings) -> str:
    return f"App version: {settings.app_version} (source: {settings.app_version_source})"


def _serve(args: argparse.Namespace) -> int:
    del args
    level = os.environ.get("SKOLEMELDING_LOG_LEVEL", "WARNING").upper()
    logging.basicConfig(
        stream=sys.stderr,
        level=getattr(logging, level, logging.WARNING),
        format="%(asctime)s %(levelname)s %(name)s: %(message)s",
    )
    # httpx logs full URLs at INFO; their query strings carry child ids and message ids.
    for name in ("httpx", "httpcore"):
        logging.getLogger(name).setLevel(logging.WARNING)
    build_server(load_settings(), discover_app_version=True).run("stdio")
    return 0


def _discover_after_login(session: Session, settings: Settings) -> None:
    before = settings.app_version
    try:
        found = maybe_discover(session, settings)
    except KNOWN_ERRORS as exc:
        logger.debug("app version discovery skipped: %s", type(exc).__name__)
        return
    if found:
        print(f"App version updated to {found} (was {before}).", file=sys.stderr)


def _login(args: argparse.Namespace) -> int:
    del args
    try:
        settings = load_settings()
        with _session(settings) as session:
            before = settings.app_version
            login_interactive(session, settings)  # retries once if the portal rejects `before`
            if settings.app_version != before:
                print(
                    f"App version updated to {settings.app_version} (was {before}).",
                    file=sys.stderr,
                )
            api = SkolemeldingApi.create(session)
            name = _display_name(api)
            who = f"Signed in as {name}." if name else "Signed in."
            try:
                names = _names(api.children())
            except KNOWN_ERRORS as exc:
                print(f"{who} Could not read children: {_error_text(exc)}", file=sys.stderr)
                return 1
            print(f"{who} Children: {names}.", file=sys.stderr)
            _discover_after_login(session, settings)
    except _KNOWN as exc:
        return _fail(exc)
    return 0


def _status(args: argparse.Namespace) -> int:
    del args
    try:
        settings = load_settings()
        with _session(settings) as session:
            creds = session.store.load()
            if creds is None or not creds.signed_in:
                print(SIGN_IN_HINT)
                return 0
            api = SkolemeldingApi.create(session)
            name = _display_name(api)
            print(f"Signed in as: {name}" if name else "Signed in.")
            try:
                print(f"Children: {_names(api.children())}")
            except KNOWN_ERRORS as exc:
                print(f"Children: unknown ({_error_text(exc)})")
        print(_version_line(settings))
        print(f"Token store: {settings.token_store}")
    except KNOWN_ERRORS as exc:
        return _fail(exc)
    return 0


def _discovered_line(found: str, was: str) -> str:
    return f"↑ discovered app version {found} (was {was})"


def _refreshed(session: Session, settings: Settings) -> str:
    """Force a refresh. If the portal rejected the app version, the session has already
    adopted a newer one from Google Play and retried: report that."""
    before = settings.app_version
    session.refresh()
    if settings.app_version != before:
        print(_discovered_line(settings.app_version, before))
    return "token refresh"


def _version_accepted(session: Session, settings: Settings) -> bool:
    if check_update_needed(session, settings):  # confirms the version only if accepted
        return False
    print(f"✓ app version {settings.app_version} accepted")
    return True


def _check_app_version(session: Session, settings: Settings) -> None:
    """Print the app version check. A version the portal calls outdated is only a warning;
    a newer version found on Google Play is adopted and checked again."""
    version = settings.app_version
    if _version_accepted(session, settings):
        return
    print(
        f"⚠ app version {version}: the portal says a newer Skolemelding app exists — set "
        "SKOLEMELDING_APP_VERSION or let auto-discovery update it"
    )
    try:
        found = maybe_discover(session, settings, update_needed=True)
    except KNOWN_ERRORS as exc:
        logger.debug("app version discovery skipped: %s", type(exc).__name__)
        return
    if not found:
        return
    print(_discovered_line(found, version))
    if not _version_accepted(session, settings):
        print(f"⚠ app version {found}: the portal still says a newer Skolemelding app exists")


def _doctor(args: argparse.Namespace) -> int:
    del args
    try:
        settings = load_settings()
        print(_version_line(settings))
        with _session(settings) as session:
            checks: list[tuple[str, Callable[[], str | None]]] = [
                ("token refresh", lambda: _refreshed(session, settings)),
                (
                    "read children",
                    lambda: f"read children ({len(SkolemeldingApi.create(session).children())})",
                ),
                ("app version", lambda: _check_app_version(session, settings)),
            ]
            for name, check in checks:
                try:
                    line = check()
                except KNOWN_ERRORS as exc:
                    print(f"✗ {name}: {_error_text(exc)}")
                    return 1
                if line is not None:
                    print(f"✓ {line}")
    except KNOWN_ERRORS as exc:
        return _fail(exc, to_stdout=True)
    return 0


def _logout(args: argparse.Namespace) -> int:
    del args
    try:
        settings = load_settings()
        with _session(settings) as session:
            session.logout()
    except _KNOWN as exc:
        return _fail(exc)
    print("Signed out.")
    return 0


def _handle_redirect(args: argparse.Namespace) -> int:
    url: str = args.url.strip()
    try:
        settings = load_settings()
        prefix = f"{settings.redirect_uri}?"
        if not url.startswith(prefix):
            raise RelayError(f"Not a sign-in redirect (expected {prefix}...); ignored.")
        forward(url, settings.config_dir)
    except (RelayError, ValueError, OSError) as exc:
        print(f"skolemelding-mcp: {exc}", file=sys.stderr)
        return 1
    return 0


def _parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="skolemelding-mcp",
        description=(
            "Unofficial read-only MCP server and CLI for Oslo's Skolemelding app. "
            "With no command, serves MCP over stdio."
        ),
    )
    commands = parser.add_subparsers(dest="command", metavar="COMMAND")
    for name, func, text in (
        ("login", _login, "sign in with BankID/MinID"),
        ("logout", _logout, "sign out and clear stored credentials"),
        ("status", _status, "show who is signed in"),
        ("doctor", _doctor, "check token refresh, API access and app version"),
    ):
        commands.add_parser(name, help=text).set_defaults(func=func)
    redirect = commands.add_parser("handle-redirect")  # hidden: no help= entry
    redirect.add_argument("url")
    redirect.set_defaults(func=_handle_redirect)
    return parser


def main(argv: list[str] | None = None) -> int:
    parser = _parser()
    args = parser.parse_args(argv)
    func: Command = getattr(args, "func", _serve)
    return func(args)
