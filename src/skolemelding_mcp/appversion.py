"""Automatic app-version discovery from the public Google Play page.

The portal tells us when our app version is outdated (``AppUpdateNeeded``). Only then, and
at most once per 24 hours (an hour after a failed fetch), we read the public Play Store
page of the parent app (no token, no cookies, no personal data) and adopt its version if it
is strictly newer and within one major version of the current one.

An adopted version is a *candidate*: it is used at once, but only written to
``config_dir/app_version.json`` (so later processes start with it) after the portal accepted
a call that actually carried it (``confirm_version``): a successful ``/token`` sign-in or
refresh, or an ``AppUpdateNeeded`` check answering "no update needed". Calls that do not
send the version prove nothing. If the portal rejects it, ``reject_version`` goes back to
the last version known to work.

When the portal rejects the version outright (``/token`` at sign-in or refresh), there is
no session to ask ``AppUpdateNeeded`` with: ``rescue_rejected_version`` then reads Google Play
directly, at most once per hour, and the caller retries once with the adopted version.

No network call is ever made while holding the discovery lock: the lock only guards the
state file and the in-flight marker, so discovery can't deadlock with a session refresh.

``SKOLEMELDING_APP_VERSION`` always wins: when it is set, discovery never runs.
``SKOLEMELDING_AUTO_VERSION=0`` disables discovery and the discovered version file.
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
# Guards the state file and the in-flight marker only. Never held during a network call.
_LOCK = threading.Lock()
_DONE = threading.Condition(_LOCK)
_in_flight = False


class DiscoverySession(Protocol):
    @property
    def http(self) -> PortalHttp: ...
    def bearer(self) -> str: ...


def _plausible(found: str, current: str | None) -> bool:
    """Within one major version of ``current``: a page change can't push us to 600.0."""
    if current is None or not is_version(current):
        return True
    return abs(version_key(found)[0] - version_key(current)[0]) <= 1


def parse_play_version(html: str, current: str | None = None) -> str | None:
    """Extract the app version from the Play Store page HTML, or None.

    With ``current``, a version more than one major version away is ignored.
    """
    match = _PLAY_VERSION.search(html)
    if match is None or not is_version(match.group(1)):
        return None
    found = match.group(1)
    return found if _plausible(found, current) else None


def fetch_play_version(http: PortalHttp, current: str | None = None) -> str | None:
    """Read the version from the public Play Store page; None on any failure."""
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
    """A completed check within ``interval``, or a failed fetch within the retry interval."""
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
    """The version to keep in the state file: the stored one, else the confirmed current."""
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
            # Remember the answer, so the check (and its token refresh) runs once per interval.
            if not _throttled(state, now, interval):
                _save(VersionState(_last_good(state, settings) or current, now), settings)
            return None
        if _in_flight:
            # Another thread is reading Google Play right now (no locks held there): wait for
            # it rather than fetching twice, and report what it adopted.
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
            # Only now: waiters read settings.app_version as soon as they wake up.
            _in_flight = False
            _DONE.notify_all()
    if adopted is not None:
        logger.info("app version %s found on Google Play (was %s); trying it", found, current)
    return adopted


def _record(
    found: str | None, current: str, settings: Settings, clock: Callable[[], float]
) -> str | None:
    """Caller holds ``_LOCK``. Store the check's outcome and adopt ``found`` if newer."""
    now = clock()
    state = VersionState.load(settings.config_dir)
    last_good = _last_good(state, settings) or None
    if found is None:
        # Not a completed check: keep the last one and only back off for a short while.
        _save(VersionState(last_good, state.checked_at, now), settings)
        return None
    _save(VersionState(last_good or current, now), settings)
    if not is_newer(found, current) or not settings.app_version_ref.upgrade(found, "discovered"):
        return None
    return found


def confirm_version(
    settings: Settings, sent: str, *, clock: Callable[[], float] = time.time
) -> None:
    """The portal accepted a call that carried app version ``sent``: if that is the pending
    candidate, it becomes the last version known to work (and is persisted)."""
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
    """The portal rejected the candidate ``rejected``: go back to the last working version."""
    if settings.app_version_ref.revert(rejected):
        logger.warning("portal rejected app version %s; back to %s", rejected, settings.app_version)


def check_update_needed(session: DiscoverySession, settings: Settings) -> bool:
    """Ask the portal whether the current app version is outdated.

    "No update needed" confirms the version the check sent; "update needed" never does.
    """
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
    """Adopt a newer app version from Google Play if the portal wants one.

    Returns the newly adopted version, or None. ``update_needed`` is the portal's
    ``AppUpdateNeeded`` answer when the caller already has it. Errors from the portal check
    propagate; Play Store failures never do.
    """

    def needed() -> bool:
        if update_needed is not None:
            return update_needed
        return check_update_needed(session, settings)

    return _discover(session.http, settings, needed, interval=CHECK_INTERVAL_SECONDS, clock=clock)


def rescue_rejected_version(
    http: PortalHttp, settings: Settings, *, clock: Callable[[], float] = time.time
) -> str | None:
    """The portal rejected our app version: adopt a newer one from Google Play, if any.

    No bearer is needed or sent (the portal has already said an update is needed). Runs at
    most once per hour, upgrade-only; the env override and ``SKOLEMELDING_AUTO_VERSION=0``
    still disable it. Returns the newly adopted version (the caller retries once), or None.
    Never raises for Play Store failures. Callers must not hold the auth lock.
    """
    return _discover(http, settings, lambda: True, interval=RETRY_INTERVAL_SECONDS, clock=clock)
