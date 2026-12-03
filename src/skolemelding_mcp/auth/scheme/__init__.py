"""Register this program as the OS handler for the ID-porten redirect link scheme.

The handler command is ``<python> -m skolemelding_mcp handle-redirect <url>``. It is
(re)written on every login so it always points at the current interpreter: ``uvx``
environments move between versions. Registration never raises; ``False`` means the caller
falls back to asking the user to paste the redirect URL.
"""

import logging
import subprocess
import sys
from collections.abc import Callable, Sequence
from pathlib import Path
from typing import Final
from urllib.parse import urlsplit

from skolemelding_mcp.auth.browser import QUIET
from skolemelding_mcp.config import Settings

logger = logging.getLogger("skolemelding_mcp.auth.scheme")

Runner = Callable[[Sequence[str]], int]
# "--" stops option parsing, so a crafted link can never be read as a CLI flag.
MODULE_ARGS: Final = ("-m", "skolemelding_mcp", "handle-redirect", "--")
_RUN_TIMEOUT_SECONDS: Final = 60


def run(args: Sequence[str]) -> int:
    """Run a command quietly and return its exit code. Raises OSError if it is missing."""
    try:
        return subprocess.run(
            list(args), timeout=_RUN_TIMEOUT_SECONDS, check=False, **QUIET
        ).returncode
    except subprocess.TimeoutExpired:
        return 1


def scheme_of(settings: Settings) -> str:
    return urlsplit(settings.redirect_uri).scheme


def ensure_registered(
    settings: Settings,
    *,
    home: Path | None = None,
    platform: str | None = None,
    runner: Runner | None = None,
    winreg: object | None = None,
    python: str | None = None,
) -> bool:
    """Register (or refresh) the link handler. True if the OS should now route the redirect."""
    plat = sys.platform if platform is None else platform
    exe = sys.executable if python is None else python
    home_dir = Path.home() if home is None else home
    run_cmd = run if runner is None else runner
    scheme = scheme_of(settings)
    try:
        if plat == "win32":
            from skolemelding_mcp.auth.scheme import windows

            return windows.register(scheme, exe, winreg=winreg)
        if plat == "darwin":
            from skolemelding_mcp.auth.scheme import macos

            return macos.register(scheme, exe, home=home_dir, runner=run_cmd)
        if plat.startswith("linux") or "bsd" in plat:
            from skolemelding_mcp.auth.scheme import linux

            return linux.register(scheme, exe, home=home_dir, runner=run_cmd)
    except Exception as exc:  # never break login over the handler
        logger.warning("could not register the %s:// handler: %s", scheme, exc)
        return False
    logger.info("no link-handler support on platform %s", plat)
    return False
