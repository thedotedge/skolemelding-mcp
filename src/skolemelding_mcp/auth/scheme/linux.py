"""Linux: a hidden ``.desktop`` entry for ``x-scheme-handler/<scheme>`` plus ``xdg-mime``."""

import contextlib
import logging
from pathlib import Path
from typing import Final

from skolemelding_mcp.auth.scheme import MODULE_ARGS, Runner
from skolemelding_mcp.fsutil import atomic_write_text

logger = logging.getLogger("skolemelding_mcp.auth.scheme")

DESKTOP_FILE: Final = "skolemelding-mcp-handler.desktop"
_QUOTED: Final = str.maketrans({'"': '\\"', "`": "\\`", "$": "\\$", "\\": "\\\\"})


def exec_arg(arg: str) -> str:
    """Quote one Exec argument per the Desktop Entry spec.

    The quoting rule (backslash before ``"`` `` ` `` ``$`` ``\\``) comes first, then the
    string-value escape doubles every backslash, and ``%`` becomes ``%%``.
    """
    quoted = f'"{arg.translate(_QUOTED)}"'
    return quoted.replace("\\", "\\\\").replace("%", "%%")


def desktop_entry(scheme: str, python: str) -> str:
    exec_line = " ".join([exec_arg(python), *MODULE_ARGS, "%u"])
    return "\n".join(
        [
            "[Desktop Entry]",
            "Type=Application",
            "Name=Skolemelding MCP login",
            "NoDisplay=true",
            "Terminal=false",
            f"Exec={exec_line}",
            f"MimeType=x-scheme-handler/{scheme};",
            "",
        ]
    )


def _safe_interpreter(python: str) -> bool:
    """An absolute POSIX path without control characters (they could break the Exec line)."""
    return python.startswith("/") and not any(ord(c) < 0x20 or ord(c) == 0x7F for c in python)


def register(scheme: str, python: str, *, home: Path, runner: Runner) -> bool:
    if not _safe_interpreter(python):
        logger.info("interpreter path is not absolute or has control characters; not registering")
        return False
    apps = home / ".local" / "share" / "applications"
    apps.mkdir(parents=True, exist_ok=True)
    atomic_write_text(apps / DESKTOP_FILE, desktop_entry(scheme, python), mode=0o644)
    try:
        code = runner(["xdg-mime", "default", DESKTOP_FILE, f"x-scheme-handler/{scheme}"])
    except OSError:
        logger.info("xdg-mime not found; the redirect URL must be pasted")
        return False
    if code != 0:
        logger.info("xdg-mime failed with exit code %d", code)
        return False
    with contextlib.suppress(OSError):  # best effort: xdg-mime alone is enough on most desktops
        runner(["update-desktop-database", str(apps)])
    return True
