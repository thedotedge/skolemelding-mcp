r"""Windows: per-user URL protocol under ``HKCU\Software\Classes\<scheme>`` (no admin)."""

import importlib
from typing import Protocol, cast

from skolemelding_mcp.auth.scheme import MODULE_ARGS


class _Key(Protocol):
    def __enter__(self) -> object: ...
    def __exit__(self, *args: object) -> object: ...


class WinReg(Protocol):
    """The subset of the ``winreg`` module used here."""

    HKEY_CURRENT_USER: int
    KEY_WRITE: int
    REG_SZ: int

    def CreateKeyEx(  # noqa: N802
        self, key: int, sub_key: str, reserved: int = ..., access: int = ...
    ) -> _Key: ...
    def SetValueEx(  # noqa: N802
        self, key: object, value_name: str | None, reserved: int, type: int, value: str
    ) -> None: ...


def command(python: str) -> str:
    return f'"{python}" {" ".join(MODULE_ARGS)} "%1"'


def register(scheme: str, python: str, *, winreg: object | None = None) -> bool:
    reg = cast(WinReg, importlib.import_module("winreg") if winreg is None else winreg)
    base = rf"Software\Classes\{scheme}"
    hkcu, access, sz = reg.HKEY_CURRENT_USER, reg.KEY_WRITE, reg.REG_SZ
    try:
        with reg.CreateKeyEx(hkcu, base, 0, access) as key:
            reg.SetValueEx(key, "", 0, sz, "URL:Skolemelding MCP")
            reg.SetValueEx(key, "URL Protocol", 0, sz, "")
        with reg.CreateKeyEx(hkcu, rf"{base}\shell\open\command", 0, access) as key:
            reg.SetValueEx(key, "", 0, sz, command(python))
    except OSError:
        return False
    return True
