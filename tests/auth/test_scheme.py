import plistlib
import sys
from collections.abc import Sequence
from pathlib import Path
from types import TracebackType

import pytest

from skolemelding_mcp.auth.scheme import ensure_registered
from skolemelding_mcp.auth.scheme.linux import exec_arg
from skolemelding_mcp.config import Settings, load_settings

SCHEME = "com.cgi.oslomelding.foresatte"
PYTHON = "/opt/py env/bin/python3"
LSREGISTER = (
    "/System/Library/Frameworks/CoreServices.framework/Frameworks/"
    "LaunchServices.framework/Support/lsregister"
)


@pytest.fixture
def settings() -> Settings:
    return load_settings({})


class Runner:
    def __init__(self, fail: str | None = None, missing: str | None = None) -> None:
        self.calls: list[list[str]] = []
        self.fail = fail
        self.missing = missing

    def __call__(self, args: Sequence[str]) -> int:
        argv = list(args)
        self.calls.append(argv)
        if argv[0] == self.missing:
            raise FileNotFoundError(argv[0])
        return 1 if argv[0] == self.fail else 0


# -- Linux ---------------------------------------------------------------------------------


# Checks POSIX paths and modes; the Linux code itself only runs on Linux.
LINUX_PATHS = pytest.mark.skipif(sys.platform == "win32", reason="POSIX paths and modes")


def _linux_files(home: Path) -> tuple[Path, Path]:
    return (
        home / ".local/share/applications/skolemelding-mcp-handler.desktop",
        home / ".local/share/skolemelding-mcp/login-handler",
    )


@LINUX_PATHS
def test_linux_desktop_file(tmp_path: Path, settings: Settings) -> None:
    runner = Runner()
    ok = ensure_registered(settings, home=tmp_path, platform="linux", runner=runner, python=PYTHON)
    assert ok is True
    desktop, launcher = _linux_files(tmp_path)
    lines = desktop.read_text().splitlines()
    assert "[Desktop Entry]" in lines
    assert "Type=Application" in lines
    assert "NoDisplay=true" in lines
    assert f"MimeType=x-scheme-handler/{SCHEME};" in lines
    # xdg-open's generic mode takes the first word literally: it must never need quotes.
    assert f"Exec=/bin/sh {exec_arg(str(launcher))} %u" in lines
    assert runner.calls[0] == [
        "xdg-mime",
        "default",
        "skolemelding-mcp-handler.desktop",
        f"x-scheme-handler/{SCHEME}",
    ]
    assert runner.calls[1][0] == "update-desktop-database"


@LINUX_PATHS
def test_linux_launcher_runs_the_interpreter(tmp_path: Path, settings: Settings) -> None:
    ensure_registered(settings, home=tmp_path, platform="linux", runner=Runner(), python=PYTHON)
    _, launcher = _linux_files(tmp_path)
    assert launcher.read_text() == (
        f"#!/bin/sh\nexec '{PYTHON}' -m skolemelding_mcp handle-redirect -- \"$@\"\n"
    )
    assert launcher.stat().st_mode & 0o777 == 0o600  # run by /bin/sh: works on noexec homes
    assert launcher.parent.stat().st_mode & 0o777 == 0o700


@pytest.mark.skipif(sys.platform == "win32", reason="needs a POSIX shell")
def test_linux_launcher_passes_the_url_verbatim(tmp_path: Path, settings: Settings) -> None:
    import subprocess

    fake = tmp_path / "it's $py"
    fake.write_text('#!/bin/sh\nprintf "%s\\n" "$@"\n')
    fake.chmod(0o700)
    ensure_registered(settings, home=tmp_path, platform="linux", runner=Runner(), python=str(fake))
    _, launcher = _linux_files(tmp_path)
    url = f"{SCHEME}://oauth?code=a b&state=$x;`y`"
    try:
        out = subprocess.run(["/bin/sh", str(launcher), url], capture_output=True, text=True)
    except PermissionError:
        pytest.skip("temp directory is noexec")
    if out.returncode == 126:
        pytest.skip("temp directory is noexec")
    assert out.stdout.splitlines() == ["-m", "skolemelding_mcp", "handle-redirect", "--", url]


@LINUX_PATHS
def test_linux_exec_quotes_only_when_needed(tmp_path: Path, settings: Settings) -> None:
    home = tmp_path / "my home"
    ensure_registered(settings, home=home, platform="linux", runner=Runner(), python=PYTHON)
    desktop, launcher = _linux_files(home)
    exec_line = next(x for x in desktop.read_text().splitlines() if x.startswith("Exec="))
    assert exec_line == f'Exec=/bin/sh "{launcher}" %u'


def test_exec_arg_escapes_reserved_characters() -> None:
    assert exec_arg("/plain/path") == "/plain/path"
    # Quoting rule escapes " and $ with a backslash; the string rule then doubles backslashes.
    assert exec_arg('/a"b$c%d/x y') == '"/a\\\\"b\\\\$c%%d/x y"'


@LINUX_PATHS
def test_linux_refuses_control_characters_in_home(tmp_path: Path, settings: Settings) -> None:
    home = tmp_path / "a\nMimeType=x"
    assert ensure_registered(settings, home=home, platform="linux", runner=Runner()) is False


@LINUX_PATHS
def test_linux_uses_xdg_data_home(tmp_path: Path, settings: Settings) -> None:
    data = tmp_path / "data"
    env = {"XDG_DATA_HOME": str(data)}
    assert ensure_registered(
        settings, home=tmp_path / "home", platform="linux", runner=Runner(), env=env
    )
    assert (data / "applications/skolemelding-mcp-handler.desktop").exists()
    assert (data / "skolemelding-mcp/login-handler").exists()
    assert not (tmp_path / "home/.local").exists()


@LINUX_PATHS
@pytest.mark.parametrize("value", ["", "relative/data"])
def test_linux_ignores_unset_or_relative_xdg_data_home(
    tmp_path: Path, settings: Settings, value: str
) -> None:
    env = {"XDG_DATA_HOME": value}
    ensure_registered(settings, home=tmp_path, platform="linux", runner=Runner(), env=env)
    desktop, launcher = _linux_files(tmp_path)
    assert desktop.exists() and launcher.exists()


@LINUX_PATHS
def test_linux_rewrites_with_current_python(tmp_path: Path, settings: Settings) -> None:
    ensure_registered(settings, home=tmp_path, platform="linux", runner=Runner(), python="/old")
    ensure_registered(settings, home=tmp_path, platform="linux", runner=Runner(), python="/new")
    _, launcher = _linux_files(tmp_path)
    assert "'/new'" in launcher.read_text()
    assert "'/old'" not in launcher.read_text()


@LINUX_PATHS
def test_linux_without_xdg_mime(tmp_path: Path, settings: Settings) -> None:
    runner = Runner(missing="xdg-mime")
    assert ensure_registered(settings, home=tmp_path, platform="linux", runner=runner) is False


@LINUX_PATHS
def test_linux_update_desktop_database_is_best_effort(tmp_path: Path, settings: Settings) -> None:
    runner = Runner(missing="update-desktop-database")
    assert (
        ensure_registered(
            settings, home=tmp_path, platform="linux", runner=runner, python="/usr/bin/python3"
        )
        is True
    )


# -- Windows -------------------------------------------------------------------------------


class FakeKey:
    def __init__(self, reg: FakeWinreg, path: str) -> None:
        self.reg = reg
        self.path = path

    def __enter__(self) -> FakeKey:
        return self

    def __exit__(
        self,
        exc_type: type[BaseException] | None,
        exc: BaseException | None,
        tb: TracebackType | None,
    ) -> None:
        return None


class FakeWinreg:
    HKEY_CURRENT_USER = 0x80000001
    KEY_WRITE = 0x20006
    REG_SZ = 1

    def __init__(self) -> None:
        self.values: dict[tuple[str, str], tuple[int, str]] = {}

    def CreateKeyEx(self, key: int, sub_key: str, reserved: int = 0, access: int = 0) -> FakeKey:  # noqa: N802
        assert key == self.HKEY_CURRENT_USER
        assert access == self.KEY_WRITE
        return FakeKey(self, sub_key)

    def SetValueEx(  # noqa: N802
        self, key: FakeKey, value_name: str | None, reserved: int, type: int, value: str
    ) -> None:
        self.values[(key.path, value_name or "")] = (type, value)


def test_windows_registry_keys(settings: Settings) -> None:
    reg = FakeWinreg()
    python = r"C:\Users\me\AppData\uv\python.exe"
    ok = ensure_registered(settings, platform="win32", winreg=reg, python=python)
    assert ok is True
    base = rf"Software\Classes\{SCHEME}"
    assert reg.values[(base, "")] == (1, "URL:Skolemelding MCP")
    assert reg.values[(base, "URL Protocol")] == (1, "")
    assert reg.values[(rf"{base}\shell\open\command", "")] == (
        1,
        f'"{python}" -m skolemelding_mcp handle-redirect -- "%1"',
    )


def test_windows_registry_failure(settings: Settings) -> None:
    class Broken(FakeWinreg):
        def CreateKeyEx(  # noqa: N802
            self, key: int, sub_key: str, reserved: int = 0, access: int = 0
        ) -> FakeKey:
            raise OSError("access denied")

    assert ensure_registered(settings, platform="win32", winreg=Broken()) is False


# -- macOS ---------------------------------------------------------------------------------


class MacRunner(Runner):
    """Fakes osacompile by writing a minimal applet bundle."""

    def __init__(self, fail: str | None = None) -> None:
        super().__init__(fail=fail)
        self.script_source = ""

    def __call__(self, args: Sequence[str]) -> int:
        argv = list(args)
        if argv[0] == "osacompile":
            app = Path(argv[argv.index("-o") + 1])
            self.script_source = Path(argv[-1]).read_text()
            (app / "Contents").mkdir(parents=True)
            with (app / "Contents/Info.plist").open("wb") as f:
                plistlib.dump({"CFBundleName": "SkolemeldingLogin", "CFBundleIdentifier": "x"}, f)
        return super().__call__(args)


def _app(home: Path) -> Path:
    return home / "Library/Application Support/skolemelding-mcp/SkolemeldingLogin.app"


def test_macos_bundle_structure(tmp_path: Path, settings: Settings) -> None:
    runner = MacRunner()
    ok = ensure_registered(settings, home=tmp_path, platform="darwin", runner=runner, python=PYTHON)
    assert ok is True
    app = _app(tmp_path)
    with (app / "Contents/Info.plist").open("rb") as f:
        info = plistlib.load(f)
    assert info["CFBundleURLTypes"][0]["CFBundleURLSchemes"] == [SCHEME]
    assert info["CFBundleURLTypes"][0]["CFBundleURLName"] == "Skolemelding MCP login"
    assert info["CFBundleIdentifier"] == "no.skolemelding-mcp.login"
    assert info["LSUIElement"] is True
    assert info["CFBundleName"] == "SkolemeldingLogin"  # osacompile's keys are kept
    tools = [c[0] for c in runner.calls]
    assert tools == ["osacompile", "codesign", LSREGISTER]
    assert runner.calls[1] == ["codesign", "--force", "--deep", "--sign", "-", str(app)]
    assert runner.calls[2] == [LSREGISTER, "-f", str(app)]
    assert "on open location theURL" in runner.script_source
    assert f'quoted form of "{PYTHON}"' in runner.script_source
    assert '" -m skolemelding_mcp handle-redirect -- " & quoted form of theURL' in (
        runner.script_source
    )
    assert "quoted form of theURL" in runner.script_source


def test_macos_applescript_escapes_python_path(tmp_path: Path, settings: Settings) -> None:
    runner = MacRunner()
    ensure_registered(
        settings, home=tmp_path, platform="darwin", runner=runner, python='/a"b\\c/py'
    )
    assert 'quoted form of "/a\\"b\\\\c/py"' in runner.script_source


def test_macos_rebuilds_existing_bundle(tmp_path: Path, settings: Settings) -> None:
    for python in ("/old/python", "/new/python"):
        runner = MacRunner()
        assert ensure_registered(
            settings, home=tmp_path, platform="darwin", runner=runner, python=python
        )
    assert "/new/python" in runner.script_source


@pytest.mark.parametrize("failing", ["osacompile", "codesign", LSREGISTER])
def test_macos_failure_returns_false(tmp_path: Path, settings: Settings, failing: str) -> None:
    runner = MacRunner(fail=failing)
    assert ensure_registered(settings, home=tmp_path, platform="darwin", runner=runner) is False


def test_unknown_platform(settings: Settings) -> None:
    assert ensure_registered(settings, platform="sunos5", runner=Runner()) is False


@pytest.mark.parametrize(
    "python",
    ["python3", "bin/python", "", "/opt/py\n/bin/python", "/opt/py\x00", "/a\tb", "/a\x7f"],
)
def test_linux_refuses_unsafe_interpreter_paths(
    tmp_path: Path, settings: Settings, python: str
) -> None:
    runner = Runner()
    ok = ensure_registered(settings, home=tmp_path, platform="linux", runner=runner, python=python)
    assert ok is False
    assert runner.calls == []
    assert not (tmp_path / ".local/share/applications/skolemelding-mcp-handler.desktop").exists()
