import dataclasses
import json
import logging
import threading
import time
from collections.abc import Iterator
from pathlib import Path
from urllib.parse import parse_qs

import filelock
import httpx
import pytest
import respx

from skolemelding_mcp.auth.portal import AppVersionRejected, AuthError, NotSignedIn
from skolemelding_mcp.auth.session import Session
from skolemelding_mcp.auth.store import (
    Credentials,
    CredentialStore,
    StoreUnavailable,
    open_store,
)
from skolemelding_mcp.config import Settings, load_settings
from skolemelding_mcp.http import PLAY_STORE_URL, ForbiddenRequest, PortalHttp, ResponseTooLarge

BASE = "https://portal.skoleplattform.no"
DEVICE = "0123456789abcdef"


class Clock:
    def __init__(self, now: float = 1_000_000.0) -> None:
        self.now = now

    def __call__(self) -> float:
        return self.now


class FakePortal:
    """Models the live /token behaviour: refresh tokens rotate and old ones are rejected."""

    def __init__(self, current_refresh: str = "R1") -> None:
        self.current_refresh: str | None = current_refresh
        self.issued = int(current_refresh[1:]) if current_refresh[1:].isdigit() else 1
        self.refresh_bodies: list[dict[str, list[str]]] = []
        self.valid_access: set[str] = set()
        self.login_bodies: list[dict[str, list[str]]] = []
        self.device_registered: list[str] = []

    def _issue(self) -> httpx.Response:
        self.issued += 1
        access = f"A{self.issued}"
        self.current_refresh = f"R{self.issued}"
        self.valid_access.add(access)
        return httpx.Response(
            200,
            json={
                "access_token": access,
                "refresh_token": self.current_refresh,
                "userName": "parent-user",
                "expires_in": 1800,
                "token_type": "bearer",
                "device_id": DEVICE,
                "as:client_id": "consoleAPP",
            },
        )

    def token(self, request: httpx.Request) -> httpx.Response:
        body = parse_qs(request.content.decode())
        if body["grant_type"] == ["password"]:
            self.login_bodies.append(body)
            return self._issue()
        self.refresh_bodies.append(body)
        if body["refresh_token"] != [self.current_refresh]:
            return httpx.Response(
                400,
                json={
                    "error": "invalid_refresh_token",
                    "error_description": "Refresh token does not exist",
                },
            )
        return self._issue()

    def mount(self, router: respx.MockRouter) -> None:
        router.post(f"{BASE}/token").mock(side_effect=self.token)
        router.post(f"{BASE}/api/exchange-app-token").mock(
            return_value=httpx.Response(200, json={"authCode": "AUTHCODE"})
        )

        def device(request: httpx.Request) -> httpx.Response:
            self.device_registered.append(request.headers["authorization"])
            return httpx.Response(200, text='"ok"')

        router.post(f"{BASE}/api/deviceinfo/save").mock(side_effect=device)


@pytest.fixture
def settings(tmp_path: Path) -> Settings:
    s = load_settings({"SKOLEMELDING_TOKEN_STORE": "file"})
    return dataclasses.replace(s, config_dir=tmp_path / "cfg")


@pytest.fixture
def router() -> Iterator[respx.MockRouter]:
    with respx.mock(assert_all_called=False) as r:
        yield r


def _signed_in_store(settings: Settings, refresh: str = "R1") -> CredentialStore:
    store = open_store(settings)
    store.save(
        Credentials(
            refresh_token=refresh,
            user_name="parent-user",
            device_id=DEVICE,
            device_created=1_700_000_000,
        )
    )
    return store


def _refresh_token(store: CredentialStore) -> str | None:
    creds = store.load()
    assert creds is not None
    return creds.refresh_token


def test_bearer_refreshes_from_store_and_saves_rotated_token(
    settings: Settings, router: respx.MockRouter
) -> None:
    portal = FakePortal("R1")
    portal.mount(router)
    store = _signed_in_store(settings)
    with PortalHttp(settings) as http:
        session = Session(http, settings, store, clock=Clock())
        assert session.bearer() == "A2"
        assert session.bearer() == "A2"  # cached in memory, no second refresh
    assert len(portal.refresh_bodies) == 1
    assert portal.refresh_bodies[0]["refresh_token"] == ["R1"]
    assert portal.refresh_bodies[0]["username"] == ["parent-user"]
    assert _refresh_token(store) == "R2"
    raw = (settings.config_dir / "credentials.json").read_text()
    assert "A2" not in raw  # access token is never persisted


def test_bearer_not_signed_in(settings: Settings, router: respx.MockRouter) -> None:
    FakePortal().mount(router)
    with PortalHttp(settings) as http:
        session = Session(http, settings, open_store(settings), clock=Clock())
        with pytest.raises(NotSignedIn, match="uvx skolemelding-mcp login"):
            session.bearer()


def test_session_proactive_refresh(settings: Settings, router: respx.MockRouter) -> None:
    portal = FakePortal("R1")
    portal.mount(router)
    clock = Clock()
    store = _signed_in_store(settings)
    with PortalHttp(settings) as http:
        session = Session(http, settings, store, clock=clock)
        assert session.bearer() == "A2"
        clock.now += 24 * 60
        assert session.bearer() == "A2"
        assert len(portal.refresh_bodies) == 1
        clock.now += 2 * 60  # +26 min since the token was obtained
        assert session.bearer() == "A3"
    assert len(portal.refresh_bodies) == 2
    assert portal.refresh_bodies[1]["refresh_token"] == ["R2"]
    assert _refresh_token(store) == "R3"


def test_session_refresh_on_401_once(settings: Settings, router: respx.MockRouter) -> None:
    portal = FakePortal("R1")
    portal.mount(router)
    seen: list[str] = []
    replies = [httpx.Response(401), httpx.Response(200, json={"ok": True})]

    def api(request: httpx.Request) -> httpx.Response:
        seen.append(request.headers["authorization"])
        return replies.pop(0)

    router.get(f"{BASE}/api/MyProfile/GetChildInfo").mock(side_effect=api)
    store = _signed_in_store(settings)
    with PortalHttp(settings) as http:
        session = Session(http, settings, store, clock=Clock())
        r = session.call("GET", "/api/MyProfile/GetChildInfo")
    assert r.status_code == 200
    assert seen == ["Bearer A2", "Bearer A3"]
    assert len(portal.refresh_bodies) == 2
    assert _refresh_token(store) == "R3"


def test_session_second_401_raises_not_signed_in(
    settings: Settings, router: respx.MockRouter
) -> None:
    portal = FakePortal("R1")
    portal.mount(router)
    api = router.get(f"{BASE}/api/MyProfile/GetChildInfo").mock(return_value=httpx.Response(401))
    with PortalHttp(settings) as http:
        session = Session(http, settings, _signed_in_store(settings), clock=Clock())
        with pytest.raises(NotSignedIn):
            session.call("GET", "/api/MyProfile/GetChildInfo")
    assert api.call_count == 2
    assert len(portal.refresh_bodies) == 2


def test_call_passes_params_and_json(settings: Settings, router: respx.MockRouter) -> None:
    FakePortal("R1").mount(router)
    route = router.post(f"{BASE}/api/messagesearchmobile/").mock(
        return_value=httpx.Response(200, json=[])
    )
    with PortalHttp(settings) as http:
        session = Session(http, settings, _signed_in_store(settings), clock=Clock())
        session.call("POST", "/api/messagesearchmobile/", json={"Page": 1})
    assert json.loads(route.calls.last.request.content) == {"Page": 1}


def test_concurrent_refresh_uses_latest_token(settings: Settings, router: respx.MockRouter) -> None:
    """Review Focus 1: another process rotated the refresh token while A held R1 in memory."""
    portal = FakePortal("R1")
    portal.mount(router)
    clock = Clock()
    with PortalHttp(settings) as http:
        # Process A: signed in with R1, takes its first access token (rotates R1 -> R2).
        store_a = _signed_in_store(settings, "R1")
        session_a = Session(http, settings, store_a, clock=clock)
        assert session_a.bearer() == "A2"
        # Process B (e.g. the CLI) has its own store object on the same backing file and
        # refreshes: R2 -> R3. A's last-seen token R2 is now dead on the server.
        session_b = Session(http, settings, open_store(settings), clock=clock)
        assert session_b.bearer() == "A3"
        assert portal.current_refresh == "R3"
        # A's access token ages out; A must re-read the store under the lock and use R3.
        clock.now += 26 * 60
        assert session_a.bearer() == "A4"
    assert [b["refresh_token"] for b in portal.refresh_bodies] == [["R1"], ["R2"], ["R3"]]
    assert _refresh_token(store_a) == "R4"


def test_concurrent_refresh_external_write(settings: Settings, router: respx.MockRouter) -> None:
    """Variant: another process writes a rotated token straight into the store."""
    portal = FakePortal("R1")
    portal.mount(router)
    store = _signed_in_store(settings, "R1")
    # "Another process" rotated R1 -> R2 on the server and saved R2 before A ever refreshes.
    portal.current_refresh = "R2"
    portal.issued = 2
    _signed_in_store(settings, "R2")
    with PortalHttp(settings) as http:
        session = Session(http, settings, store, clock=Clock())
        assert session.bearer() == "A3"
    assert portal.refresh_bodies[0]["refresh_token"] == ["R2"]
    assert _refresh_token(store) == "R3"


def test_threads_share_one_refresh(settings: Settings, router: respx.MockRouter) -> None:
    portal = FakePortal("R1")
    portal.mount(router)
    store = _signed_in_store(settings)
    results: list[str] = []
    errors: list[BaseException] = []
    with PortalHttp(settings) as http:
        session = Session(http, settings, store, clock=Clock())

        def worker() -> None:
            try:
                results.append(session.bearer())
            except BaseException as exc:  # pragma: no cover - surfaced below
                errors.append(exc)

        threads = [threading.Thread(target=worker) for _ in range(8)]
        for t in threads:
            t.start()
        for t in threads:
            t.join(timeout=10)
    assert not errors
    assert results == ["A2"] * 8
    assert len(portal.refresh_bodies) == 1


def test_lock_timeout_raises_auth_error(settings: Settings, router: respx.MockRouter) -> None:
    portal = FakePortal("R1")
    portal.mount(router)
    store = _signed_in_store(settings)
    other = filelock.FileLock(str(settings.config_dir / "auth.lock"))
    with other, PortalHttp(settings) as http:
        session = Session(http, settings, store, clock=Clock(), lock_timeout=0.2)
        with pytest.raises(AuthError, match="another skolemelding-mcp process"):
            session.bearer()
    assert portal.refresh_bodies == []


def test_rejected_refresh_keeps_store(settings: Settings, router: respx.MockRouter) -> None:
    portal = FakePortal("R9")  # server no longer knows R1
    portal.mount(router)
    store = _signed_in_store(settings, "R1")
    with PortalHttp(settings) as http:
        session = Session(http, settings, store, clock=Clock())
        with pytest.raises(NotSignedIn) as exc:
            session.bearer()
    assert "R1" not in str(exc.value)
    assert _refresh_token(store) == "R1"


def test_expired_clears_after_relogin_elsewhere(
    settings: Settings, router: respx.MockRouter
) -> None:
    FakePortal("R9").mount(router)  # server no longer knows R1
    store = _signed_in_store(settings, "R1")
    with PortalHttp(settings) as http:
        session = Session(http, settings, store, clock=Clock())
        assert session.expired is False
        with pytest.raises(NotSignedIn):
            session.bearer()
        assert session.expired is True
        # Another process (e.g. the CLI) signs in again and stores a new refresh token.
        _signed_in_store(settings, "R9")
        assert session.expired is False


def test_expired_while_store_has_no_token(settings: Settings, router: respx.MockRouter) -> None:
    FakePortal("R9").mount(router)
    store = _signed_in_store(settings, "R1")
    with PortalHttp(settings) as http:
        session = Session(http, settings, store, clock=Clock())
        with pytest.raises(NotSignedIn):
            session.bearer()
        store.clear()
        assert session.expired is True


def test_complete_login(settings: Settings, router: respx.MockRouter) -> None:
    portal = FakePortal("R1")
    portal.mount(router)
    store = open_store(settings)
    with PortalHttp(settings) as http:
        session = Session(http, settings, store, clock=Clock())
        tokens = session.complete_login("idp-at")
        assert tokens.refresh_token == "R2"
        assert session.bearer() == "A2"  # no refresh needed right after login
    creds = store.load()
    assert creds is not None
    assert creds.refresh_token == "R2"
    assert creds.user_name == "parent-user"
    scope = portal.login_bodies[0]["scope"][0]
    assert scope == f"{creds.device_id}|{creds.device_created}|Foresatte"
    assert portal.device_registered == ["Bearer A2"]
    assert portal.refresh_bodies == []


def test_complete_login_reuses_device_identity(
    settings: Settings, router: respx.MockRouter
) -> None:
    portal = FakePortal("R1")
    portal.mount(router)
    store = _signed_in_store(settings, "R1")
    store.clear()
    with PortalHttp(settings) as http:
        Session(http, settings, store, clock=Clock()).complete_login("idp-at")
    assert portal.login_bodies[0]["scope"] == [f"{DEVICE}|1700000000|Foresatte"]


def test_complete_login_device_registration_failure_does_not_save(
    settings: Settings, router: respx.MockRouter
) -> None:
    FakePortal("R1").mount(router)
    router.post(f"{BASE}/api/deviceinfo/save").mock(return_value=httpx.Response(500))
    store = open_store(settings)
    with PortalHttp(settings) as http:
        session = Session(http, settings, store, clock=Clock())
        with pytest.raises(AuthError):
            session.complete_login("idp-at")
        with pytest.raises(NotSignedIn):
            session.bearer()
    creds = store.load()
    assert creds is None or not creds.signed_in


def test_logout(settings: Settings, router: respx.MockRouter) -> None:
    FakePortal("R1").mount(router)
    out = router.post(f"{BASE}/api/MyProfile/logout").mock(return_value=httpx.Response(200))
    store = _signed_in_store(settings)
    with PortalHttp(settings) as http:
        session = Session(http, settings, store, clock=Clock())
        session.bearer()
        session.logout()
        with pytest.raises(NotSignedIn):
            session.bearer()
    assert out.calls.last.request.headers["authorization"] == "Bearer A2"
    creds = store.load()
    assert creds is not None
    assert not creds.signed_in
    assert creds.device_id == DEVICE


def test_logout_ignores_portal_failure(
    settings: Settings, router: respx.MockRouter, caplog: pytest.LogCaptureFixture
) -> None:
    FakePortal("R1").mount(router)
    router.post(f"{BASE}/api/MyProfile/logout").mock(side_effect=httpx.ConnectError("down"))
    store = _signed_in_store(settings)
    with PortalHttp(settings) as http, caplog.at_level(logging.DEBUG):
        session = Session(http, settings, store, clock=Clock())
        session.bearer()
        session.logout()
    creds = store.load()
    assert creds is not None and not creds.signed_in
    assert "A2" not in caplog.text
    assert "R2" not in caplog.text


LOGOUT_FAILURES = [
    ResponseTooLarge("too big"),
    ForbiddenRequest("not allowed"),
    AuthError("portal said no"),
    httpx.ReadTimeout("slow"),
    ValueError("bad json"),
]


@pytest.mark.parametrize("failure", LOGOUT_FAILURES, ids=lambda e: type(e).__name__)
def test_logout_clears_credentials_whatever_the_portal_logout_raises(
    settings: Settings,
    router: respx.MockRouter,
    monkeypatch: pytest.MonkeyPatch,
    failure: Exception,
) -> None:
    FakePortal("R1").mount(router)

    def broken_logout(http: PortalHttp, bearer: str) -> None:
        raise failure

    monkeypatch.setattr("skolemelding_mcp.auth.session.portal_logout", broken_logout)
    store = _signed_in_store(settings)
    with PortalHttp(settings) as http:
        session = Session(http, settings, store, clock=Clock())
        session.bearer()
        session.logout()
        with pytest.raises(NotSignedIn):
            session.bearer()
    creds = store.load()
    assert creds is not None and not creds.signed_in


@pytest.mark.parametrize("failure", LOGOUT_FAILURES, ids=lambda e: type(e).__name__)
def test_logout_clears_credentials_whatever_the_token_refresh_raises(
    settings: Settings,
    router: respx.MockRouter,
    monkeypatch: pytest.MonkeyPatch,
    failure: Exception,
) -> None:
    out = router.post(f"{BASE}/api/MyProfile/logout").mock(return_value=httpx.Response(200))

    def broken_refresh(*args: object, **kwargs: object) -> None:
        raise failure

    monkeypatch.setattr("skolemelding_mcp.auth.session.portal_refresh", broken_refresh)
    store = _signed_in_store(settings)
    with PortalHttp(settings) as http:
        Session(http, settings, store, clock=Clock()).logout()
    creds = store.load()
    assert creds is not None and not creds.signed_in
    assert out.call_count == 0  # no access token: the portal step is skipped


def test_logout_when_signed_out_does_not_call_portal(
    settings: Settings, router: respx.MockRouter
) -> None:
    out = router.post(f"{BASE}/api/MyProfile/logout").mock(return_value=httpx.Response(200))
    with PortalHttp(settings) as http:
        Session(http, settings, open_store(settings), clock=Clock()).logout()
    assert out.call_count == 0


VERSION_ERROR = httpx.Response(
    400, json={"error": "unsupported_version", "error_description": "Update the app"}
)


def _play(router: respx.MockRouter, version: str) -> respx.Route:
    return router.get(PLAY_STORE_URL).mock(
        return_value=httpx.Response(200, text=f'x[[["{version}"]],[[[34]]]]')
    )


def _reject_first_token_call(router: respx.MockRouter, portal: FakePortal) -> None:
    """The first /token call rejects the app version; later ones reach the fake portal."""
    calls: list[str] = []

    def token(request: httpx.Request) -> httpx.Response:
        calls.append(parse_qs(request.content.decode())["app_version"][0])
        return VERSION_ERROR if len(calls) == 1 else portal.token(request)

    router.post(f"{BASE}/token").mock(side_effect=token)


def test_app_version_rejected(settings: Settings, router: respx.MockRouter) -> None:
    """Review Focus 3: a version-rejecting token endpoint raises AppVersionRejected."""
    FakePortal("R1").mount(router)
    router.post(f"{BASE}/token").mock(return_value=VERSION_ERROR)
    play = _play(router, "6.0.7")  # Google Play has nothing newer
    with PortalHttp(settings) as http:
        session = Session(http, settings, _signed_in_store(settings), clock=Clock())
        with pytest.raises(AppVersionRejected) as exc:
            session.bearer()
        with pytest.raises(AppVersionRejected):
            session.bearer()
    assert "6.0.7" in str(exc.value)
    assert "SKOLEMELDING_APP_VERSION" in str(exc.value)
    assert play.call_count == 1  # the rescue is throttled


def test_refresh_rejected_version_discovers_and_retries(
    settings: Settings, router: respx.MockRouter
) -> None:
    portal = FakePortal("R1")
    portal.mount(router)
    _reject_first_token_call(router, portal)
    play = _play(router, "6.1.0")
    store = _signed_in_store(settings)
    with PortalHttp(settings) as http:
        session = Session(http, settings, store, clock=Clock())
        assert session.bearer() == "A2"
    assert settings.app_version == "6.1.0"
    assert portal.refresh_bodies[-1]["app_version"] == ["6.1.0"]
    assert "authorization" not in play.calls.last.request.headers
    assert _refresh_token(store) == "R2"


def test_complete_login_rejected_version_discovers_and_retries(
    settings: Settings, router: respx.MockRouter
) -> None:
    portal = FakePortal("R1")
    portal.mount(router)
    _reject_first_token_call(router, portal)
    _play(router, "6.1.0")
    store = open_store(settings)
    with PortalHttp(settings) as http:
        tokens = Session(http, settings, store, clock=Clock()).complete_login("IDP")
    assert tokens.refresh_token == "R2"
    assert portal.login_bodies[-1]["app_version"] == ["6.1.0"]
    creds = store.load()
    assert creds is not None and creds.signed_in


def test_complete_login_retry_failure_asks_to_sign_in_again(
    settings: Settings, router: respx.MockRouter
) -> None:
    portal = FakePortal("R1")
    portal.mount(router)
    router.post(f"{BASE}/token").mock(return_value=VERSION_ERROR)
    exchanges = router.post(f"{BASE}/api/exchange-app-token").mock(
        side_effect=[
            httpx.Response(200, json={"authCode": "AUTHCODE"}),
            httpx.Response(400),  # the ID-porten token was single-use
        ]
    )
    _play(router, "6.1.0")
    with PortalHttp(settings) as http:
        session = Session(http, settings, open_store(settings), clock=Clock())
        with pytest.raises(AuthError) as exc:
            session.complete_login("IDP")
    assert exchanges.call_count == 2
    assert "6.1.0" in str(exc.value) and "sign in again" in str(exc.value).lower()


def test_logout_from_fresh_process_refreshes_then_logs_out(
    settings: Settings, router: respx.MockRouter
) -> None:
    portal = FakePortal("R1")
    portal.mount(router)
    out = router.post(f"{BASE}/api/MyProfile/logout").mock(return_value=httpx.Response(200))
    store = _signed_in_store(settings)
    with PortalHttp(settings) as http:
        Session(http, settings, store, clock=Clock()).logout()
    assert out.calls.last.request.headers["authorization"] == "Bearer A2"
    assert _refresh_token(store) is None


def test_refresh_forces_a_new_token_and_rotates(
    settings: Settings, router: respx.MockRouter
) -> None:
    portal = FakePortal("R1")
    portal.mount(router)
    store = _signed_in_store(settings)
    with PortalHttp(settings) as http:
        session = Session(http, settings, store, clock=Clock())
        assert session.bearer() == "A2"
        assert session.refresh() == "A3"  # forced even though A2 is still fresh
        assert session.bearer() == "A3"
    assert _refresh_token(store) == "R3"


# -- session generation: a sign-out or sign-in in another process -------------------------------


def _generation(store: CredentialStore) -> str | None:
    creds = store.load()
    assert creds is not None
    return creds.generation


def test_login_rotates_generation_and_refresh_preserves_it(
    settings: Settings, router: respx.MockRouter
) -> None:
    portal = FakePortal("R1")
    portal.mount(router)
    store = open_store(settings)
    clock = Clock()
    with PortalHttp(settings) as http:
        session = Session(http, settings, store, clock=clock)
        session.complete_login("idp-at")
        first = _generation(store)
        assert first
        session.refresh()
        assert _generation(store) == first
        session.complete_login("idp-at")
        assert _generation(store) not in (None, first)


def test_logout_rotates_generation(settings: Settings, router: respx.MockRouter) -> None:
    FakePortal("R1").mount(router)
    router.post(f"{BASE}/api/MyProfile/logout").mock(return_value=httpx.Response(200))
    store = open_store(settings)
    with PortalHttp(settings) as http:
        session = Session(http, settings, store, clock=Clock())
        session.complete_login("idp-at")
        before = _generation(store)
        session.logout()
    assert _generation(store) not in (None, before)


def test_logout_in_another_process_signs_this_session_out(
    settings: Settings, router: respx.MockRouter
) -> None:
    from skolemelding_mcp.api import SkolemeldingApi

    portal = FakePortal("R1")
    portal.mount(router)
    fixtures = Path(__file__).parent.parent / "fixtures"
    settings_json = json.loads((fixtures / "mobilesettings.json").read_text())
    child_info = json.loads((fixtures / "get_child_info.json").read_text())
    ms = router.get(url__startswith=f"{BASE}/api/v1/mobilesettings").mock(
        return_value=httpx.Response(200, json=settings_json)
    )
    router.get(f"{BASE}/api/MyProfile/GetChildInfo").mock(
        return_value=httpx.Response(200, json=child_info)
    )
    clock = Clock()
    with PortalHttp(settings) as http:
        session = Session(http, settings, open_store(settings), clock=clock)
        session.complete_login("idp-at")
        api = SkolemeldingApi.create(session)
        assert api.children()
        calls = ms.call_count
        open_store(settings).clear()  # `skolemelding-mcp logout` in another process
        # Detected on the very next tool call: no grace period for serving cached data.
        for _ in range(2):
            with pytest.raises(NotSignedIn):
                api.children()
            with pytest.raises(NotSignedIn):
                api.parent_name()
        with pytest.raises(NotSignedIn):
            session.bearer()
    assert ms.call_count == calls  # nothing was fetched or served from the cache


def test_sign_in_in_another_process_is_adopted_on_the_next_generation_check(
    settings: Settings, router: respx.MockRouter
) -> None:
    portal = FakePortal("R1")
    portal.mount(router)
    clock = Clock()
    with PortalHttp(settings) as http:
        session = Session(http, settings, open_store(settings), clock=clock)
        session.complete_login("idp-at")
        first = session.current_generation()
        assert session.bearer() == "A2"
        other = Session(http, settings, open_store(settings), clock=clock)
        other.complete_login("idp-at")  # issues A3/R3 with a new generation
        second = session.current_generation()  # no clock advance needed
        assert second not in (None, first)
        assert session.bearer() == "A4"  # the old access token was dropped at once
    assert portal.refresh_bodies[-1]["refresh_token"] == ["R3"]


def test_login_in_another_process_replaces_the_cached_token(
    settings: Settings, router: respx.MockRouter
) -> None:
    portal = FakePortal("R1")
    portal.mount(router)
    clock = Clock()
    with PortalHttp(settings) as http:
        session = Session(http, settings, open_store(settings), clock=clock)
        session.complete_login("idp-at")
        assert session.bearer() == "A2"
        other = Session(http, settings, open_store(settings), clock=clock)
        other.complete_login("idp-at")  # issues A3/R3 with a new generation
        clock.now += 6
        assert session.bearer() == "A4"  # dropped A2 and refreshed with the new R3
    assert portal.refresh_bodies[-1]["refresh_token"] == ["R3"]


def test_generation_is_checked_at_most_every_five_seconds(
    settings: Settings, router: respx.MockRouter
) -> None:
    FakePortal("R1").mount(router)
    store = open_store(settings)
    clock = Clock()
    with PortalHttp(settings) as http:
        session = Session(http, settings, store, clock=clock)
        session.complete_login("idp-at")
        loads = 0
        real_load = store.load

        def counting_load() -> Credentials | None:
            nonlocal loads
            loads += 1
            return real_load()

        store.load = counting_load  # type: ignore[method-assign]
        for _ in range(5):
            session.bearer()
        assert loads == 0
        clock.now += 5
        session.bearer()
        assert loads == 1


# -- app-version rescue: lock scope and candidate handling --------------------------------------


def _lock_is_free(settings: Settings) -> bool:
    """Try the auth lock from another thread (and another lock instance), without waiting."""
    result: list[bool] = []

    def probe() -> None:
        lock = filelock.FileLock(str(settings.config_dir / "auth.lock"))
        try:
            lock.acquire(timeout=0)
        except filelock.Timeout:
            result.append(False)
        else:
            lock.release()
            result.append(True)

    t = threading.Thread(target=probe)
    t.start()
    t.join(5)
    return result == [True]


def test_rescue_reads_play_without_the_auth_lock_and_reloads_credentials(
    settings: Settings, router: respx.MockRouter
) -> None:
    portal = FakePortal("R1")
    portal.mount(router)
    _reject_first_token_call(router, portal)
    store = _signed_in_store(settings)
    seen: list[bool] = []

    def play(request: httpx.Request) -> httpx.Response:
        del request
        seen.append(_lock_is_free(settings))
        # Meanwhile another process rotated the refresh token.
        portal.current_refresh = "R7"
        portal.issued = 7
        other = open_store(settings)
        creds = other.load()
        assert creds is not None
        other.save(creds.model_copy(update={"refresh_token": "R7"}))
        return httpx.Response(200, text='x[[["6.1.0"]],[[[34]]]]')

    router.get(PLAY_STORE_URL).mock(side_effect=play)
    with PortalHttp(settings) as http:
        session = Session(http, settings, store, clock=Clock())
        assert session.bearer() == "A8"
    assert seen == [True]
    assert portal.refresh_bodies[-1]["refresh_token"] == ["R7"]
    assert portal.refresh_bodies[-1]["app_version"] == ["6.1.0"]
    assert _refresh_token(store) == "R8"
    state = json.loads((settings.config_dir / "app_version.json").read_text())
    assert state["version"] == "6.1.0"  # confirmed by the successful refresh


def test_candidate_rejected_on_retry_reverts(settings: Settings, router: respx.MockRouter) -> None:
    FakePortal("R1").mount(router)
    router.post(f"{BASE}/token").mock(return_value=VERSION_ERROR)
    _play(router, "6.1.0")
    with PortalHttp(settings) as http:
        session = Session(http, settings, _signed_in_store(settings), clock=Clock())
        with pytest.raises(AppVersionRejected):
            session.bearer()
    assert settings.app_version == "6.0.7"


def test_startup_discovery_and_refresh_rescue_do_not_deadlock(
    settings: Settings, router: respx.MockRouter
) -> None:
    """Discovery (needs the session) runs while a refresh (holding the session) rescues."""
    from skolemelding_mcp.appversion import maybe_discover

    portal = FakePortal("R1")
    portal.mount(router)
    store = _signed_in_store(settings)
    _play(router, "6.1.0")
    router.get(url__startswith=f"{BASE}/api/myprofile/AppUpdateNeeded").mock(
        return_value=httpx.Response(200, json={"UpdateNeeded": True})
    )
    errors: list[BaseException] = []
    calls = 0

    with PortalHttp(settings) as http:
        session = Session(http, settings, store, clock=Clock())

        def discover() -> None:
            try:
                maybe_discover(session, settings)
            except Exception as exc:  # pragma: no cover - reported below
                errors.append(exc)

        def token(request: httpx.Request) -> httpx.Response:
            nonlocal calls
            calls += 1
            if calls == 1:
                # The refresh holds the session and the auth lock: start discovery now, let it
                # reach the session, then reject the version so the refresh has to rescue.
                threading.Thread(target=discover, name="discovery").start()
                time.sleep(0.3)
                return VERSION_ERROR
            return portal.token(request)

        router.post(f"{BASE}/token").mock(side_effect=token)

        refresher = threading.Thread(target=session.refresh, name="refresh")
        refresher.start()
        refresher.join(10)
        assert not refresher.is_alive(), "refresh deadlocked"
        for t in threading.enumerate():
            if t.name == "discovery":
                t.join(10)
                assert not t.is_alive(), "discovery deadlocked"
    assert not errors
    assert settings.app_version == "6.1.0"


# -- rotation persistence ------------------------------------------------------------------------


class FlakyStore:
    """Wraps a store; ``save`` fails the next ``failures`` times."""

    def __init__(self, inner: CredentialStore, failures: int) -> None:
        self.inner = inner
        self.failures = failures
        self.saves = 0

    def load(self) -> Credentials | None:
        return self.inner.load()

    def save(self, creds: Credentials) -> None:
        self.saves += 1
        if self.failures > 0:
            self.failures -= 1
            raise StoreUnavailable("keychain locked")
        self.inner.save(creds)

    def clear(self) -> None:
        self.inner.clear()

    def lock(self) -> filelock.FileLock:
        return self.inner.lock()


def test_rotated_token_save_is_retried(settings: Settings, router: respx.MockRouter) -> None:
    FakePortal("R1").mount(router)
    store = FlakyStore(_signed_in_store(settings), failures=2)
    sleeps: list[float] = []
    with PortalHttp(settings) as http:
        session = Session(http, settings, store, clock=Clock(), sleep=sleeps.append)
        assert session.bearer() == "A2"
        assert session.save_warning is None
    assert store.saves == 3 and len(sleeps) == 2
    assert _refresh_token(store.inner) == "R2"


def test_unsaved_rotation_keeps_working_in_memory(
    settings: Settings, router: respx.MockRouter, caplog: pytest.LogCaptureFixture
) -> None:
    portal = FakePortal("R1")
    portal.mount(router)
    store = FlakyStore(_signed_in_store(settings), failures=100)
    clock = Clock()
    with caplog.at_level(logging.DEBUG), PortalHttp(settings) as http:
        session = Session(http, settings, store, clock=clock, sleep=lambda _: None)
        assert session.bearer() == "A2"
        assert session.save_warning is not None
        assert "skolemelding-mcp login" in session.save_warning
        assert session.refresh() == "A3"  # used the unsaved R2 kept in memory
    assert portal.refresh_bodies[-1]["refresh_token"] == ["R2"]
    errors = [r for r in caplog.records if r.levelno >= logging.ERROR]
    assert errors
    text = "\n".join(r.getMessage() for r in caplog.records)
    for secret in ("R2", "A2", "R3", "A3", "parent-user"):
        assert secret not in text


class UnclearableStore(FlakyStore):
    """Saves always fail, and so does clearing."""

    def clear(self) -> None:
        raise StoreUnavailable("keychain locked")


@pytest.mark.parametrize("clear_fails", [False, True])
def test_failed_relogin_save_reports_failure_and_never_restores_the_prior_account(
    settings: Settings, router: respx.MockRouter, clear_fails: bool
) -> None:
    portal = FakePortal("R1")
    portal.mount(router)
    inner = _signed_in_store(settings)  # the prior account
    prior = _generation(inner)
    store_type = UnclearableStore if clear_fails else FlakyStore
    store = store_type(inner, failures=0)
    clock = Clock()
    with PortalHttp(settings) as http:
        session = Session(http, settings, store, clock=clock, sleep=lambda _: None)
        assert session.bearer() == "A2"
        store.failures = 100  # the keychain now refuses every save
        with pytest.raises(AuthError) as exc:
            session.complete_login("idp-at")
        assert "sign in again" in str(exc.value).lower()
        assert "parent-user" not in str(exc.value)
        for advance in (0, 6, 60):
            clock.now += advance
            with pytest.raises(NotSignedIn):
                session.bearer()
            with pytest.raises(NotSignedIn):
                session.current_generation()
            with pytest.raises(NotSignedIn):
                session.refresh()
    creds = inner.load()
    assert creds is not None
    if clear_fails:
        assert creds.generation == prior  # the store could not be changed at all
    else:
        assert not creds.signed_in  # the prior account's sign-in was removed


def test_save_recovers_and_clears_the_warning(settings: Settings, router: respx.MockRouter) -> None:
    FakePortal("R1").mount(router)
    store = FlakyStore(_signed_in_store(settings), failures=3)
    with PortalHttp(settings) as http:
        session = Session(http, settings, store, clock=Clock(), sleep=lambda _: None)
        session.bearer()
        assert session.save_warning is not None
        session.refresh()
        assert session.save_warning is None
    assert _refresh_token(store.inner) == "R3"


# -- app-version confirmation: only by a portal call that sent the version ----------------------


def test_versionless_call_does_not_confirm_a_candidate(
    settings: Settings, router: respx.MockRouter
) -> None:
    FakePortal("R1").mount(router)
    router.get(f"{BASE}/api/MyProfile/GetChildInfo").mock(return_value=httpx.Response(200, json={}))
    with PortalHttp(settings) as http:
        session = Session(http, settings, _signed_in_store(settings), clock=Clock())
        session.bearer()  # refreshed with the confirmed 6.0.7
        assert settings.app_version_ref.upgrade("6.1.0", "discovered")
        assert session.call("GET", "/api/MyProfile/GetChildInfo").is_success
    assert settings.app_version_ref.pending  # GetChildInfo does not send the app version
    assert not (settings.config_dir / "app_version.json").exists()  # nothing was persisted


def test_refresh_confirms_only_the_version_it_sent(
    settings: Settings, router: respx.MockRouter
) -> None:
    portal = FakePortal("R1")
    portal.mount(router)

    def token(request: httpx.Request) -> httpx.Response:
        # Another thread adopts a newer candidate while this refresh (sent 6.1.0) is in flight.
        settings.app_version_ref.upgrade("6.2.0", "discovered")
        return portal.token(request)

    router.post(f"{BASE}/token").mock(side_effect=token)
    assert settings.app_version_ref.upgrade("6.1.0", "discovered")
    with PortalHttp(settings) as http:
        Session(http, settings, _signed_in_store(settings), clock=Clock()).bearer()
    assert portal.refresh_bodies[-1]["app_version"] == ["6.1.0"]
    assert settings.app_version == "6.2.0"
    assert settings.app_version_ref.pending  # 6.2.0 was never sent


def test_candidate_rejected_on_the_first_attempt_is_dropped(
    settings: Settings, router: respx.MockRouter
) -> None:
    FakePortal("R1").mount(router)
    router.post(f"{BASE}/token").mock(return_value=VERSION_ERROR)
    play = _play(router, "6.1.0")  # nothing newer than the candidate
    assert settings.app_version_ref.upgrade("6.1.0", "discovered")
    with PortalHttp(settings) as http:
        session = Session(http, settings, _signed_in_store(settings), clock=Clock())
        with pytest.raises(AppVersionRejected):
            session.bearer()
    assert play.call_count == 1
    assert settings.app_version == "6.0.7"
    assert not settings.app_version_ref.pending


def test_login_candidate_rejected_on_the_first_attempt_is_dropped(
    settings: Settings, router: respx.MockRouter
) -> None:
    FakePortal("R1").mount(router)
    router.post(f"{BASE}/token").mock(return_value=VERSION_ERROR)
    _play(router, "6.1.0")
    assert settings.app_version_ref.upgrade("6.1.0", "discovered")
    with PortalHttp(settings) as http:
        session = Session(http, settings, open_store(settings), clock=Clock())
        with pytest.raises(AppVersionRejected):
            session.complete_login("IDP")
    assert settings.app_version == "6.0.7"
    assert not settings.app_version_ref.pending
