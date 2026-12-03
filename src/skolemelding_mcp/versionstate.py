"""The app-version discovery state file, ``config_dir/app_version.json``.

Kept free of other project imports so both ``config`` (reads it at startup) and
``appversion`` (writes it after a check) can use it without an import cycle.
"""

import json
import re
from dataclasses import dataclass
from pathlib import Path
from typing import Final, Self

from skolemelding_mcp.fsutil import atomic_write_text, ensure_private_dir
from skolemelding_mcp.jsonutil import read_json_object

APP_VERSION_FILE: Final = "app_version.json"
# ASCII digits only (``\\d`` would also match other scripts' digits), bounded lengths.
_VERSION: Final = re.compile(r"[0-9]{1,3}(?:\.[0-9]{1,4}){1,3}")


def is_version(value: str) -> bool:
    """True for 2-4 dot-separated short ASCII integers, e.g. ``6.0.7``."""
    return _VERSION.fullmatch(value) is not None


def _time(value: object) -> float | None:
    if isinstance(value, int | float) and not isinstance(value, bool):
        return float(value)
    return None


@dataclass(frozen=True)
class VersionState:
    """What discovery last stored. Fields are None when missing or of the wrong type.

    ``version`` is the last version known to work with the portal (a version found on Google
    Play is only written here once a portal call with it succeeded). ``checked_at`` is the
    last completed check (the portal accepted the version, or Google Play answered);
    ``failed_at`` the last Play fetch that failed. A file whose version is not a valid
    version string is ignored as a whole.
    """

    version: str | None = None
    checked_at: float | None = None
    failed_at: float | None = None

    @classmethod
    def load(cls, config_dir: Path) -> Self:
        data = read_json_object(config_dir / APP_VERSION_FILE)
        version = data.get("version")
        if version is not None and not (isinstance(version, str) and is_version(version)):
            return cls()  # tampered or corrupt: ignore the file
        return cls(
            version=version,
            checked_at=_time(data.get("checked_at")),
            failed_at=_time(data.get("failed_at")),
        )

    def save(self, config_dir: Path) -> None:
        """Write the state atomically (temp file + rename)."""
        ensure_private_dir(config_dir)
        payload: dict[str, object] = {"version": self.version}
        if self.checked_at is not None:
            payload["checked_at"] = int(self.checked_at)
        if self.failed_at is not None:
            payload["failed_at"] = int(self.failed_at)
        payload["source"] = "play"
        atomic_write_text(config_dir / APP_VERSION_FILE, json.dumps(payload))
