import json
import socket
import sys
import threading
import time
from pathlib import Path

import pytest

from skolemelding_mcp.auth.relay import Relay, RelayError, forward

URL = "com.cgi.oslomelding.foresatte://oauth?code=C&state=S&iss=https%3A%2F%2Fidporten.no"


def test_relay_roundtrip(tmp_path: Path) -> None:
    with Relay(tmp_path) as relay:
        sender = threading.Thread(target=forward, args=(URL, tmp_path))
        sender.start()
        got = relay.wait(5)
        sender.join(5)
    assert got == URL


def test_relay_rejects_bad_nonce(tmp_path: Path) -> None:
    with Relay(tmp_path) as relay:
        info = json.loads((tmp_path / "relay.json").read_text())
        with socket.create_connection(("127.0.0.1", info["port"]), timeout=2) as conn:
            conn.sendall(f"{'0' * 64} {URL}\n".encode())
        assert relay.wait(0.5) is None


def test_relay_keeps_waiting_after_bad_connection(tmp_path: Path) -> None:
    with Relay(tmp_path) as relay:
        info = json.loads((tmp_path / "relay.json").read_text())

        def send() -> None:
            with socket.create_connection(("127.0.0.1", info["port"]), timeout=2) as conn:
                conn.sendall(b"garbage\n")
            forward(URL, tmp_path)

        sender = threading.Thread(target=send)
        sender.start()
        got = relay.wait(5)
        sender.join(5)
    assert got == URL


def test_relay_ignores_oversized_line(tmp_path: Path) -> None:
    with Relay(tmp_path) as relay:
        info = json.loads((tmp_path / "relay.json").read_text())
        line = f"{info['nonce']} {URL}{'x' * 9000}\n".encode()
        with socket.create_connection(("127.0.0.1", info["port"]), timeout=2) as conn:
            conn.sendall(line)
        assert relay.wait(0.5) is None


def test_relay_file_is_private_and_removed(tmp_path: Path) -> None:
    path = tmp_path / "relay.json"
    with Relay(tmp_path):
        info = json.loads(path.read_text())
        assert set(info) == {"port", "nonce"}
        assert len(info["nonce"]) == 64
        if sys.platform != "win32":
            assert path.stat().st_mode & 0o777 == 0o600
    assert not path.exists()


def test_close_unblocks_wait(tmp_path: Path) -> None:
    with Relay(tmp_path) as relay:
        threading.Timer(0.2, relay.close).start()
        assert relay.wait(10) is None


def test_forward_without_waiting_login(tmp_path: Path) -> None:
    with pytest.raises(RelayError, match="login"):
        forward(URL, tmp_path)


def test_forward_with_stale_relay_file(tmp_path: Path) -> None:
    with Relay(tmp_path):
        stale = (tmp_path / "relay.json").read_text()
    (tmp_path / "relay.json").write_text(stale)
    with pytest.raises(RelayError, match="login"):
        forward(URL, tmp_path)


def _drip(port: int, data: bytes, every: float, stop: threading.Event) -> None:
    """Send ``data`` one byte at a time (a slow-loris client) until done or stopped."""
    try:
        with socket.create_connection(("127.0.0.1", port), timeout=5) as conn:
            for byte in data:
                if stop.wait(every):
                    return
                conn.sendall(bytes([byte]))
    except OSError:
        pass


def test_slow_client_cannot_hold_the_relay_past_its_read_deadline(tmp_path: Path) -> None:
    stop = threading.Event()
    with Relay(tmp_path) as relay:
        info = json.loads((tmp_path / "relay.json").read_text())
        slow = f"{info['nonce']} {URL}\n".encode()
        dripper = threading.Thread(target=_drip, args=(info["port"], slow, 0.1, stop))
        dripper.start()
        threading.Timer(0.3, forward, args=(URL, tmp_path)).start()
        started = time.monotonic()
        got = relay.wait(10)
        elapsed = time.monotonic() - started
        stop.set()
        dripper.join(5)
    assert got == URL
    assert elapsed < 3.5  # the drip (~20 s) was cut off after ~2 s


def test_wait_honours_its_overall_deadline_during_a_read(tmp_path: Path) -> None:
    stop = threading.Event()
    with Relay(tmp_path) as relay:
        info = json.loads((tmp_path / "relay.json").read_text())
        slow = f"{info['nonce']} {URL}\n".encode()
        dripper = threading.Thread(target=_drip, args=(info["port"], slow, 0.05, stop))
        dripper.start()
        started = time.monotonic()
        assert relay.wait(0.5) is None
        elapsed = time.monotonic() - started
        stop.set()
        dripper.join(5)
    assert elapsed < 1.2


def test_wrong_nonce_is_dropped_as_soon_as_it_is_read(tmp_path: Path) -> None:
    with Relay(tmp_path) as relay:
        info = json.loads((tmp_path / "relay.json").read_text())
        bad = socket.create_connection(("127.0.0.1", info["port"]), timeout=5)
        try:
            bad.sendall(f"{'0' * 64} ".encode())  # wrong nonce, then nothing: no newline
            threading.Timer(0.2, forward, args=(URL, tmp_path)).start()
            started = time.monotonic()
            got = relay.wait(10)
            elapsed = time.monotonic() - started
        finally:
            bad.close()
    assert got == URL
    assert elapsed < 1.5  # not held for the 2 s read deadline


def test_cleanup_keeps_a_newer_logins_file(tmp_path: Path) -> None:
    with Relay(tmp_path):
        with Relay(tmp_path):
            pass  # the inner (newer) login finished first and removed its own file
        assert not (tmp_path / "relay.json").exists()
    with Relay(tmp_path) as first:
        del first
        newer = Relay(tmp_path).__enter__()
    try:
        assert json.loads((tmp_path / "relay.json").read_text())["port"]  # newer file kept
    finally:
        newer.__exit__(None, None, None)
    assert not (tmp_path / "relay.json").exists()
