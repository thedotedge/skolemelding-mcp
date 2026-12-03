from pathlib import Path

import pytest


@pytest.fixture(autouse=True)
def _isolate_home(
    tmp_path_factory: pytest.TempPathFactory, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Never read or write the real config dir (e.g. a discovered app_version.json)."""
    home: Path = tmp_path_factory.mktemp("home")
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.setenv("USERPROFILE", str(home))  # Path.home() on Windows
    monkeypatch.setenv("APPDATA", str(home))
    for name in ("SKOLEMELDING_APP_VERSION", "SKOLEMELDING_AUTO_VERSION", "XDG_DATA_HOME"):
        monkeypatch.delenv(name, raising=False)
