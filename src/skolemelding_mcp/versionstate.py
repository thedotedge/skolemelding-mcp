"""``config_dir/app_version.json``. No project imports, so config and appversion can both use it."""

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
    """2 to 4 dot-separated short ASCII integers, e.g. ``6.0.7``."""
    return _VERSION.fullmatch(value) is not None


def _time(value: object) -> float | None:
    if isinstance(value, int | float) and not isinstance(value, bool):
        return float(value)
    return None


@dataclass(frozen=True)
class VersionState:
    """Discovery state; fields are None when missing or invalid.

    ``version``: last known to work with the portal. ``checked_at``: last completed check.
    ``failed_at``: last failed Play fetch. An invalid version voids the file.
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
        """Atomic write."""
        ensure_private_dir(config_dir)
        payload: dict[str, object] = {"version": self.version}
        if self.checked_at is not None:
            payload["checked_at"] = int(self.checked_at)
        if self.failed_at is not None:
            payload["failed_at"] = int(self.failed_at)
        payload["source"] = "play"
        atomic_write_text(config_dir / APP_VERSION_FILE, json.dumps(payload))
