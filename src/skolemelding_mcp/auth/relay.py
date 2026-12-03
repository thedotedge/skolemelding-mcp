"""Local relay: hands the OS link-handler's redirect URL to the waiting login process.

The waiting login binds 127.0.0.1 on a random port and writes ``config_dir/relay.json``
(``{"port", "nonce"}``, mode 0600). The handler process (``skolemelding-mcp handle-redirect``)
reads it, connects and sends one line ``<nonce> <url>\\n``. Connections with a wrong nonce or
malformed input are dropped and the relay keeps waiting.

A connection gets 2 s in total to deliver its line (never past ``wait``'s own deadline), and
one with a wrong nonce is dropped as soon as the nonce has arrived, so a local process can't
stall the sign-in. Writing and removing ``relay.json`` happen under ``relay.json.lock``.
"""

import contextlib
import json
import secrets
import socket
import threading
import time
from pathlib import Path
from types import TracebackType
from typing import Final, Self

import filelock

from skolemelding_mcp.fsutil import atomic_write_text, ensure_private_dir
from skolemelding_mcp.jsonutil import read_json_object

RELAY_FILE: Final = "relay.json"
_LOCK_TIMEOUT_SECONDS: Final = 5.0
MAX_LINE: Final = 8 * 1024
_ACCEPT_POLL_SECONDS: Final = 0.2
_CONN_TIMEOUT_SECONDS: Final = 2.0
_NO_LOGIN: Final = (
    "No skolemelding-mcp login is waiting for this sign-in. Start it again with "
    "`skolemelding-mcp login` (or the `login` tool) and finish signing in in the browser."
)


class RelayError(Exception):
    """The redirect could not be handed to a waiting login."""


class Relay:
    def __init__(self, config_dir: Path) -> None:
        self._path = config_dir / RELAY_FILE
        self._file_lock = filelock.FileLock(str(config_dir / f"{RELAY_FILE}.lock"))
        self._nonce = secrets.token_hex(32)
        self._sock: socket.socket | None = None
        self._closed = threading.Event()

    def __enter__(self) -> Self:
        sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        try:
            sock.bind(("127.0.0.1", 0))
            sock.listen(4)
            sock.settimeout(_ACCEPT_POLL_SECONDS)
            port: int = sock.getsockname()[1]
            ensure_private_dir(self._path.parent)
            payload = json.dumps({"port": port, "nonce": self._nonce})
            with self._file_lock.acquire(timeout=_LOCK_TIMEOUT_SECONDS):
                atomic_write_text(self._path, payload, fsync=False)
        except BaseException:
            sock.close()
            raise
        self._sock = sock
        return self

    def __exit__(
        self,
        exc_type: type[BaseException] | None,
        exc: BaseException | None,
        tb: TracebackType | None,
    ) -> None:
        self.close()
        if self._sock is not None:
            self._sock.close()
            self._sock = None
        self._remove_file()

    def _remove_file(self) -> None:
        # Only remove our own file: a newer login may have replaced it. The lock keeps a newer
        # login from writing its file between our check and the unlink.
        try:
            with self._file_lock.acquire(timeout=_LOCK_TIMEOUT_SECONDS):
                if read_json_object(self._path).get("nonce") == self._nonce:
                    with contextlib.suppress(OSError):
                        self._path.unlink()
        except filelock.Timeout:
            pass

    def close(self) -> None:
        """Make a pending or future ``wait`` return ``None`` promptly. Thread-safe."""
        self._closed.set()

    def wait(self, timeout: float) -> str | None:
        """Return the forwarded redirect URL, or ``None`` on timeout or ``close()``."""
        sock = self._sock
        if sock is None:
            raise RuntimeError("Relay.wait() called outside the context manager")
        deadline = time.monotonic() + timeout
        while not self._closed.is_set() and time.monotonic() < deadline:
            try:
                conn, _ = sock.accept()
            except TimeoutError:
                continue
            except OSError:
                return None
            with conn:
                url = self._read(conn, min(deadline, time.monotonic() + _CONN_TIMEOUT_SECONDS))
            if url is not None:
                return url
        return None

    def _read(self, conn: socket.socket, deadline: float) -> str | None:
        """Read one ``<nonce> <url>\\n`` line before ``deadline`` (total, not per recv)."""
        prefix = self._nonce.encode() + b" "
        buf = b""
        checked = False
        try:
            while b"\n" not in buf and len(buf) <= MAX_LINE:
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    return None
                conn.settimeout(remaining)
                chunk = conn.recv(4096)
                if not chunk:
                    break
                buf += chunk
                if not checked and len(buf) >= len(prefix):
                    if not secrets.compare_digest(buf[: len(prefix)], prefix):
                        return None  # wrong nonce: don't wait for the rest
                    checked = True
        except OSError:
            return None
        if time.monotonic() > deadline:
            return None
        line, newline, _ = buf.partition(b"\n")
        if not newline or len(line) > MAX_LINE or not line.startswith(prefix):
            return None
        try:
            text = line[len(prefix) :].decode().strip()
        except UnicodeDecodeError:
            return None
        return text or None


def forward(url: str, config_dir: Path) -> None:
    """Send ``url`` to the login waiting in another process. Raises RelayError if none is."""
    info = read_json_object(config_dir / RELAY_FILE)  # {} when missing or unreadable
    port = info.get("port")
    nonce = info.get("nonce")
    if not isinstance(port, int) or not isinstance(nonce, str):
        raise RelayError(_NO_LOGIN)
    line = f"{nonce} {url.strip()}\n".encode()
    if len(line) > MAX_LINE + 1:
        raise RelayError("The redirect URL is too long.")
    try:
        with socket.create_connection(("127.0.0.1", port), timeout=5) as conn:
            conn.sendall(line)
    except OSError:
        raise RelayError(_NO_LOGIN) from None
