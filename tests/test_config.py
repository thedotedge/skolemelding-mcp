import json
import sys
from pathlib import Path

import pytest

from skolemelding_mcp.config import load_settings


def test_defaults() -> None:
    s = load_settings({})
    assert s.base_url == "https://portal.skoleplattform.no"
    assert s.app_version == "6.0.7"
    assert s.token_store == "keyring"
    assert s.portal_client_id == "consoleAPP"
    assert s.user_agent == "okhttp/4.12.0"
    assert s.redirect_uri == "com.cgi.oslomelding.foresatte://oauth"
    assert s.idporten_issuer == "https://idporten.no"
    assert s.idporten_client_id == "d12dad8a-f092-4a96-8a37-371590825d22"
    assert s.config_dir.name == "skolemelding-mcp"
    assert s.downloads_dir.parts[-2:] == ("Downloads", "skolemelding")


def test_env_overrides() -> None:
    s = load_settings(
        {
            "SKOLEMELDING_BASE_URL": "https://portal.skoleplattform2025.no/",
            "SKOLEMELDING_APP_VERSION": "7.0.0",
            "SKOLEMELDING_TOKEN_STORE": "file",
        }
    )
    assert s.base_url == "https://portal.skoleplattform2025.no"
    assert s.app_version == "7.0.0"
    assert s.token_store == "file"


def test_invalid_token_store() -> None:
    with pytest.raises(ValueError, match="SKOLEMELDING_TOKEN_STORE"):
        load_settings({"SKOLEMELDING_TOKEN_STORE": "foo"})


def test_empty_env_uses_defaults() -> None:
    s = load_settings(
        {
            "SKOLEMELDING_BASE_URL": "",
            "SKOLEMELDING_APP_VERSION": "",
            "SKOLEMELDING_TOKEN_STORE": "",
        }
    )
    assert s.base_url == "https://portal.skoleplattform.no"
    assert s.app_version == "6.0.7"
    assert s.token_store == "keyring"


def test_windows_config_dir_uses_appdata(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(sys, "platform", "win32")
    s = load_settings({"APPDATA": "AppDataRoaming"})
    assert s.config_dir == Path("AppDataRoaming") / "skolemelding-mcp"


def _write_discovered(config_dir: Path, version: str) -> None:
    config_dir.mkdir(parents=True, exist_ok=True)
    payload = {"version": version, "checked_at": 1, "source": "play"}
    (config_dir / "app_version.json").write_text(json.dumps(payload))


def test_default_source() -> None:
    s = load_settings({})
    assert (s.app_version, s.app_version_source) == ("6.0.7", "default")
    assert s.auto_version is True


def test_discovered_file_beats_default() -> None:
    _write_discovered(load_settings({}).config_dir, "6.1.0")
    s = load_settings({})
    assert (s.app_version, s.app_version_source) == ("6.1.0", "discovered")


def test_env_beats_discovered_file() -> None:
    _write_discovered(load_settings({}).config_dir, "6.1.0")
    s = load_settings({"SKOLEMELDING_APP_VERSION": "6.0.5"})
    assert (s.app_version, s.app_version_source) == ("6.0.5", "env")


@pytest.mark.parametrize("bad", ["6.0.6", "not-a-version", "6", "6.0.7"])
def test_discovered_file_ignored_unless_valid_and_newer(bad: str) -> None:
    _write_discovered(load_settings({}).config_dir, bad)
    s = load_settings({})
    assert (s.app_version, s.app_version_source) == ("6.0.7", "default")


def test_corrupt_discovered_file_ignored() -> None:
    d = load_settings({}).config_dir
    d.mkdir(parents=True)
    (d / "app_version.json").write_text("{nope")
    assert load_settings({}).app_version_source == "default"


@pytest.mark.parametrize("value", ["0", "false", "off", "no"])
def test_auto_version_can_be_disabled(value: str) -> None:
    assert load_settings({"SKOLEMELDING_AUTO_VERSION": value}).auto_version is False


def test_app_version_upgrade_is_shared_and_upgrade_only() -> None:
    import dataclasses

    s = load_settings({})
    copy = dataclasses.replace(s, downloads_dir=Path("x"))
    assert s.app_version_ref.upgrade("6.0.6", "discovered") is False
    assert s.app_version_ref.upgrade("6.1.0", "discovered") is True
    assert (copy.app_version, copy.app_version_source) == ("6.1.0", "discovered")


@pytest.mark.parametrize(
    ("raw", "expected"),
    [
        ("https://portal.skoleplattform.no", "https://portal.skoleplattform.no"),
        ("https://Portal.Skoleplattform.no/", "https://portal.skoleplattform.no"),
        ("https://skoleplattform2025.no", "https://skoleplattform2025.no"),
        ("https://portal.skoleplattform2025.no", "https://portal.skoleplattform2025.no"),
        ("https://api.portal.skoleplattform2025.no/", "https://api.portal.skoleplattform2025.no"),
    ],
)
def test_base_url_allowed_hosts(raw: str, expected: str) -> None:
    assert load_settings({"SKOLEMELDING_BASE_URL": raw}).base_url == expected


@pytest.mark.parametrize(
    "raw",
    [
        "http://portal.skoleplattform.no",
        "https://example.test",
        "https://skoleplattform.no",
        "https://evil.skoleplattform.no",
        "https://portal.skoleplattform.no.evil.test",
        "https://evilskoleplattform2025.no",
        "https://portal.skoleplattform.no:8443",
        "https://user@portal.skoleplattform.no",
        "https://user:pw@portal.skoleplattform.no",
        "https://portal.skoleplattform.no/api",
        "https://portal.skoleplattform.no?x=1",
        "https://portal.skoleplattform.no/#x",
        "https://portal.skoleplattform.no#x",
        "portal.skoleplattform.no",
        "https://",
        "https://portal.skoleplattform.no\\@evil.test",
        "https://portal.skoleplattform.no ",
    ],
)
def test_base_url_rejected(raw: str) -> None:
    with pytest.raises(ValueError, match="SKOLEMELDING_BASE_URL"):
        load_settings({"SKOLEMELDING_BASE_URL": raw})


def test_base_url_error_does_not_echo_value() -> None:
    with pytest.raises(ValueError) as info:
        load_settings({"SKOLEMELDING_BASE_URL": "https://SECRET-HOST.test"})
    assert "SECRET-HOST" not in str(info.value)
