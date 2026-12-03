"""Credential storage (OS keychain or 0600 file), cross-process lock and device identity."""

import contextlib
import os
import secrets
import stat
import sys
import time
from pathlib import Path
from typing import Protocol

import filelock
import keyring
import keyring.backends.fail
import keyring.errors
from pydantic import BaseModel, Field, ValidationError

from skolemelding_mcp.config import Settings
from skolemelding_mcp.fsutil import atomic_write_text, ensure_private_dir

KEYRING_SERVICE = "skolemelding-mcp"
KEYRING_USERNAME = "credentials"
_UNAVAILABLE_HINT = (
    "No usable OS keychain was found. Set SKOLEMELDING_TOKEN_STORE=file to store "
    "credentials in a 0600 file under the config directory instead."
)


class Credentials(BaseModel):
    """Stored state. The device identity persists across logout (token fields become None)."""

    refresh_token: str | None = Field(default=None, repr=False)
    # The portal userName is the parent's national identity number: never show or log it.
    user_name: str | None = Field(default=None, repr=False)
    device_id: str
    device_created: int
    # Random id of the current sign-in. Rotated on every login and logout (kept across token
    # rotation), so a process can tell that another one signed out or in since it last looked.
    generation: str | None = None

    @property
    def signed_in(self) -> bool:
        return self.refresh_token is not None


class StoreUnavailable(Exception):
    """The configured credential store cannot be used."""


class CredentialStore(Protocol):
    def load(self) -> Credentials | None: ...
    def save(self, creds: Credentials) -> None: ...
    def clear(self) -> None: ...
    def lock(self) -> filelock.FileLock: ...


def _parse(raw: str | None, origin: str) -> Credentials | None:
    if raw is None:
        return None
    try:
        return Credentials.model_validate_json(raw)
    except ValidationError as exc:
        errors = exc.error_count()
    # Raised outside the except block and ``from None``: pydantic's error text can echo the
    # refresh token, so it must not travel along as __cause__ or __context__.
    raise StoreUnavailable(f"Stored credentials in {origin} are corrupt: {errors} errors") from None


def new_generation() -> str:
    return secrets.token_hex(16)


def _clear(store: CredentialStore) -> None:
    creds = store.load()
    if creds is None:
        return
    store.save(
        creds.model_copy(
            update={"refresh_token": None, "user_name": None, "generation": new_generation()}
        )
    )


def _make_lock(config_dir: Path) -> filelock.FileLock:
    """One lock object per store: filelock re-entrancy is tracked per instance."""
    ensure_private_dir(config_dir)
    return filelock.FileLock(str(config_dir / "auth.lock"))


class KeyringStore:
    def __init__(self, config_dir: Path) -> None:
        self._config_dir = config_dir
        self._lock = _make_lock(config_dir)

    def _check(self) -> None:
        if isinstance(keyring.get_keyring(), keyring.backends.fail.Keyring):
            raise StoreUnavailable(_UNAVAILABLE_HINT)

    def load(self) -> Credentials | None:
        self._check()
        try:
            raw = keyring.get_password(KEYRING_SERVICE, KEYRING_USERNAME)
        except keyring.errors.KeyringError as exc:
            raise StoreUnavailable(f"{_UNAVAILABLE_HINT} ({type(exc).__name__})") from exc
        return _parse(raw, "the keychain")

    def save(self, creds: Credentials) -> None:
        self._check()
        try:
            keyring.set_password(KEYRING_SERVICE, KEYRING_USERNAME, creds.model_dump_json())
        except keyring.errors.KeyringError as exc:
            raise StoreUnavailable(f"{_UNAVAILABLE_HINT} ({type(exc).__name__})") from exc

    def clear(self) -> None:
        _clear(self)

    def lock(self) -> filelock.FileLock:
        return self._lock


_UNSAFE_FILE = (
    "The credentials file is not a private file of yours (it must be a regular file owned by "
    "you with mode 0600, in a config directory only you can write to). Fix its permissions "
    "or delete it and sign in again."
)
_MAX_FILE_BYTES = 64 * 1024


def _check_private(st: os.stat_result, *, directory: bool) -> None:
    """POSIX: owned by us; a 0600 regular file, or a directory others can't write to."""
    if sys.platform == "win32":
        return
    if st.st_uid != os.getuid():
        raise StoreUnavailable(_UNSAFE_FILE)
    if directory:
        if not stat.S_ISDIR(st.st_mode) or st.st_mode & 0o022:
            raise StoreUnavailable(_UNSAFE_FILE)
    elif not stat.S_ISREG(st.st_mode) or stat.S_IMODE(st.st_mode) != 0o600:
        raise StoreUnavailable(_UNSAFE_FILE)


class FileStore:
    def __init__(self, config_dir: Path) -> None:
        self._config_dir = config_dir
        self._path = config_dir / "credentials.json"
        self._lock = _make_lock(config_dir)

    def load(self) -> Credentials | None:
        try:
            st = os.lstat(self._path)
        except FileNotFoundError:
            return None
        if stat.S_ISLNK(st.st_mode) or not stat.S_ISREG(st.st_mode):
            raise StoreUnavailable(_UNSAFE_FILE)
        _check_private(os.stat(self._config_dir), directory=True)
        flags = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_BINARY", 0)
        try:
            fd = os.open(self._path, flags)
        except FileNotFoundError:
            return None
        except OSError:
            raise StoreUnavailable(_UNSAFE_FILE) from None
        with contextlib.closing(os.fdopen(fd, "rb")) as f:
            _check_private(os.fstat(f.fileno()), directory=False)  # the file we actually opened
            data = f.read(_MAX_FILE_BYTES + 1)
        if len(data) > _MAX_FILE_BYTES:
            raise StoreUnavailable(f"Stored credentials in {self._path} are corrupt: too large")
        try:
            raw = data.decode("utf-8")
        except UnicodeDecodeError:
            raise StoreUnavailable(
                f"Stored credentials in {self._path} are corrupt: not UTF-8"
            ) from None
        return _parse(raw, str(self._path))

    def save(self, creds: Credentials) -> None:
        ensure_private_dir(self._config_dir)
        atomic_write_text(self._path, creds.model_dump_json())

    def clear(self) -> None:
        _clear(self)

    def lock(self) -> filelock.FileLock:
        return self._lock


def open_store(settings: Settings) -> CredentialStore:
    if settings.token_store == "file":
        return FileStore(settings.config_dir)
    return KeyringStore(settings.config_dir)


def device_identity(store: CredentialStore) -> tuple[str, int]:
    """Return the persisted (device_id, created) pair, creating it once under the lock."""
    with store.lock():
        creds = store.load()
        if creds is not None:
            return creds.device_id, creds.device_created
        device_id = secrets.token_hex(8)
        created = int(time.time())
        store.save(Credentials(device_id=device_id, device_created=created))
        return device_id, created


def token_scope(device_id: str, created: int) -> str:
    return f"{device_id}|{created}|Foresatte"
