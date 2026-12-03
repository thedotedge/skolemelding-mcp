"""Open a URL in the user's default browser without leaking our stdio to the child.

``webbrowser.open`` can spawn ``xdg-open``/a browser that inherits fd 1, which in MCP mode
is the JSON-RPC channel. Here the opener gets /dev/null for stdin, stdout and stderr and
runs in its own session.
"""

import os
import subprocess
import sys
import threading
from collections.abc import Callable
from typing import Final, Protocol, TypedDict


class _Quiet(TypedDict):
    stdin: int
    stdout: int
    stderr: int


# Child processes never see our stdio: in MCP mode fd 1 is the JSON-RPC channel.
QUIET: Final[_Quiet] = {
    "stdin": subprocess.DEVNULL,
    "stdout": subprocess.DEVNULL,
    "stderr": subprocess.DEVNULL,
}


class _Waitable(Protocol):
    def wait(self, timeout: float | None = None) -> int: ...


Popen = Callable[..., _Waitable]


def _startfile(url: str) -> None:
    os.startfile(url)  # pyright: ignore[reportAttributeAccessIssue, reportUnknownMemberType]


def open_url(
    url: str,
    *,
    platform: str | None = None,
    popen: Popen = subprocess.Popen,
    startfile: Callable[[str], object] | None = None,
) -> bool:
    """Open ``url`` in the default browser. True if the opener was launched."""
    plat = sys.platform if platform is None else platform
    try:
        if plat == "win32":
            (_startfile if startfile is None else startfile)(url)
            return True
        if plat == "darwin":
            tool = "open"
        elif plat.startswith("linux") or "bsd" in plat:
            tool = "xdg-open"
        else:
            return False
        proc = popen([tool, url], start_new_session=True, **QUIET)
    except OSError:
        return False
    # Reap the short-lived opener so it doesn't linger as a zombie.
    threading.Thread(target=proc.wait, daemon=True).start()
    return True
