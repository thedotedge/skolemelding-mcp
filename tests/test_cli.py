import threading
from pathlib import Path

import pytest

from skolemelding_mcp import cli
from skolemelding_mcp.auth.relay import Relay

URL = "com.cgi.oslomelding.foresatte://oauth?code=C&state=S"


@pytest.fixture
def config_dir(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setenv("APPDATA", str(tmp_path))
    from skolemelding_mcp.config import load_settings

    return load_settings().config_dir


def test_handle_redirect_forwards(config_dir: Path, capsys: pytest.CaptureFixture[str]) -> None:
    with Relay(config_dir) as relay:
        result: list[int] = []
        t = threading.Thread(target=lambda: result.append(cli.main(["handle-redirect", URL])))
        t.start()
        got = relay.wait(5)
        t.join(5)
    assert got == URL
    assert result == [0]
    assert capsys.readouterr().out == ""


def test_handle_redirect_accepts_double_dash(config_dir: Path) -> None:
    with Relay(config_dir) as relay:
        result: list[int] = []
        t = threading.Thread(target=lambda: result.append(cli.main(["handle-redirect", "--", URL])))
        t.start()
        got = relay.wait(5)
        t.join(5)
    assert got == URL
    assert result == [0]


@pytest.mark.parametrize(
    "bad",
    [
        "https://evil.example/?code=C&state=S",
        "com.cgi.oslomelding.foresatte://oauth",
        "com.cgi.oslomelding.foresatte://oauthX?code=C",
        "--help",
    ],
)
def test_handle_redirect_rejects_foreign_urls(
    config_dir: Path, capsys: pytest.CaptureFixture[str], bad: str
) -> None:
    with Relay(config_dir) as relay:
        assert cli.main(["handle-redirect", "--", bad]) == 1
        assert relay.wait(0.3) is None
    out = capsys.readouterr()
    assert out.out == ""
    assert "redirect" in out.err


def test_handle_redirect_without_login(
    config_dir: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    assert cli.main(["handle-redirect", URL]) == 1
    out = capsys.readouterr()
    assert out.out == ""
    assert "login" in out.err


# -- login / status / doctor / logout / serve ---------------------------------------------------

import dataclasses  # noqa: E402
import json  # noqa: E402
from collections.abc import Iterator  # noqa: E402

import httpx  # noqa: E402
import respx  # noqa: E402

from skolemelding_mcp.api.models import Child  # noqa: E402
from skolemelding_mcp.auth.portal import AuthError, PortalTokens  # noqa: E402
from skolemelding_mcp.auth.session import Session  # noqa: E402
from skolemelding_mcp.auth.store import Credentials, open_store  # noqa: E402
from skolemelding_mcp.config import Settings, load_settings  # noqa: E402

BASE = "https://portal.skoleplattform.no"
FNR = "01010112345"  # fake 11-digit national identity number (the portal userName)


def _child(first: str) -> Child:
    return Child(
        id=f"id-{first}",
        first_name=first,
        full_name=f"{first} Testesen",
        school_id=None,
        school_name=None,
        class_name=None,
        on_behalf_of="x",
    )


class FakeApi:
    def __init__(
        self,
        children: list[Child] | Exception,
        parent: str | None | Exception = "Parent Nordmann",
    ) -> None:
        self._children = children
        self._parent = parent

    def children(self) -> list[Child]:
        if isinstance(self._children, Exception):
            raise self._children
        return self._children

    def parent_name(self) -> str | None:
        if isinstance(self._parent, Exception):
            raise self._parent
        return self._parent


def _no_discovery(*args: object, **kwargs: object) -> None:
    del args, kwargs


def _http_500() -> httpx.HTTPStatusError:
    request = httpx.Request("GET", f"{BASE}/api/v1/mobilesettings")
    response = httpx.Response(500, request=request)
    return httpx.HTTPStatusError("500", request=request, response=response)


@pytest.fixture
def env(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Settings:
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setenv("APPDATA", str(tmp_path))
    monkeypatch.setenv("SKOLEMELDING_TOKEN_STORE", "file")
    monkeypatch.delenv("SKOLEMELDING_APP_VERSION", raising=False)
    return dataclasses.replace(load_settings(), config_dir=tmp_path / "cfg")


@pytest.fixture
def router() -> Iterator[respx.MockRouter]:
    with respx.mock(assert_all_called=False) as r:
        yield r


def _sign_in(settings: Settings) -> None:
    open_store(settings).save(
        Credentials(
            refresh_token="R1",
            user_name=FNR,
            device_id="0123456789abcdef",
            device_created=1_700_000_000,
        )
    )


def _use(monkeypatch: pytest.MonkeyPatch, settings: Settings, api: FakeApi | None = None) -> None:
    monkeypatch.setattr(cli, "load_settings", lambda: settings)
    if api is not None:

        def fake_create(session: Session) -> FakeApi:
            del session
            return api

        monkeypatch.setattr(cli.SkolemeldingApi, "create", fake_create)


def _token(router: respx.MockRouter) -> None:
    router.post(f"{BASE}/token").mock(
        return_value=httpx.Response(
            200,
            json={
                "access_token": "A2",
                "refresh_token": "R2",
                "userName": FNR,
                "expires_in": 1800,
                "token_type": "bearer",
                "device_id": "0123456789abcdef",
                "as:client_id": "consoleAPP",
            },
        )
    )


def _update_needed(router: respx.MockRouter, needed: bool) -> None:
    router.get(url__startswith=f"{BASE}/api/myprofile/AppUpdateNeeded").mock(
        return_value=httpx.Response(200, json={"UpdateNeeded": needed})
    )


def test_status_signed_out(
    env: Settings, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    _use(monkeypatch, env)
    assert cli.main(["status"]) == 0
    assert "Not signed in" in capsys.readouterr().out


def test_status_signed_in(
    env: Settings, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    _sign_in(env)
    _use(monkeypatch, env, FakeApi([_child("Ola"), _child("Kari")]))
    assert cli.main(["status"]) == 0
    out = capsys.readouterr().out
    assert "Signed in as: Parent Nordmann" in out and "Ola" in out and "Kari" in out
    assert "App version: 6.0.7 (source: default)" in out and "file" in out
    assert FNR not in out


def test_status_without_display_name(
    env: Settings, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    _sign_in(env)
    _use(monkeypatch, env, FakeApi([_child("Ola")], parent=None))
    assert cli.main(["status"]) == 0
    out = capsys.readouterr().out
    assert "Signed in." in out and FNR not in out


def test_status_http_error_exits_zero_without_traceback(
    env: Settings, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    _sign_in(env)
    _use(monkeypatch, env, FakeApi(_http_500(), parent=_http_500()))
    assert cli.main(["status"]) == 0
    cap = capsys.readouterr()
    assert "Skolemelding returned HTTP 500" in cap.out
    assert "Traceback" not in cap.out + cap.err


def test_status_network_failure_still_exits_zero(
    env: Settings, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    _sign_in(env)
    _use(monkeypatch, env, FakeApi(httpx.ConnectError("down")))
    assert cli.main(["status"]) == 0
    out = capsys.readouterr().out
    assert "network error" in out.lower() and FNR not in out


def test_doctor_ok(
    env: Settings,
    monkeypatch: pytest.MonkeyPatch,
    router: respx.MockRouter,
    capsys: pytest.CaptureFixture[str],
) -> None:
    _sign_in(env)
    _token(router)
    _update_needed(router, False)
    _use(monkeypatch, env, FakeApi([_child("Ola")]))
    assert cli.main(["doctor"]) == 0
    out = capsys.readouterr().out
    assert "✓ token refresh" in out
    assert "✓ read children" in out
    assert "✓ app version 6.0.7 accepted" in out
    assert "App version: 6.0.7 (source: default)" in out


def test_doctor_reports_version_rejection(
    env: Settings,
    monkeypatch: pytest.MonkeyPatch,
    router: respx.MockRouter,
    capsys: pytest.CaptureFixture[str],
) -> None:
    _sign_in(env)
    _token(router)
    _update_needed(router, True)
    router.get(url__startswith="https://play.google.com/").mock(
        return_value=httpx.Response(200, text="<html>layout changed</html>")
    )
    _use(monkeypatch, env, FakeApi([_child("Ola")]))
    assert cli.main(["doctor"]) == 0  # a warning, not a failure
    out = capsys.readouterr().out
    assert "✗" not in out
    assert "⚠ app version 6.0.7: the portal says a newer Skolemelding app exists" in out
    assert "SKOLEMELDING_APP_VERSION" in out
    assert "↑" not in out


def test_doctor_reports_discovered_version(
    env: Settings,
    monkeypatch: pytest.MonkeyPatch,
    router: respx.MockRouter,
    capsys: pytest.CaptureFixture[str],
) -> None:
    _sign_in(env)
    _token(router)
    _update_needed(router, True)
    play = router.get(url__startswith="https://play.google.com/").mock(
        return_value=httpx.Response(200, text='x[[["6.1.0"]],[[[34]]]]')
    )
    _use(monkeypatch, env, FakeApi([_child("Ola")]))
    assert cli.main(["doctor"]) == 0
    out = capsys.readouterr().out
    assert "↑ discovered app version 6.1.0 (was 6.0.7)" in out
    assert "authorization" not in play.calls.last.request.headers
    assert (env.config_dir / "app_version.json").exists()


def test_doctor_does_not_confirm_a_version_the_portal_calls_outdated(
    env: Settings,
    monkeypatch: pytest.MonkeyPatch,
    router: respx.MockRouter,
    capsys: pytest.CaptureFixture[str],
) -> None:
    _sign_in(env)
    _token(router)
    _update_needed(router, True)  # outdated, whatever version is sent
    router.get(url__startswith="https://play.google.com/").mock(
        return_value=httpx.Response(200, text='x[[["6.1.0"]],[[[34]]]]')
    )
    _use(monkeypatch, env, FakeApi([_child("Ola")]))
    assert cli.main(["doctor"]) == 0
    out = capsys.readouterr().out
    assert "⚠ app version 6.1.0: the portal still says a newer Skolemelding app exists" in out
    assert env.app_version_ref.pending
    state = json.loads((env.config_dir / "app_version.json").read_text())
    assert state["version"] == "6.0.7"  # the outdated candidate never became last-known-good


def test_doctor_confirms_a_discovered_version_the_portal_accepts(
    env: Settings,
    monkeypatch: pytest.MonkeyPatch,
    router: respx.MockRouter,
    capsys: pytest.CaptureFixture[str],
) -> None:
    _sign_in(env)
    _token(router)

    def needed(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, json={"UpdateNeeded": request.url.params["version"] != "6.1.0"})

    router.get(url__startswith=f"{BASE}/api/myprofile/AppUpdateNeeded").mock(side_effect=needed)
    router.get(url__startswith="https://play.google.com/").mock(
        return_value=httpx.Response(200, text='x[[["6.1.0"]],[[[34]]]]')
    )
    _use(monkeypatch, env, FakeApi([_child("Ola")]))
    assert cli.main(["doctor"]) == 0
    assert "✓ app version 6.1.0 accepted" in capsys.readouterr().out
    assert not env.app_version_ref.pending
    state = json.loads((env.config_dir / "app_version.json").read_text())
    assert state["version"] == "6.1.0"


def test_doctor_env_version_is_never_discovered(
    env: Settings,
    monkeypatch: pytest.MonkeyPatch,
    router: respx.MockRouter,
    capsys: pytest.CaptureFixture[str],
) -> None:
    pinned = dataclasses.replace(
        env, app_version_ref=load_settings({"SKOLEMELDING_APP_VERSION": "6.0.5"}).app_version_ref
    )
    _sign_in(pinned)
    _token(router)
    _update_needed(router, True)
    play = router.get(url__startswith="https://play.google.com/").mock(
        return_value=httpx.Response(200, text='x[[["6.1.0"]],[[[34]]]]')
    )
    _use(monkeypatch, pinned, FakeApi([_child("Ola")]))
    assert cli.main(["doctor"]) == 0
    out = capsys.readouterr().out
    assert "App version: 6.0.5 (source: env)" in out
    assert "⚠ app version 6.0.5" in out
    assert not play.called


def test_doctor_http_error_is_a_failed_check(
    env: Settings,
    monkeypatch: pytest.MonkeyPatch,
    router: respx.MockRouter,
    capsys: pytest.CaptureFixture[str],
) -> None:
    _sign_in(env)
    _token(router)
    _use(monkeypatch, env, FakeApi(_http_500()))
    assert cli.main(["doctor"]) == 1
    cap = capsys.readouterr()
    assert "✗ read children: Skolemelding returned HTTP 500" in cap.out
    assert "Traceback" not in cap.out + cap.err


def test_doctor_version_check_http_error(
    env: Settings,
    monkeypatch: pytest.MonkeyPatch,
    router: respx.MockRouter,
    capsys: pytest.CaptureFixture[str],
) -> None:
    _sign_in(env)
    _token(router)
    router.get(url__startswith=f"{BASE}/api/myprofile/AppUpdateNeeded").mock(
        return_value=httpx.Response(500)
    )
    _use(monkeypatch, env, FakeApi([_child("Ola")]))
    assert cli.main(["doctor"]) == 1
    assert "✗ app version" in capsys.readouterr().out


def test_doctor_not_signed_in(
    env: Settings, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    _use(monkeypatch, env, FakeApi([]))
    assert cli.main(["doctor"]) == 1
    assert "✗ token refresh" in capsys.readouterr().out


def test_doctor_network_error(
    env: Settings,
    monkeypatch: pytest.MonkeyPatch,
    router: respx.MockRouter,
    capsys: pytest.CaptureFixture[str],
) -> None:
    _sign_in(env)
    router.post(f"{BASE}/token").mock(side_effect=httpx.ConnectError("down"))
    _use(monkeypatch, env, FakeApi([]))
    assert cli.main(["doctor"]) == 1
    assert "network error" in capsys.readouterr().out.lower()


def test_logout_clears_and_calls_portal(
    env: Settings,
    monkeypatch: pytest.MonkeyPatch,
    router: respx.MockRouter,
    capsys: pytest.CaptureFixture[str],
) -> None:
    _sign_in(env)
    _token(router)
    out = router.post(f"{BASE}/api/MyProfile/logout").mock(return_value=httpx.Response(200))
    _use(monkeypatch, env)
    assert cli.main(["logout"]) == 0
    assert out.call_count == 1
    creds = open_store(env).load()
    assert creds is not None and creds.refresh_token is None
    assert creds.device_id == "0123456789abcdef"
    assert "Signed out." in capsys.readouterr().out


def test_login_success(
    env: Settings, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    def fake_login(session: Session, settings: Settings) -> PortalTokens:
        return PortalTokens("A", "R", FNR, 1800)

    _use(monkeypatch, env, FakeApi([_child("Ola"), _child("Kari")]))
    monkeypatch.setattr(cli, "login_interactive", fake_login)
    monkeypatch.setattr(cli, "maybe_discover", _no_discovery)
    assert cli.main(["login"]) == 0
    cap = capsys.readouterr()
    assert cap.out == ""
    assert "Signed in as Parent Nordmann. Children: Ola, Kari." in cap.err
    assert FNR not in cap.err


def test_login_without_display_name(
    env: Settings, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    def fake_login(session: Session, settings: Settings) -> PortalTokens:
        return PortalTokens("A", "R", FNR, 1800)

    _use(monkeypatch, env, FakeApi([_child("Ola")], parent=_http_500()))
    monkeypatch.setattr(cli, "login_interactive", fake_login)
    monkeypatch.setattr(cli, "maybe_discover", _no_discovery)
    assert cli.main(["login"]) == 0
    err = capsys.readouterr().err
    assert "Signed in. Children: Ola." in err and FNR not in err


def test_login_http_error_after_sign_in(
    env: Settings, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    def fake_login(session: Session, settings: Settings) -> PortalTokens:
        return PortalTokens("A", "R", FNR, 1800)

    _use(monkeypatch, env, FakeApi(_http_500()))
    monkeypatch.setattr(cli, "login_interactive", fake_login)
    monkeypatch.setattr(cli, "maybe_discover", _no_discovery)
    assert cli.main(["login"]) == 1
    cap = capsys.readouterr()
    assert "Signed in as Parent Nordmann." in cap.err
    assert "Skolemelding returned HTTP 500" in cap.err
    assert "Traceback" not in cap.out + cap.err


def test_login_reports_discovered_version(
    env: Settings, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    def fake_login(session: Session, settings: Settings) -> PortalTokens:
        return PortalTokens("A", "R", FNR, 1800)

    calls: list[Settings] = []

    def fake_discover(session: Session, settings: Settings, **kw: object) -> str:
        calls.append(settings)
        return "6.1.0"

    _use(monkeypatch, env, FakeApi([_child("Ola")]))
    monkeypatch.setattr(cli, "login_interactive", fake_login)
    monkeypatch.setattr(cli, "maybe_discover", fake_discover)
    assert cli.main(["login"]) == 0
    assert calls == [env]
    assert "6.1.0" in capsys.readouterr().err


VERSION_ERROR = {"error": "unsupported_version", "error_description": "Update the app"}


def test_login_rejected_version_is_discovered_and_retried(
    env: Settings,
    monkeypatch: pytest.MonkeyPatch,
    router: respx.MockRouter,
    capsys: pytest.CaptureFixture[str],
) -> None:
    def fake_login(session: Session, settings: Settings) -> PortalTokens:
        return session.complete_login("idp-access-token")

    tokens = router.post(f"{BASE}/token").mock(
        side_effect=[
            httpx.Response(400, json=VERSION_ERROR),
            httpx.Response(200, json={"access_token": "A", "refresh_token": "R", "userName": FNR}),
        ]
    )
    exchange = router.post(f"{BASE}/api/exchange-app-token").mock(
        return_value=httpx.Response(200, json={"authCode": "AUTHCODE"})
    )
    router.post(f"{BASE}/api/deviceinfo/save").mock(return_value=httpx.Response(200))
    router.get(url__startswith="https://play.google.com/").mock(
        return_value=httpx.Response(200, text='x[[["6.1.0"]],[[[34]]]]')
    )
    _use(monkeypatch, env, FakeApi([_child("Ola")]))
    monkeypatch.setattr(cli, "login_interactive", fake_login)
    monkeypatch.setattr(cli, "maybe_discover", _no_discovery)
    assert cli.main(["login"]) == 0
    cap = capsys.readouterr()
    assert cap.out == ""
    assert "App version updated to 6.1.0 (was 6.0.7)." in cap.err
    assert "Signed in as Parent Nordmann." in cap.err
    assert tokens.call_count == 2 and exchange.call_count == 2
    assert "app_version=6.1.0" in tokens.calls.last.request.content.decode()
    assert FNR not in cap.err


def test_doctor_rescues_a_rejected_version_and_rechecks(
    env: Settings,
    monkeypatch: pytest.MonkeyPatch,
    router: respx.MockRouter,
    capsys: pytest.CaptureFixture[str],
) -> None:
    _sign_in(env)
    router.post(f"{BASE}/token").mock(
        side_effect=[
            httpx.Response(400, json=VERSION_ERROR),
            httpx.Response(200, json={"access_token": "A", "refresh_token": "R", "userName": FNR}),
        ]
    )
    update = router.get(url__startswith=f"{BASE}/api/myprofile/AppUpdateNeeded").mock(
        return_value=httpx.Response(200, json={"UpdateNeeded": False})
    )
    router.get(url__startswith="https://play.google.com/").mock(
        return_value=httpx.Response(200, text='x[[["6.1.0"]],[[[34]]]]')
    )
    _use(monkeypatch, env, FakeApi([_child("Ola")]))
    assert cli.main(["doctor"]) == 0
    out = capsys.readouterr().out
    assert "↑ discovered app version 6.1.0 (was 6.0.7)" in out
    assert "✓ token refresh" in out
    assert "✓ app version 6.1.0 accepted" in out
    assert update.calls.last.request.url.params["version"] == "6.1.0"


def test_doctor_rechecks_after_discovery(
    env: Settings,
    monkeypatch: pytest.MonkeyPatch,
    router: respx.MockRouter,
    capsys: pytest.CaptureFixture[str],
) -> None:
    _sign_in(env)
    _token(router)

    def needed(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, json={"UpdateNeeded": request.url.params["version"] != "6.1.0"})

    router.get(url__startswith=f"{BASE}/api/myprofile/AppUpdateNeeded").mock(side_effect=needed)
    router.get(url__startswith="https://play.google.com/").mock(
        return_value=httpx.Response(200, text='x[[["6.1.0"]],[[[34]]]]')
    )
    _use(monkeypatch, env, FakeApi([_child("Ola")]))
    assert cli.main(["doctor"]) == 0
    out = capsys.readouterr().out
    assert "⚠ app version 6.0.7" in out
    assert "↑ discovered app version 6.1.0 (was 6.0.7)" in out
    assert "✓ app version 6.1.0 accepted" in out


def test_logout_http_error(
    env: Settings,
    monkeypatch: pytest.MonkeyPatch,
    router: respx.MockRouter,
    capsys: pytest.CaptureFixture[str],
) -> None:
    _sign_in(env)
    router.post(f"{BASE}/token").mock(side_effect=httpx.ReadTimeout("slow"))
    _use(monkeypatch, env)
    assert cli.main(["logout"]) == 0  # local credentials are cleared anyway
    assert "Traceback" not in capsys.readouterr().err


def test_national_id_never_in_output_or_logs(
    env: Settings,
    monkeypatch: pytest.MonkeyPatch,
    router: respx.MockRouter,
    capsys: pytest.CaptureFixture[str],
    caplog: pytest.LogCaptureFixture,
) -> None:
    import logging

    def fake_login(session: Session, settings: Settings) -> PortalTokens:
        tokens = PortalTokens("A", "R", FNR, 1800)
        logging.getLogger("skolemelding_mcp.test").debug("tokens: %r", tokens)
        return tokens

    _sign_in(env)
    _token(router)
    _update_needed(router, False)
    _use(monkeypatch, env, FakeApi([_child("Ola")]))
    monkeypatch.setattr(cli, "login_interactive", fake_login)
    with caplog.at_level(logging.DEBUG):
        for command in ("login", "status", "doctor"):
            cli.main([command])
    cap = capsys.readouterr()
    assert FNR not in cap.out + cap.err
    for record in caplog.records:
        assert FNR not in record.getMessage()


@pytest.mark.parametrize(
    ("exc", "text"),
    [
        (httpx.ConnectError("x"), "network error"),
        (KeyboardInterrupt(), "cancelled"),
        (AuthError("bad things"), "bad things"),
    ],
)
def test_login_errors(
    env: Settings,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    exc: BaseException,
    text: str,
) -> None:
    def boom(session: Session, settings: Settings) -> PortalTokens:
        raise exc

    _use(monkeypatch, env)
    monkeypatch.setattr(cli, "login_interactive", boom)
    assert cli.main(["login"]) == 1
    assert text in capsys.readouterr().err.lower()


def test_no_args_does_not_print_to_stdout_before_serving(
    env: Settings, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    ran: list[str] = []

    class FakeServer:
        def run(self, transport: str = "stdio") -> None:
            ran.append(transport)

    built: list[dict[str, object]] = []

    def fake_build(settings: Settings, **kw: object) -> FakeServer:
        del settings
        built.append(kw)
        return FakeServer()

    monkeypatch.setattr(cli, "build_server", fake_build)
    assert cli.main([]) == 0
    assert ran == ["stdio"]
    assert built == [{"discover_app_version": True}]
    assert capsys.readouterr().out == ""


def test_serve_pins_httpx_loggers_to_warning(
    env: Settings, monkeypatch: pytest.MonkeyPatch
) -> None:
    import logging

    class FakeServer:
        def run(self, transport: str = "stdio") -> None:
            del transport

    monkeypatch.setenv("SKOLEMELDING_LOG_LEVEL", "DEBUG")

    def fake_build(settings: Settings, **kw: object) -> FakeServer:
        del settings, kw
        return FakeServer()

    monkeypatch.setattr(cli, "build_server", fake_build)
    for name in ("httpx", "httpcore"):
        monkeypatch.setattr(logging.getLogger(name), "level", logging.NOTSET)
    assert cli.main([]) == 0
    assert logging.getLogger("httpx").level == logging.WARNING
    assert logging.getLogger("httpcore").level == logging.WARNING


def test_help_hides_handle_redirect(capsys: pytest.CaptureFixture[str]) -> None:
    with pytest.raises(SystemExit):
        cli.main(["--help"])
    out = capsys.readouterr().out
    assert "handle-redirect" not in out
    assert "doctor" in out
