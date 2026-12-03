"""Discover the current app version from the public Google Play page.

Runs only when the portal reports our version outdated, at most daily (hourly after a failed fetch).
A found version is a candidate until a portal call carrying it succeeds, and only then persisted. No
network call runs under the discovery lock. ``SKOLEMELDING_APP_VERSION`` or
``SKOLEMELDING_AUTO_VERSION=0`` disables discovery.
"""

import logging
import re
import threading
import time
from collections.abc import Callable
from typing import Final, Protocol

import httpx

from skolemelding_mcp.auth.portal import app_update_needed
from skolemelding_mcp.config import Settings, is_newer, version_key
from skolemelding_mcp.http import PLAY_STORE_URL, ForbiddenRequest, PortalHttp, ResponseTooLarge
from skolemelding_mcp.versionstate import VersionState, is_version

logger = logging.getLogger("skolemelding_mcp.appversion")

CHECK_INTERVAL_SECONDS: Final = 24 * 60 * 60
RETRY_INTERVAL_SECONDS: Final = 60 * 60  # after a failed Play Store fetch
WAIT_FOR_OTHER_FETCH_SECONDS: Final = 15.0  # a concurrent Play fetch has its own 10 s deadline
_PLAY_VERSION: Final = re.compile(r'\[\[\["([0-9]{1,3}(?:\.[0-9]{1,4}){1,3})"\]\]')
# Guards the state file and in-flight marker only, never a network call.
_LOCK = threading.Lock()
_DONE = threading.Condition(_LOCK)
_in_flight = False


class DiscoverySession(Protocol):
    @property
    def http(self) -> PortalHttp: ...
    def bearer(self) -> str: ...


def _plausible(found: str, current: str | None) -> bool:
    """Reject jumps of more than one major version."""
    if current is None or not is_version(current):
        return True
    return abs(version_key(found)[0] - version_key(current)[0]) <= 1


def parse_play_version(html: str, current: str | None = None) -> str | None:
    """None if missing, or more than one major version from ``current``."""
    match = _PLAY_VERSION.search(html)
    if match is None or not is_version(match.group(1)):
        return None
    found = match.group(1)
    return found if _plausible(found, current) else None


def fetch_play_version(http: PortalHttp, current: str | None = None) -> str | None:
    """None on any failure."""
    try:
        response = http.request("GET", PLAY_STORE_URL)
    except (httpx.HTTPError, ForbiddenRequest, ResponseTooLarge) as exc:
        logger.debug("play store fetch failed: %s", type(exc).__name__)
        return None
    if response.status_code != 200:
        logger.debug("play store fetch failed: HTTP %d", response.status_code)
        return None
    version = parse_play_version(response.text, current)
    if version is None:
        logger.debug("could not find a plausible app version on the play store page")
    return version


def _throttled(state: VersionState, now: float, interval: float) -> bool:
    """Checked within ``interval``, or failed within the retry interval."""
    return any(
        at is not None and 0 <= now - at < limit
        for at, limit in ((state.checked_at, interval), (state.failed_at, RETRY_INTERVAL_SECONDS))
    )


def _save(state: VersionState, settings: Settings) -> None:
    try:
        state.save(settings.config_dir)
    except OSError as exc:
        logger.debug("could not store the app version state: %s", type(exc).__name__)


def _last_good(state: VersionState, settings: Settings) -> str:
    """The stored version, else the confirmed current one."""
    if state.version is not None:
        return state.version
    return settings.app_version if not settings.app_version_ref.pending else ""


def _discover(
    http: PortalHttp,
    settings: Settings,
    update_needed: Callable[[], bool],
    *,
    interval: float,
    clock: Callable[[], float],
) -> str | None:
    global _in_flight
    if not settings.auto_version or settings.app_version_source == "env":
        return None
    with _LOCK:
        if _throttled(VersionState.load(settings.config_dir), clock(), interval):
            return None
    current = settings.app_version
    needed = update_needed()  # may refresh the session: no lock held
    with _LOCK:
        now = clock()
        state = VersionState.load(settings.config_dir)
        if not needed:
            # Cache the answer: one check (and refresh) per interval.
            if not _throttled(state, now, interval):
                _save(VersionState(_last_good(state, settings) or current, now), settings)
            return None
        if _in_flight:
            # Another thread is fetching: wait for its result.
            _DONE.wait_for(lambda: not _in_flight, timeout=WAIT_FOR_OTHER_FETCH_SECONDS)
            adopted = settings.app_version
            return adopted if adopted != current else None
        if _throttled(state, now, interval):
            return None
        _in_flight = True
    try:
        found = fetch_play_version(http, current)
    except BaseException:
        with _LOCK:
            _in_flight = False
            _DONE.notify_all()
        raise
    with _LOCK:
        try:
            adopted = _record(found, current, settings, clock)
        finally:
            # Set last: waiters read settings.app_version on wake-up.
            _in_flight = False
            _DONE.notify_all()
    if adopted is not None:
        logger.info("app version %s found on Google Play (was %s); trying it", found, current)
    return adopted


def _record(
    found: str | None, current: str, settings: Settings, clock: Callable[[], float]
) -> str | None:
    """Caller holds ``_LOCK``."""
    now = clock()
    state = VersionState.load(settings.config_dir)
    last_good = _last_good(state, settings) or None
    if found is None:
        # A failed fetch: keep the last check, back off briefly.
        _save(VersionState(last_good, state.checked_at, now), settings)
        return None
    _save(VersionState(last_good or current, now), settings)
    if not is_newer(found, current) or not settings.app_version_ref.upgrade(found, "discovered"):
        return None
    return found


def confirm_version(
    settings: Settings, sent: str, *, clock: Callable[[], float] = time.time
) -> None:
    """Promote candidate ``sent`` to last known good and persist it."""
    if not settings.app_version_ref.pending:
        return
    version = settings.app_version_ref.confirm(sent)
    if version is None:
        return
    with _LOCK:
        state = VersionState.load(settings.config_dir)
        _save(VersionState(version, state.checked_at or clock(), state.failed_at), settings)
    logger.info("app version %s confirmed by the portal", version)


def reject_version(settings: Settings, rejected: str) -> None:
    """Revert candidate ``rejected`` to the last working version."""
    if settings.app_version_ref.revert(rejected):
        logger.warning("portal rejected app version %s; back to %s", rejected, settings.app_version)


def check_update_needed(session: DiscoverySession, settings: Settings) -> bool:
    """Ask the portal if our version is outdated. Only "no update needed" confirms it."""
    bearer = session.bearer()  # may refresh first (and may adopt a newer version)
    version = settings.app_version
    needed = app_update_needed(session.http, settings, bearer, version=version)
    if not needed:
        confirm_version(settings, version)
    return needed


def maybe_discover(
    session: DiscoverySession,
    settings: Settings,
    *,
    update_needed: bool | None = None,
    clock: Callable[[], float] = time.time,
) -> str | None:
    """Adopt a newer Play version if the portal wants one; return it or None. Play failures never
    raise.
    """

    def needed() -> bool:
        if update_needed is not None:
            return update_needed
        return check_update_needed(session, settings)

    return _discover(session.http, settings, needed, interval=CHECK_INTERVAL_SECONDS, clock=clock)


def rescue_rejected_version(
    http: PortalHttp, settings: Settings, *, clock: Callable[[], float] = time.time
) -> str | None:
    """After the portal rejected our version: adopt a newer Play version (hourly at most, no bearer)
    and return it for one retry, or None. Caller must not hold the auth lock.
    """
    return _discover(http, settings, lambda: True, interval=RETRY_INTERVAL_SECONDS, clock=clock)
