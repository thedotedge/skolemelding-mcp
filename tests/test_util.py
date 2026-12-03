import stat
import sys
from pathlib import Path

import pytest

from skolemelding_mcp.fsutil import atomic_write_text, ensure_private_dir
from skolemelding_mcp.jsonutil import as_dicts, as_list, as_str, read_json_object
from skolemelding_mcp.versionstate import APP_VERSION_FILE, VersionState


@pytest.mark.skipif(sys.platform == "win32", reason="POSIX modes")
def test_atomic_write_modes(tmp_path: Path) -> None:
    ensure_private_dir(tmp_path / "d")
    assert stat.S_IMODE((tmp_path / "d").stat().st_mode) == 0o700
    atomic_write_text(tmp_path / "d" / "secret", "x")
    atomic_write_text(tmp_path / "d" / "public", "y", mode=0o644, fsync=False)
    assert stat.S_IMODE((tmp_path / "d" / "secret").stat().st_mode) == 0o600
    assert stat.S_IMODE((tmp_path / "d" / "public").stat().st_mode) == 0o644


def test_atomic_write_removes_temp_on_failure(tmp_path: Path) -> None:
    target = tmp_path / "missing-dir-is-a-file"
    target.write_text("old")
    with pytest.raises(OSError):
        atomic_write_text(target / "child", "new")  # parent is not a directory
    atomic_write_text(target, "new")
    assert target.read_text() == "new"
    assert [p.name for p in tmp_path.iterdir()] == [target.name]


def test_json_coercion(tmp_path: Path) -> None:
    assert as_str(1) == "" and as_str("a") == "a"
    assert as_list({"a": 1}) == [] and as_dicts([1, {"a": 1}, "x"]) == [{"a": 1}]
    assert read_json_object(tmp_path / "nope.json") == {}
    (tmp_path / "list.json").write_text("[1]")
    assert read_json_object(tmp_path / "list.json") == {}


def test_version_state_round_trip(tmp_path: Path) -> None:
    assert VersionState.load(tmp_path) == VersionState()
    VersionState("6.1.0", 123.9).save(tmp_path / "cfg")
    assert VersionState.load(tmp_path / "cfg") == VersionState("6.1.0", 123.0)
    (tmp_path / APP_VERSION_FILE).write_text('{"version": 6, "checked_at": true}')
    assert VersionState.load(tmp_path) == VersionState()


@pytest.mark.skipif(sys.platform == "win32", reason="directory fsync is POSIX only")
def test_atomic_write_fsyncs_the_parent_directory(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import os
    import stat

    synced_dirs: list[bool] = []
    real_fsync = os.fsync

    def fsync(fd: int) -> None:
        synced_dirs.append(stat.S_ISDIR(os.fstat(fd).st_mode))
        real_fsync(fd)

    monkeypatch.setattr(os, "fsync", fsync)
    atomic_write_text(tmp_path / "secret", "x")
    assert synced_dirs == [False, True]  # the file, then its directory after the rename
