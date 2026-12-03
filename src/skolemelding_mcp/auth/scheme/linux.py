"""Linux: a hidden ``.desktop`` entry for ``x-scheme-handler/<scheme>`` plus ``xdg-mime``.

``Exec`` runs a small launcher script, so it stays a bare path plus ``%u``: xdg-open's generic
mode (no desktop environment) takes the first word literally, quotes included.
"""

import contextlib
import logging
import re
from pathlib import Path
from typing import Final

from skolemelding_mcp.auth.scheme import MODULE_ARGS, Runner
from skolemelding_mcp.fsutil import atomic_write_text

logger = logging.getLogger("skolemelding_mcp.auth.scheme")

DESKTOP_FILE: Final = "skolemelding-mcp-handler.desktop"
LAUNCHER: Final = "login-handler"
_QUOTED: Final = str.maketrans({'"': '\\"', "`": "\\`", "$": "\\$", "\\": "\\\\"})
# Reserved characters of the Desktop Entry spec: an argument holding one must be quoted.
_RESERVED: Final = re.compile(r"[\s\"'\\><~|&;$*?#()`%]")


def exec_arg(arg: str) -> str:
    """Quote one Exec argument only if the Desktop Entry spec requires it."""
    if not _RESERVED.search(arg):
        return arg
    quoted = f'"{arg.translate(_QUOTED)}"'
    return quoted.replace("\\", "\\\\").replace("%", "%%")


def _sh_quote(arg: str) -> str:
    return "'" + arg.replace("'", "'\\''") + "'"


def launcher_script(python: str) -> str:
    args = " ".join([_sh_quote(python), *MODULE_ARGS])
    return f'#!/bin/sh\nexec {args} "$@"\n'


def desktop_entry(scheme: str, launcher: Path) -> str:
    return "\n".join(
        [
            "[Desktop Entry]",
            "Type=Application",
            "Name=Skolemelding MCP login",
            "NoDisplay=true",
            "Terminal=false",
            f"Exec={exec_arg(str(launcher))} %u",
            f"MimeType=x-scheme-handler/{scheme};",
            "",
        ]
    )


def _safe_interpreter(python: str) -> bool:
    """Absolute and free of control characters."""
    return python.startswith("/") and not any(ord(c) < 0x20 or ord(c) == 0x7F for c in python)


def register(scheme: str, python: str, *, home: Path, runner: Runner) -> bool:
    if not _safe_interpreter(python):
        logger.info("interpreter path is not absolute or has control characters; not registering")
        return False
    share = home / ".local" / "share"
    launcher = share / "skolemelding-mcp" / LAUNCHER
    launcher.parent.mkdir(parents=True, exist_ok=True)
    atomic_write_text(launcher, launcher_script(python), mode=0o700)
    apps = share / "applications"
    apps.mkdir(parents=True, exist_ok=True)
    atomic_write_text(apps / DESKTOP_FILE, desktop_entry(scheme, launcher), mode=0o644)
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
