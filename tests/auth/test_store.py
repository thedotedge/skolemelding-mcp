import dataclasses
import re
import stat
import sys
import threading
from collections.abc import Callable, Iterator
from pathlib import Path

import keyring
import keyring.backend
import keyring.backends.fail
import keyring.errors
import pytest

from skolemelding_mcp.auth.store import (
    Credentials,
    StoreUnavailable,
    device_identity,
    open_store,
    token_scope,
)
from skolemelding_mcp.config import Settings, load_settings


class MemoryKeyring(keyring.backend.KeyringBackend):
    priority = 1  # pyright: ignore[reportAssignmentType,reportUnannotatedClassAttribute]

    def __init__(self) -> None:
        super().__init__()
        self.data: dict[tuple[str, str], str] = {}

    def get_password(self, service: str, username: str) -> str | None:
        return self.data.get((service, username))

    def set_password(self, service: str, username: str, password: str) -> None:
        self.data[(service, username)] = password

    def delete_password(self, service: str, username: str) -> None:
        if (service, username) not in self.data:
            raise keyring.errors.PasswordDeleteError("missing")
        del self.data[(service, username)]


@pytest.fixture
def restore_keyring() -> Iterator[None]:
    original = keyring.get_keyring()
    yield
    keyring.set_keyring(original)


def _settings(tmp_path: Path, store: str = "keyring") -> Settings:
    s = load_settings({"SKOLEMELDING_TOKEN_STORE": store})
    return dataclasses.replace(s, config_dir=tmp_path / "cfg")


def _creds(token: str | None = "rt-1") -> Credentials:
    return Credentials(
        refresh_token=token,
        user_name="Test Parent" if token else None,
        device_id="0123456789abcdef",
        device_created=1700000000,
    )


@pytest.mark.usefixtures("restore_keyring")
def test_keyring_roundtrip(tmp_path: Path) -> None:
    backend = MemoryKeyring()
    keyring.set_keyring(backend)
    store = open_store(_settings(tmp_path))
    assert store.load() is None
    store.save(_creds())
    assert ("skolemelding-mcp", "credentials") in backend.data
    loaded = store.load()
    assert loaded == _creds()
    assert loaded is not None and loaded.signed_in
    store.clear()
    after = store.load()
    assert after is not None and not after.signed_in
    assert after.device_id == "0123456789abcdef"
    assert after.device_created == 1700000000
    assert after.user_name is None


@pytest.mark.skipif(sys.platform == "win32", reason="POSIX modes")
def test_file_store_mode_0600(tmp_path: Path) -> None:
    settings = _settings(tmp_path, "file")
    store = open_store(settings)
    assert store.load() is None
    store.save(_creds())
    path = settings.config_dir / "credentials.json"
    assert stat.S_IMODE(path.stat().st_mode) == 0o600
    assert stat.S_IMODE(settings.config_dir.stat().st_mode) == 0o700
    assert store.load() == _creds()
    store.save(_creds("rt-2"))
    assert stat.S_IMODE(path.stat().st_mode) == 0o600
    loaded = store.load()
    assert loaded is not None and loaded.refresh_token == "rt-2"
    store.clear()
    after = store.load()
    assert after is not None and after.refresh_token is None
    assert after.device_id == "0123456789abcdef"
    assert [p.name for p in settings.config_dir.iterdir()] == ["credentials.json"]


@pytest.mark.usefixtures("restore_keyring")
def test_keyring_unavailable_message(tmp_path: Path) -> None:
    keyring.set_keyring(keyring.backends.fail.Keyring())
    store = open_store(_settings(tmp_path))
    with pytest.raises(StoreUnavailable, match="SKOLEMELDING_TOKEN_STORE=file"):
        store.load()
    with pytest.raises(StoreUnavailable, match="SKOLEMELDING_TOKEN_STORE=file"):
        store.save(_creds())


@pytest.mark.usefixtures("restore_keyring")
def test_device_identity_stable(tmp_path: Path) -> None:
    keyring.set_keyring(MemoryKeyring())
    store = open_store(_settings(tmp_path))
    first = device_identity(store)
    second = device_identity(store)
    assert first == second
    assert re.fullmatch(r"[0-9a-f]{16}", first[0])
    stored = store.load()
    assert stored is not None and not stored.signed_in


def test_device_identity_survives_logout(tmp_path: Path) -> None:
    store = open_store(_settings(tmp_path, "file"))
    ident = device_identity(store)
    store.save(
        Credentials(refresh_token="x", user_name="u", device_id=ident[0], device_created=ident[1])
    )
    store.clear()
    assert device_identity(store) == ident


def test_lock_is_cross_store_file(tmp_path: Path) -> None:
    settings = _settings(tmp_path, "file")
    store = open_store(settings)
    with store.lock():
        assert (settings.config_dir / "auth.lock").exists()


def test_token_scope() -> None:
    assert token_scope("0123456789abcdef", 1700000000) == "0123456789abcdef|1700000000|Foresatte"


def _finishes(fn: Callable[[], None]) -> bool:
    ok: list[bool] = []

    def run() -> None:
        fn()
        ok.append(True)

    t = threading.Thread(target=run, daemon=True)
    t.start()
    t.join(timeout=5)
    return bool(ok)


@pytest.mark.usefixtures("restore_keyring")
@pytest.mark.parametrize("kind", ["keyring", "file"])
def test_lock_is_reentrant(tmp_path: Path, kind: str) -> None:
    keyring.set_keyring(MemoryKeyring())
    store = open_store(_settings(tmp_path, kind))

    def nested() -> None:
        with store.lock(), store.lock():
            pass

    assert _finishes(nested)


@pytest.mark.usefixtures("restore_keyring")
@pytest.mark.parametrize("kind", ["keyring", "file"])
def test_device_identity_inside_lock(tmp_path: Path, kind: str) -> None:
    keyring.set_keyring(MemoryKeyring())
    store = open_store(_settings(tmp_path, kind))

    def nested() -> None:
        with store.lock():
            device_identity(store)

    assert _finishes(nested)


def test_credentials_repr_hides_secrets() -> None:
    creds = Credentials(
        refresh_token="rt-SECRET-VALUE",
        user_name="01010112345",
        device_id="0123456789abcdef",
        device_created=1700000000,
    )
    for text in (repr(creds), str(creds)):
        assert "rt-SECRET-VALUE" not in text
        assert "01010112345" not in text


def test_corrupt_blob_does_not_leak_token(tmp_path: Path) -> None:
    s = _settings(tmp_path, "file")
    s.config_dir.mkdir(parents=True)
    # device_created has the wrong type, so the token-like value is echoed by pydantic.
    blob = '{"refresh_token": "rt-LEAKME", "device_id": 5, "device_created": "rt-LEAKME2"}'
    (s.config_dir / "credentials.json").write_text(blob)
    (s.config_dir / "credentials.json").chmod(0o600)
    with pytest.raises(StoreUnavailable) as info:
        open_store(s).load()
    exc = info.value
    assert exc.__cause__ is None
    assert exc.__context__ is None
    for text in (str(exc), repr(exc)):
        assert "LEAKME" not in text


POSIX = pytest.mark.skipif(sys.platform == "win32", reason="POSIX ownership and modes")


def _saved_file_store(tmp_path: Path) -> tuple[Settings, Path]:
    settings = _settings(tmp_path, "file")
    open_store(settings).save(_creds("rt-SECRET"))
    return settings, settings.config_dir / "credentials.json"


def _refused(settings: Settings) -> str:
    with pytest.raises(StoreUnavailable) as info:
        open_store(settings).load()
    text = str(info.value)
    assert "rt-SECRET" not in text
    return text


@POSIX
@pytest.mark.parametrize("mode", [0o644, 0o640, 0o604, 0o660, 0o700, 0o400])
def test_file_store_refuses_a_file_with_other_modes(tmp_path: Path, mode: int) -> None:
    settings, path = _saved_file_store(tmp_path)
    path.chmod(mode)
    assert "0600" in _refused(settings)


@POSIX
def test_file_store_refuses_a_symlink(tmp_path: Path) -> None:
    settings, path = _saved_file_store(tmp_path)
    real = tmp_path / "elsewhere.json"
    path.rename(real)
    path.symlink_to(real)
    _refused(settings)


@POSIX
def test_file_store_refuses_a_non_regular_file(tmp_path: Path) -> None:
    settings, path = _saved_file_store(tmp_path)
    path.unlink()
    path.mkdir(mode=0o600)
    _refused(settings)


@POSIX
@pytest.mark.parametrize("mode", [0o777, 0o770, 0o707, 0o720])
def test_file_store_refuses_a_shared_config_dir(tmp_path: Path, mode: int) -> None:
    settings, _ = _saved_file_store(tmp_path)
    store = open_store(settings)  # (opening a store makes the directory 0700 again)
    settings.config_dir.chmod(mode)
    try:
        with pytest.raises(StoreUnavailable):
            store.load()
    finally:
        settings.config_dir.chmod(0o700)


@POSIX
def test_file_store_refuses_files_owned_by_someone_else(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import os

    assert sys.platform != "win32"  # narrows for pyright; the test is skipped there anyway
    settings, _ = _saved_file_store(tmp_path)
    uid = os.getuid()
    monkeypatch.setattr(os, "getuid", lambda: uid + 1)
    _refused(settings)


@POSIX
def test_file_store_accepts_its_own_private_file(tmp_path: Path) -> None:
    settings, _ = _saved_file_store(tmp_path)
    loaded = open_store(settings).load()
    assert loaded is not None and loaded.refresh_token == "rt-SECRET"
