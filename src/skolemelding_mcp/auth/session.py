"""Authenticated session with cross-process refresh-token rotation.

The portal rejects a refresh token once used, so every refresh runs under the store's file lock with
the currently stored token and saves the new one before releasing it. Access tokens stay in memory.
"""

import logging
import threading
import time
from collections.abc import Callable, Generator, Mapping
from contextlib import contextmanager
from typing import Final

import filelock
import httpx

from skolemelding_mcp.appversion import confirm_version, reject_version, rescue_rejected_version
from skolemelding_mcp.auth.portal import (
    AppVersionRejected,
    AuthError,
    NotSignedIn,
    PortalTokens,
    portal_login,
    portal_logout,
    portal_refresh,
    register_device,
)
from skolemelding_mcp.auth.store import (
    Credentials,
    CredentialStore,
    StoreUnavailable,
    device_identity,
    new_generation,
    token_scope,
)
from skolemelding_mcp.config import Settings
from skolemelding_mcp.http import PortalHttp

logger = logging.getLogger("skolemelding_mcp.auth")

REFRESH_MARGIN_SECONDS: Final = 300  # refresh at expires_in - 5 min (25 min for 1800 s)
# Re-read the stored sign-in at most this often (one keychain read).
GENERATION_CHECK_SECONDS: Final = 5.0
SAVE_BACKOFF_SECONDS: Final = (0.1, 0.3)  # waits between the 3 attempts to save a rotation
UNSAVED_SESSION: Final = (
    "Your session could not be saved; run `skolemelding-mcp login` if it stops working."
)
LOGIN_NOT_SAVED: Final = (
    "The sign-in could not be saved to the credential store, so you are signed out. Make sure "
    "the keychain is unlocked, then sign in again: call the login tool, or run "
    "`uvx skolemelding-mcp login` in a terminal."
)
LOCK_TIMEOUT_SECONDS: Final = 30.0

# Adopts a newer app version after /token rejects ours; returns it or None.
VersionRescue = Callable[[PortalHttp, Settings], str | None]


class LoginNotSaved(AuthError):
    """A new sign-in succeeded at the portal but could not be stored; nothing was adopted."""

    def __init__(self) -> None:
        super().__init__(LOGIN_NOT_SAVED)


def _rotated(creds: Credentials, tokens: PortalTokens) -> Credentials:
    return creds.model_copy(
        update={"refresh_token": tokens.refresh_token, "user_name": tokens.user_name}
    )


class Session:
    def __init__(
        self,
        http: PortalHttp,
        settings: Settings,
        store: CredentialStore,
        *,
        clock: Callable[[], float] = time.time,
        lock_timeout: float = LOCK_TIMEOUT_SECONDS,
        version_rescue: VersionRescue = rescue_rejected_version,
        sleep: Callable[[float], None] = time.sleep,
    ) -> None:
        self._http = http
        self._settings = settings
        self._store = store
        self._clock = clock
        self._lock_timeout = lock_timeout
        self._version_rescue = version_rescue
        self._sleep = sleep
        self._mutex = threading.RLock()
        self._access_token: str | None = None
        self._obtained_at: float = 0.0
        self._expires_in: int = 1800
        self._rejected_refresh: str | None = None  # the refresh token the portal rejected
        self._generation: str | None = None  # the stored sign-in our access token belongs to
        self._generation_checked: float | None = None  # clock time of the last store check
        # A rotation the store refused to save. The old token is dead: keep using this.
        self._unsaved: Credentials | None = None
        self._save_warning: str | None = None
        # The sign-in a failed re-login meant to replace; never re-adopted.
        # Wrapped because sign-ins stored by older releases have no generation.
        self._superseded: tuple[str | None] | None = None

    @property
    def settings(self) -> Settings:
        return self._settings

    @property
    def http(self) -> PortalHttp:
        return self._http

    @property
    def store(self) -> CredentialStore:
        return self._store

    @property
    def save_warning(self) -> str | None:
        """Set while a rotated refresh token could not be saved to the credential store."""
        return self._save_warning

    @property
    def expired(self) -> bool:
        """True while the store still holds the rejected token, or none."""
        rejected = self._rejected_refresh
        if rejected is None:
            return False
        try:
            creds = self._store.load()
        except StoreUnavailable:
            return True
        current = creds.refresh_token if creds is not None else None
        return current is None or current == rejected

    # -- token state -------------------------------------------------------------------------

    def _fresh(self) -> bool:
        if self._access_token is None:
            return False
        age = self._clock() - self._obtained_at
        return age < self._expires_in - REFRESH_MARGIN_SECONDS

    def _set(self, tokens: PortalTokens) -> None:
        self._access_token = tokens.access_token
        self._obtained_at = self._clock()
        self._expires_in = tokens.expires_in
        self._rejected_refresh = None

    def _drop(self) -> None:
        self._access_token = None
        self._obtained_at = 0.0
        self._rejected_refresh = None

    def _try_save(self, creds: Credentials) -> bool:
        """False (logged) if every attempt failed."""
        for attempt in range(len(SAVE_BACKOFF_SECONDS) + 1):
            try:
                self._store.save(creds)
            except (StoreUnavailable, OSError) as exc:
                if attempt == len(SAVE_BACKOFF_SECONDS):
                    logger.error("could not save the session (%s)", type(exc).__name__)
                    return False
                self._sleep(SAVE_BACKOFF_SECONDS[attempt])
            else:
                return True
        return False  # pragma: no cover - the loop always returns

    def _save_rotated(self, creds: Credentials) -> None:
        """On failure keep ``creds`` in memory and warn."""
        if self._try_save(creds):
            self._unsaved = None
            self._save_warning = None
        else:
            logger.error("keeping the rotated session in memory")
            self._unsaved = creds
            self._save_warning = UNSAVED_SESSION

    def _persist(self, creds: Credentials, tokens: PortalTokens, sent: str) -> None:
        """Caller holds the file lock. The old token is already dead, so save first."""
        self._save_rotated(_rotated(creds, tokens))
        self._adopt(creds.generation, tokens, sent)

    def _adopt(self, generation: str | None, tokens: PortalTokens, sent: str) -> None:
        """``sent``: the app version that /token call carried."""
        self._set(tokens)
        self._generation = generation
        self._generation_checked = self._clock()
        confirm_version(self._settings, sent)  # /token accepted the version it carried

    def _usable(self, creds: Credentials | None) -> bool:
        """Signed in, and not the sign-in a failed re-login in this process replaced."""
        return (
            creds is not None
            and creds.signed_in
            and (self._superseded is None or (creds.generation,) != self._superseded)
        )

    def _check_generation(self, *, force: bool = False) -> str | None:
        """Caller holds ``_mutex``. Re-read the stored sign-in (throttled unless ``force``) and drop
        the access token if it changed; raise NotSignedIn if signed out.
        """
        now = self._clock()
        last = self._generation_checked
        if not force and last is not None and 0 <= now - last < GENERATION_CHECK_SECONDS:
            return self._generation
        creds = self._store.load()
        if not self._usable(creds):
            self._drop()
            self._unsaved = None
            self._generation_checked = None  # signed out: check again on every call
            raise NotSignedIn()
        assert creds is not None
        self._generation_checked = now
        if creds.generation != self._generation:
            rejected = self._rejected_refresh
            self._drop()
            self._unsaved = None
            self._rejected_refresh = rejected
            self._generation = creds.generation
        return self._generation

    @contextmanager
    def _file_lock(self) -> Generator[None]:
        lock = self._store.lock()
        try:
            lock.acquire(timeout=self._lock_timeout)
        except filelock.Timeout as exc:
            raise AuthError("another skolemelding-mcp process is refreshing; try again") from exc
        try:
            yield
        finally:
            lock.release()

    def _rescued_version(self, was: str) -> str | None:
        """A newer app version to retry with after ``was`` was rejected, or None. Caller must not
        hold the auth lock: this reads Google Play.
        """
        found = self._version_rescue(self._http, self._settings)
        current = self._settings.app_version
        if found is None and current != was:
            found = current  # another thread adopted a newer version meanwhile
        if found is not None:
            logger.info("portal rejected app version %s; retrying with %s", was, found)
        return found

    def _signed_in_creds(self) -> tuple[Credentials, str, str]:
        stored = self._store.load()
        unsaved = self._unsaved
        if unsaved is not None and stored is not None and stored.generation == unsaved.generation:
            stored = unsaved  # our newer, unsaved rotation of the same sign-in
        else:
            self._unsaved = None
        creds = stored
        if (
            not self._usable(creds)
            or creds is None
            or not creds.refresh_token
            or not creds.user_name
        ):
            self._drop()
            raise NotSignedIn()
        return creds, creds.refresh_token, creds.user_name

    def _refresh_with_store(self) -> str:
        """One refresh under the auth lock, using the stored token."""
        with self._file_lock():
            creds, refresh_token, user_name = self._signed_in_creds()
            sent = self._settings.app_version
            try:
                tokens = portal_refresh(self._http, self._settings, refresh_token, user_name)
            except NotSignedIn:
                # Leave the store untouched; auth_status will report the session as expired.
                self._drop()
                self._rejected_refresh = refresh_token
                raise
            self._persist(creds, tokens, sent)
            logger.info("refreshed portal session")
            return tokens.access_token

    def _refresh_locked(self) -> str:
        """Caller holds ``_mutex``. On a version rejection, release the auth lock to read Google
        Play, then reload credentials and retry once.
        """
        was = self._settings.app_version
        try:
            return self._refresh_with_store()
        except AppVersionRejected:
            if self._rescued_version(was) is None:
                reject_version(self._settings, was)  # drop a rejected candidate
                raise
        try:
            return self._refresh_with_store()
        except AppVersionRejected:
            reject_version(self._settings, self._settings.app_version)
            raise

    def _refresh(self, stale: str | None) -> str:
        """Refresh unless another thread already replaced ``stale``."""
        with self._mutex:
            if self._access_token is not None and self._access_token != stale and self._fresh():
                return self._access_token
            return self._refresh_locked()

    # -- public API --------------------------------------------------------------------------

    def current_generation(self) -> str | None:
        """The stored sign-in generation (one store read). Raises NotSignedIn when signed out."""
        with self._mutex:
            return self._check_generation(force=True)

    def bearer(self) -> str:
        with self._mutex:
            self._check_generation()
            if self._fresh() and self._access_token is not None:
                return self._access_token
            return self._refresh_locked()

    def refresh(self) -> str:
        """Force a refresh under the cross-process lock."""
        with self._mutex:
            return self._refresh_locked()

    def call(
        self,
        method: str,
        path: str,
        *,
        params: Mapping[str, str] | None = None,
        json: object = None,
        form: Mapping[str, str] | None = None,
    ) -> httpx.Response:
        token = self.bearer()
        # Data calls don't confirm a candidate version: most don't carry it.
        response = self._http.request(
            method, path, bearer=token, params=params, json=json, form=form
        )
        if response.status_code != 401:
            return response
        token = self._refresh(stale=token)
        response = self._http.request(
            method, path, bearer=token, params=params, json=json, form=form
        )
        if response.status_code == 401:
            raise NotSignedIn("The portal rejected the session even after a refresh.")
        return response

    def _login_with(self, idporten_access_token: str, scope: str) -> PortalTokens:
        """Portal login, device registration and save, under the auth lock."""
        with self._file_lock():
            sent = self._settings.app_version
            tokens = portal_login(self._http, self._settings, idporten_access_token, scope)
            # Without device registration the refresh token can never be used: don't save it.
            register_device(self._http, self._settings, tokens.access_token)
            creds = self._store.load()
            if creds is None:  # pragma: no cover - device_identity just wrote it
                raise AuthError("Credential store lost the device identity during login.")
            fresh = _rotated(creds.model_copy(update={"generation": new_generation()}), tokens)
            if not self._try_save(fresh):
                self._abandon_login(creds)
                raise LoginNotSaved()
            self._unsaved = None
            self._save_warning = None
            self._adopt(fresh.generation, tokens, sent)
            logger.info("signed in to the portal")
            return tokens

    def _abandon_login(self, previous: Credentials) -> None:
        """Caller holds the auth lock. The new sign-in couldn't be saved: sign out here, and remove
        the one it replaced too.
        """
        self._forget()
        if previous.signed_in:
            self._superseded = (previous.generation,)
            try:
                self._store.clear()
            except (StoreUnavailable, OSError) as exc:
                logger.error("could not clear the previous sign-in (%s)", type(exc).__name__)

    def complete_login(self, idporten_access_token: str) -> PortalTokens:
        with self._mutex:
            device_id, created = device_identity(self._store)
            scope = token_scope(device_id, created)
            was = self._settings.app_version
            try:
                return self._login_with(idporten_access_token, scope)
            except AppVersionRejected:
                found = self._rescued_version(was)  # auth lock released: may read Google Play
                if found is None:
                    reject_version(self._settings, was)  # drop a rejected candidate
                    raise
            try:
                return self._login_with(idporten_access_token, scope)
            except AppVersionRejected:
                reject_version(self._settings, self._settings.app_version)
                raise
            except LoginNotSaved:
                raise
            except AuthError:
                # The ID-porten token may be single-use: the next sign-in uses the new version.
                raise AuthError(
                    f"The app version was updated to {found}, but this sign-in could not be "
                    "reused. Sign in again: call the login tool, or run `uvx skolemelding-mcp "
                    "login` in a terminal."
                ) from None

    def _logout_token(self) -> str | None:
        """Best effort: a token to end the portal session with."""
        try:
            creds = self._store.load()
            if creds is None or not creds.signed_in:
                return None
            token = self._access_token
            if token is None or not self._fresh():
                token = self._refresh_locked()
        except Exception as exc:  # the portal step is optional; clearing is not
            logger.warning("could not get a token for the portal logout (%s)", type(exc).__name__)
            return None
        return token

    def _portal_logout(self, token: str | None) -> None:
        """Best effort: end the portal session. Never raises."""
        if token is None:
            return
        try:
            portal_logout(self._http, token)
        except Exception as exc:  # the portal step is optional; clearing is not
            logger.warning(
                "portal logout failed (%s); clearing local credentials anyway", type(exc).__name__
            )

    def logout(self) -> None:
        """End the portal session (best effort), then always clear stored and in-memory state.
        Raises only if clearing the store fails.
        """
        with self._mutex:
            try:
                token = self._logout_token()
                with self._file_lock():
                    self._portal_logout(token)
                    creds = self._store.load()
                    if creds is not None and creds.signed_in:
                        self._store.clear()
            finally:
                self._forget()

    def _forget(self) -> None:
        """Caller holds ``_mutex``."""
        self._drop()
        self._generation = None
        self._generation_checked = None
        self._unsaved = None
        self._save_warning = None
