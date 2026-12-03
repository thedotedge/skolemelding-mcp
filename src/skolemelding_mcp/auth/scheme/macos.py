"""macOS: a tiny AppleScript applet that declares the URL scheme, registered with LaunchServices.

The applet (``~/Library/Application Support/skolemelding-mcp/SkolemeldingLogin.app``) is
compiled with ``osacompile``; its ``open location`` handler runs ``handle-redirect``. Editing
``Info.plist`` breaks osacompile's signature, so the bundle is re-signed ad hoc before
``lsregister -f``. Any failure means "paste the URL instead".
"""

import logging
import plistlib
import shutil
import tempfile
from pathlib import Path
from typing import Final

from skolemelding_mcp.auth.scheme import MODULE_ARGS, Runner

logger = logging.getLogger("skolemelding_mcp.auth.scheme")

APP_NAME: Final = "SkolemeldingLogin.app"
BUNDLE_ID: Final = "no.skolemelding-mcp.login"
URL_NAME: Final = "Skolemelding MCP login"
LSREGISTER: Final = (
    "/System/Library/Frameworks/CoreServices.framework/Frameworks/"
    "LaunchServices.framework/Support/lsregister"
)


def app_path(home: Path) -> Path:
    return home / "Library" / "Application Support" / "skolemelding-mcp" / APP_NAME


def applescript_string(value: str) -> str:
    escaped = value.replace("\\", "\\\\").replace('"', '\\"')
    return f'"{escaped}"'


def applet_source(python: str) -> str:
    args = " ".join(MODULE_ARGS)
    return (
        "on open location theURL\n"
        f"\tdo shell script quoted form of {applescript_string(python)} & "
        f'" {args} " & quoted form of theURL\n'
        "end open location\n"
    )


def _patch_info_plist(app: Path, scheme: str) -> None:
    path = app / "Contents" / "Info.plist"
    with path.open("rb") as f:
        info = plistlib.load(f)
    info["CFBundleIdentifier"] = BUNDLE_ID
    info["CFBundleURLTypes"] = [{"CFBundleURLName": URL_NAME, "CFBundleURLSchemes": [scheme]}]
    info["LSUIElement"] = True
    with path.open("wb") as f:
        plistlib.dump(info, f)


def _ok(runner: Runner, args: list[str]) -> bool:
    try:
        code = runner(args)
    except OSError as exc:
        logger.info("%s unavailable: %s", args[0], exc)
        return False
    if code != 0:
        logger.info("%s failed with exit code %d", args[0], code)
        return False
    return True


def register(scheme: str, python: str, *, home: Path, runner: Runner) -> bool:
    app = app_path(home)
    app.parent.mkdir(parents=True, exist_ok=True)
    if app.exists():
        shutil.rmtree(app)  # rebuild so the handler points at the current interpreter
    with tempfile.TemporaryDirectory() as tmp:
        script = Path(tmp) / "handler.applescript"
        script.write_text(applet_source(python), encoding="utf-8")
        if not _ok(runner, ["osacompile", "-o", str(app), str(script)]):
            return False
    _patch_info_plist(app, scheme)
    if not _ok(runner, ["codesign", "--force", "--deep", "--sign", "-", str(app)]):
        return False
    return _ok(runner, [LSREGISTER, "-f", str(app)])
