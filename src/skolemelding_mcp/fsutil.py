"""Private directories and atomic file writes. The only place with POSIX-mode platform guards."""

import contextlib
import os
import sys
import tempfile
from pathlib import Path


def ensure_private_dir(path: Path) -> None:
    """0700 on POSIX."""
    path.mkdir(mode=0o700, parents=True, exist_ok=True)
    if sys.platform != "win32":
        path.chmod(0o700)


def atomic_write_text(path: Path, data: str, *, mode: int = 0o600, fsync: bool = True) -> None:
    """Atomic replace via a temp file. ``mode`` is set before writing, so a secret is never briefly
    readable.
    """
    fd, tmp = tempfile.mkstemp(dir=path.parent, prefix=f".{path.name}-", suffix=".tmp")
    try:
        if sys.platform != "win32":
            os.fchmod(fd, mode)
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            f.write(data)
            f.flush()
            if fsync:
                os.fsync(f.fileno())
        os.replace(tmp, path)
    except BaseException:
        with contextlib.suppress(OSError):
            os.unlink(tmp)
        raise
    if fsync:
        _fsync_dir(path.parent)


def _fsync_dir(directory: Path) -> None:
    """Fsync the directory so the rename is durable (POSIX, best effort)."""
    if sys.platform == "win32":
        return
    with contextlib.suppress(OSError):
        fd = os.open(directory, os.O_RDONLY)
        try:
            os.fsync(fd)
        finally:
            os.close(fd)
