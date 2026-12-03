"""Settings for skolemelding-mcp, loaded from environment variables."""

import os
import re
import sys
import threading
from collections.abc import Mapping
from dataclasses import dataclass, field
from pathlib import Path
from typing import Final, Literal
from urllib.parse import urlsplit

from skolemelding_mcp.versionstate import VersionState, is_version

DEFAULT_BASE_URL = "https://portal.skoleplattform.no"
# Latest version on Google Play (2026-11-20).
DEFAULT_APP_VERSION = "6.0.7"
IDPORTEN_ISSUER = "https://idporten.no"
IDPORTEN_CLIENT_ID = "d12dad8a-f092-4a96-8a37-371590825d22"
REDIRECT_URI = "com.cgi.oslomelding.foresatte://oauth"
PORTAL_CLIENT_ID = "consoleAPP"
USER_AGENT = "okhttp/4.12.0"
_APP_DIR = "skolemelding-mcp"
_FALSE = frozenset({"0", "false", "no", "off"})
# Portal hosts: the current portal and the skoleplattform2025.no domain it appears to be
# moving to. Nothing else may receive the token.
PORTAL_HOSTS: Final = frozenset({"portal.skoleplattform.no", "skoleplattform2025.no"})
PORTAL_HOST_SUFFIX: Final = ".skoleplattform2025.no"
_LABEL: Final = r"[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?"
_HOSTNAME: Final = re.compile(rf"{_LABEL}(?:\.{_LABEL})+")

VersionSource = Literal["env", "discovered", "default"]


class InvalidSetting(ValueError):
    """A setting from the environment is invalid. Messages are fixed text, safe to show."""


class InvalidArgument(ValueError):
    """A tool or CLI argument is invalid. Messages are written by us, safe to show."""


def is_portal_host(host: str) -> bool:
    """True for the portal hosts the token may be sent to."""
    return _HOSTNAME.fullmatch(host) is not None and (
        host in PORTAL_HOSTS or host.endswith(PORTAL_HOST_SUFFIX)
    )


def validate_base_url(raw: str) -> str:
    """``https://<portal host>`` (an optional trailing ``/`` dropped) or InvalidSetting.

    No path, query, fragment, user info or port: the URL is only an origin.
    """
    bad = InvalidSetting(
        "SKOLEMELDING_BASE_URL must be https://portal.skoleplattform.no or an "
        "https://…skoleplattform2025.no origin, with no path, port, query or user info."
    )
    value = raw[:-1] if raw.endswith("/") else raw
    if not value.isascii() or any(c.isspace() or c in "\\@?#" for c in value):
        raise bad
    try:
        parts = urlsplit(value)
        port = parts.port
    except ValueError:
        raise bad from None
    host = (parts.hostname or "").lower()
    if (
        parts.scheme.lower() != "https"
        or parts.netloc.lower() != host
        or port is not None
        or parts.path
        or parts.query
        or parts.fragment
        or not is_portal_host(host)
    ):
        raise bad
    return f"https://{host}"


def version_key(value: str) -> tuple[int, ...]:
    return tuple(int(part) for part in value.split("."))


def is_newer(candidate: str, current: str) -> bool:
    """True when ``candidate`` is a valid version strictly greater than ``current``."""
    if not is_version(candidate):
        return False
    if not is_version(current):
        return True
    return version_key(candidate) > version_key(current)


class AppVersion:
    """The effective app version, shared by every component and safe to upgrade at runtime."""

    def __init__(self, value: str, source: VersionSource) -> None:
        self._lock = threading.Lock()
        self._value = value
        self._source: VersionSource = source
        self._previous: tuple[str, VersionSource] | None = None  # last confirmed, if pending

    @property
    def value(self) -> str:
        with self._lock:
            return self._value

    @property
    def source(self) -> VersionSource:
        with self._lock:
            return self._source

    def upgrade(self, value: str, source: VersionSource) -> bool:
        """Adopt ``value`` only if it is strictly newer; returns whether it was adopted.

        The adopted value is a *candidate* until ``confirm()`` (a portal call with it
        succeeded); ``revert()`` goes back to the last confirmed value.
        """
        with self._lock:
            if not is_newer(value, self._value):
                return False
            if self._previous is None:
                self._previous = (self._value, self._source)
            self._value, self._source = value, source
            return True

    @property
    def pending(self) -> bool:
        """True while the current value is an unconfirmed candidate."""
        with self._lock:
            return self._previous is not None

    def confirm(self, sent: str) -> str | None:
        """Mark the candidate as working if it is ``sent`` (the version the accepting portal
        call carried); returns it, or None if nothing matching was pending."""
        with self._lock:
            if self._previous is None or self._value != sent:
                return None
            self._previous = None
            return self._value

    def revert(self, rejected: str) -> bool:
        """Go back to the last confirmed value if ``rejected`` is the pending candidate."""
        with self._lock:
            if self._previous is None or self._value != rejected:
                return False
            (self._value, self._source), self._previous = self._previous, None
            return True

    def __repr__(self) -> str:
        return f"AppVersion({self.value!r}, source={self.source!r})"


@dataclass(frozen=True)
class Settings:
    base_url: str
    app_version_ref: AppVersion
    token_store: Literal["keyring", "file"]
    idporten_issuer: str
    idporten_client_id: str
    redirect_uri: str
    portal_client_id: str
    user_agent: str
    config_dir: Path
    downloads_dir: Path
    auto_version: bool = field(default=True)

    @property
    def app_version(self) -> str:
        return self.app_version_ref.value

    @property
    def app_version_source(self) -> VersionSource:
        return self.app_version_ref.source


def _config_dir(env: Mapping[str, str]) -> Path:
    if sys.platform == "win32":
        appdata = env.get("APPDATA")
        base = Path(appdata) if appdata else Path.home() / "AppData" / "Roaming"
        return base / _APP_DIR
    return Path.home() / ".config" / _APP_DIR


def read_discovered_version(config_dir: Path) -> str | None:
    """The version stored by auto-discovery, if the file is present and valid."""
    version = VersionState.load(config_dir).version
    return version if version is not None and is_version(version) else None


def _app_version(env: Mapping[str, str], config_dir: Path, *, auto: bool) -> AppVersion:
    """Precedence: SKOLEMELDING_APP_VERSION > discovered (if newer and discovery is on) >
    built-in default."""
    from_env = env.get("SKOLEMELDING_APP_VERSION")
    if from_env:
        if not is_version(from_env):
            raise InvalidSetting("SKOLEMELDING_APP_VERSION must look like 6.0.7.")
        return AppVersion(from_env, "env")
    found = read_discovered_version(config_dir) if auto else None
    if found is not None and is_newer(found, DEFAULT_APP_VERSION):
        return AppVersion(found, "discovered")
    return AppVersion(DEFAULT_APP_VERSION, "default")


def load_settings(env: Mapping[str, str] | None = None) -> Settings:
    e: Mapping[str, str] = os.environ if env is None else env
    store = e.get("SKOLEMELDING_TOKEN_STORE") or "keyring"
    if store == "keyring":
        token_store: Literal["keyring", "file"] = "keyring"
    elif store == "file":
        token_store = "file"
    else:
        raise InvalidSetting("SKOLEMELDING_TOKEN_STORE must be 'keyring' or 'file'.")
    config_dir = _config_dir(e)
    auto_version = (e.get("SKOLEMELDING_AUTO_VERSION") or "1").strip().lower() not in _FALSE
    return Settings(
        base_url=validate_base_url(e.get("SKOLEMELDING_BASE_URL") or DEFAULT_BASE_URL),
        app_version_ref=_app_version(e, config_dir, auto=auto_version),
        token_store=token_store,
        idporten_issuer=IDPORTEN_ISSUER,
        idporten_client_id=IDPORTEN_CLIENT_ID,
        redirect_uri=REDIRECT_URI,
        portal_client_id=PORTAL_CLIENT_ID,
        user_agent=USER_AGENT,
        config_dir=config_dir,
        downloads_dir=Path.home() / "Downloads" / "skolemelding",
        auto_version=auto_version,
    )
