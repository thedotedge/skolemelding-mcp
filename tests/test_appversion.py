import json
import threading
from collections.abc import Iterator
from pathlib import Path

import httpx
import pytest
import respx

from skolemelding_mcp import appversion
from skolemelding_mcp.appversion import (
    CHECK_INTERVAL_SECONDS,
    RETRY_INTERVAL_SECONDS,
    check_update_needed,
    confirm_version,
    maybe_discover,
    parse_play_version,
    reject_version,
    rescue_rejected_version,
)
from skolemelding_mcp.config import Settings, load_settings
from skolemelding_mcp.http import PLAY_STORE_URL, PortalHttp

BASE = "https://portal.skoleplattform.no"
HTML = (Path(__file__).parent / "fixtures" / "play_store_page.html").read_text()
NOW = 1_800_000_000.0


class FakeSession:
    def __init__(self, http: PortalHttp) -> None:
        self.http = http
        self.bearers = 0

    def bearer(self) -> str:
        self.bearers += 1
        return "A1"


def _settings(env: dict[str, str] | None = None) -> Settings:
    return load_settings(env or {})


def _state(s: Settings) -> dict[str, object]:
    return json.loads((s.config_dir / "app_version.json").read_text())


@pytest.fixture
def router() -> Iterator[respx.MockRouter]:
    with respx.mock(assert_all_called=False) as r:
        yield r


def _portal_says(router: respx.MockRouter, needed: bool) -> respx.Route:
    return router.get(url__startswith=f"{BASE}/api/myprofile/AppUpdateNeeded").mock(
        return_value=httpx.Response(200, json={"UpdateNeeded": needed})
    )


def _play(router: respx.MockRouter, html: str = HTML) -> respx.Route:
    return router.get(PLAY_STORE_URL).mock(return_value=httpx.Response(200, text=html))


def test_parse_play_version_from_fixture() -> None:
    assert parse_play_version(HTML) == "6.0.7"


@pytest.mark.parametrize("html", ["", "<html>no version</html>", '[[["not.a.version"]]]'])
def test_parse_play_version_failure(html: str) -> None:
    assert parse_play_version(html) is None


def test_discovers_newer_version_and_persists(router: respx.MockRouter) -> None:
    _portal_says(router, True)
    play = _play(router, HTML.replace("6.0.7", "6.1.0"))
    s = _settings()
    with PortalHttp(s) as http:
        found = maybe_discover(FakeSession(http), s, clock=lambda: NOW)
    assert found == "6.1.0"
    assert (s.app_version, s.app_version_source) == ("6.1.0", "discovered")
    # Only a candidate until the portal accepts it: the file keeps the last good version.
    assert _state(s) == {"version": "6.0.7", "checked_at": int(NOW), "source": "play"}
    assert load_settings({}).app_version == "6.0.7"
    assert "authorization" not in play.calls.last.request.headers
    confirm_version(s, "6.1.0", clock=lambda: NOW)
    assert _state(s) == {"version": "6.1.0", "checked_at": int(NOW), "source": "play"}
    # A fresh load picks the confirmed version up.
    assert load_settings({}).app_version == "6.1.0"


def test_upgrade_only(router: respx.MockRouter) -> None:
    _portal_says(router, True)
    _play(router, HTML.replace("6.0.7", "6.0.5"))
    s = _settings()
    with PortalHttp(s) as http:
        assert maybe_discover(FakeSession(http), s, clock=lambda: NOW) is None
    assert (s.app_version, s.app_version_source) == ("6.0.7", "default")


def test_not_run_when_portal_accepts_version(router: respx.MockRouter) -> None:
    portal = _portal_says(router, False)
    play = _play(router)
    s = _settings()
    with PortalHttp(s) as http:
        session = FakeSession(http)
        assert maybe_discover(session, s, clock=lambda: NOW) is None
        # The "no update needed" answer is remembered too: no second check within 24 h.
        assert maybe_discover(session, s, clock=lambda: NOW + 3600) is None
    assert not play.called
    assert portal.call_count == 1 and session.bearers == 1
    assert _state(s) == {"version": "6.0.7", "checked_at": int(NOW), "source": "play"}
    assert (s.app_version, s.app_version_source) == ("6.0.7", "default")


def test_env_override_wins_and_skips_discovery(router: respx.MockRouter) -> None:
    portal = _portal_says(router, True)
    play = _play(router, HTML.replace("6.0.7", "9.9.9"))
    s = _settings({"SKOLEMELDING_APP_VERSION": "6.0.5"})
    with PortalHttp(s) as http:
        session = FakeSession(http)
        assert maybe_discover(session, s, clock=lambda: NOW) is None
    assert not portal.called and not play.called and session.bearers == 0
    assert (s.app_version, s.app_version_source) == ("6.0.5", "env")


def test_disabled_flag(router: respx.MockRouter) -> None:
    portal = _portal_says(router, True)
    play = _play(router, HTML.replace("6.0.7", "9.9.9"))
    s = _settings({"SKOLEMELDING_AUTO_VERSION": "0"})
    with PortalHttp(s) as http:
        assert maybe_discover(FakeSession(http), s, clock=lambda: NOW) is None
    assert not portal.called and not play.called
    assert s.app_version == "6.0.7"


def test_throttled_to_once_per_day(router: respx.MockRouter) -> None:
    _portal_says(router, True)
    play = _play(router)  # same version: nothing newer
    s = _settings()
    with PortalHttp(s) as http:
        session = FakeSession(http)
        assert maybe_discover(session, s, clock=lambda: NOW) is None
        assert maybe_discover(session, s, clock=lambda: NOW + 3600) is None
        assert play.call_count == 1
        assert _state(s)["checked_at"] == int(NOW)
        later = NOW + CHECK_INTERVAL_SECONDS + 1
        assert maybe_discover(session, s, clock=lambda: later) is None
        assert play.call_count == 2
    assert _state(s)["checked_at"] == int(later)


@pytest.mark.parametrize(
    "response",
    [
        httpx.Response(200, text="<html>changed layout</html>"),
        httpx.Response(503),
        httpx.ConnectError("down"),
    ],
)
def test_failure_keeps_current_version(
    router: respx.MockRouter, response: httpx.Response | Exception
) -> None:
    _portal_says(router, True)
    if isinstance(response, Exception):
        router.get(PLAY_STORE_URL).mock(side_effect=response)
    else:
        router.get(PLAY_STORE_URL).mock(return_value=response)
    s = _settings()
    with PortalHttp(s) as http:
        assert maybe_discover(FakeSession(http), s, clock=lambda: NOW) is None
    assert (s.app_version, s.app_version_source) == ("6.0.7", "default")
    assert load_settings({}).app_version_source == "default"


def test_failed_fetch_retries_after_an_hour_not_a_day(router: respx.MockRouter) -> None:
    _portal_says(router, True)
    play = router.get(PLAY_STORE_URL).mock(return_value=httpx.Response(503))
    s = _settings()
    with PortalHttp(s) as http:
        session = FakeSession(http)
        assert maybe_discover(session, s, clock=lambda: NOW) is None
        state = _state(s)
        assert state["failed_at"] == int(NOW)
        assert not state.get("checked_at")  # a failure is not a completed check
        assert maybe_discover(session, s, clock=lambda: NOW + 60) is None
        assert play.call_count == 1  # backing off
        play.mock(return_value=httpx.Response(200, text=HTML.replace("6.0.7", "6.1.0")))
        later = NOW + RETRY_INTERVAL_SECONDS + 1
        assert maybe_discover(session, s, clock=lambda: later) == "6.1.0"
        assert play.call_count == 2
    assert _state(s) == {"version": "6.0.7", "checked_at": int(later), "source": "play"}


def test_failed_fetch_keeps_earlier_check_time(router: respx.MockRouter) -> None:
    _portal_says(router, False)
    s = _settings()
    with PortalHttp(s) as http:
        session = FakeSession(http)
        maybe_discover(session, s, clock=lambda: NOW)
        router.get(PLAY_STORE_URL).mock(side_effect=httpx.ConnectError("down"))
        later = NOW + CHECK_INTERVAL_SECONDS + 1
        assert maybe_discover(session, s, update_needed=True, clock=lambda: later) is None
    assert _state(s)["checked_at"] == int(NOW)
    assert _state(s)["failed_at"] == int(later)


def test_known_update_needed_skips_portal_call(router: respx.MockRouter) -> None:
    portal = _portal_says(router, False)
    _play(router, HTML.replace("6.0.7", "6.2"))
    s = _settings()
    with PortalHttp(s) as http:
        assert maybe_discover(FakeSession(http), s, update_needed=True, clock=lambda: NOW) == "6.2"
    assert not portal.called


def test_concurrent_discovery_is_consistent(router: respx.MockRouter) -> None:
    _portal_says(router, True)
    _play(router, HTML.replace("6.0.7", "6.1.0"))
    s = _settings()
    with PortalHttp(s) as http:
        threads = [
            threading.Thread(target=maybe_discover, args=(FakeSession(http), s)) for _ in range(4)
        ]
        for t in threads:
            t.start()
        for t in threads:
            t.join(5)
    assert s.app_version == "6.1.0"
    assert _state(s)["version"] == "6.0.7"  # a candidate until the portal accepts it


# -- rescue after a hard version rejection ------------------------------------------------


def test_rescue_adopts_newer_version_without_bearer(router: respx.MockRouter) -> None:
    portal = _portal_says(router, False)
    play = _play(router, HTML.replace("6.0.7", "6.1.0"))
    s = _settings()
    with PortalHttp(s) as http:
        assert rescue_rejected_version(http, s, clock=lambda: NOW) == "6.1.0"
    assert not portal.called  # the portal already said no: no AppUpdateNeeded call
    assert "authorization" not in play.calls.last.request.headers
    assert (s.app_version, s.app_version_source) == ("6.1.0", "discovered")


def test_rescue_runs_despite_a_recent_accepted_check(router: respx.MockRouter) -> None:
    _portal_says(router, False)
    play = _play(router, HTML.replace("6.0.7", "6.1.0"))
    s = _settings()
    with PortalHttp(s) as http:
        assert maybe_discover(FakeSession(http), s, clock=lambda: NOW) is None
        later = NOW + RETRY_INTERVAL_SECONDS + 1  # well within the 24 h check interval
        assert rescue_rejected_version(http, s, clock=lambda: later) == "6.1.0"
    assert play.call_count == 1


def test_rescue_is_throttled_to_once_per_hour(router: respx.MockRouter) -> None:
    play = _play(router)  # same version: nothing newer
    s = _settings()
    with PortalHttp(s) as http:
        assert rescue_rejected_version(http, s, clock=lambda: NOW) is None
        assert rescue_rejected_version(http, s, clock=lambda: NOW + 60) is None
        assert play.call_count == 1
        assert rescue_rejected_version(http, s, clock=lambda: NOW + RETRY_INTERVAL_SECONDS) is None
        assert play.call_count == 2


def test_rescue_upgrade_only(router: respx.MockRouter) -> None:
    _play(router, HTML.replace("6.0.7", "6.0.5"))
    s = _settings()
    with PortalHttp(s) as http:
        assert rescue_rejected_version(http, s, clock=lambda: NOW) is None
    assert s.app_version == "6.0.7"


@pytest.mark.parametrize(
    "env", [{"SKOLEMELDING_APP_VERSION": "6.0.5"}, {"SKOLEMELDING_AUTO_VERSION": "0"}]
)
def test_rescue_respects_env_override_and_disable(
    router: respx.MockRouter, env: dict[str, str]
) -> None:
    play = _play(router, HTML.replace("6.0.7", "9.9.9"))
    s = _settings(env)
    with PortalHttp(s) as http:
        assert rescue_rejected_version(http, s, clock=lambda: NOW) is None
    assert not play.called


# -- hardening -----------------------------------------------------------------------------


@pytest.mark.parametrize(
    "html",
    [
        '[[["６.０.７"]]]',  # full-width digits
        '[[["6.0.7.1.2"]]]',
        '[[["6"]]]',
        '[[["6666.0.7"]]]',
        '[[["6.00000.7"]]]',
    ],
)
def test_parse_play_version_ascii_and_bounded(html: str) -> None:
    assert parse_play_version(html) is None


@pytest.mark.parametrize(("found", "ok"), [("7.0.0", True), ("5.9", True), ("8.0", False)])
def test_parse_play_version_within_one_major(found: str, ok: bool) -> None:
    html = f'[[["{found}"]]]'
    assert (parse_play_version(html, "6.0.7") == found) is ok


def test_implausible_play_version_is_not_adopted(router: respx.MockRouter) -> None:
    _portal_says(router, True)
    _play(router, HTML.replace("6.0.7", "60.0.0"))
    s = _settings()
    with PortalHttp(s) as http:
        assert maybe_discover(FakeSession(http), s, clock=lambda: NOW) is None
    assert s.app_version == "6.0.7"


@pytest.mark.parametrize("bad", ["６.１.０", "6.1.0; rm -rf", "", 7, ["6.1.0"]])
def test_invalid_state_file_is_ignored_entirely(bad: object) -> None:
    s = _settings()
    s.config_dir.mkdir(parents=True, exist_ok=True)
    payload = {"version": bad, "checked_at": int(NOW), "failed_at": int(NOW)}
    (s.config_dir / "app_version.json").write_text(json.dumps(payload))
    from skolemelding_mcp.versionstate import VersionState

    assert VersionState.load(s.config_dir) == VersionState()


def test_disabled_flag_ignores_discovered_file() -> None:
    s = _settings()
    s.config_dir.mkdir(parents=True, exist_ok=True)
    (s.config_dir / "app_version.json").write_text(json.dumps({"version": "6.1.0"}))
    assert load_settings({}).app_version == "6.1.0"
    off = load_settings({"SKOLEMELDING_AUTO_VERSION": "0"})
    assert (off.app_version, off.app_version_source) == ("6.0.7", "default")


def test_invalid_env_version_is_refused() -> None:
    with pytest.raises(ValueError, match="SKOLEMELDING_APP_VERSION"):
        load_settings({"SKOLEMELDING_APP_VERSION": "6.0.7&scope=x"})


def test_rejected_candidate_reverts_to_last_good(router: respx.MockRouter) -> None:
    _play(router, HTML.replace("6.0.7", "6.1.0"))
    s = _settings()
    with PortalHttp(s) as http:
        assert rescue_rejected_version(http, s, clock=lambda: NOW) == "6.1.0"
    reject_version(s, "6.1.0")
    assert (s.app_version, s.app_version_source) == ("6.0.7", "default")
    assert _state(s)["version"] == "6.0.7"
    confirm_version(s, "6.0.7")  # nothing pending any more: no change
    assert _state(s)["version"] == "6.0.7"


def test_confirm_only_the_version_that_was_sent() -> None:
    s = _settings()
    assert s.app_version_ref.upgrade("6.1.0", "discovered")
    confirm_version(s, "6.0.7")  # a call made before the candidate was adopted
    assert s.app_version_ref.pending
    assert s.app_version_ref.upgrade("6.2.0", "discovered")
    confirm_version(s, "6.1.0")  # sent 6.1.0, but 6.2.0 is the candidate now
    assert s.app_version_ref.pending
    confirm_version(s, "6.2.0")
    assert not s.app_version_ref.pending
    assert _state(s)["version"] == "6.2.0"


@pytest.mark.parametrize("needed", [True, False])
def test_update_check_confirms_only_an_accepted_version(
    router: respx.MockRouter, needed: bool
) -> None:
    route = _portal_says(router, needed)
    s = _settings()
    assert s.app_version_ref.upgrade("6.1.0", "discovered")
    with PortalHttp(s) as http:
        assert check_update_needed(FakeSession(http), s) is needed
    assert route.calls.last.request.url.params["version"] == "6.1.0"
    assert s.app_version_ref.pending is needed
    assert s.app_version == "6.1.0"


def test_waiters_are_released_only_after_the_version_is_adopted(
    router: respx.MockRouter, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A thread waiting for another thread's Play fetch must see what that fetch adopted."""
    _play(router, HTML.replace("6.0.7", "6.1.0"))
    s = _settings()
    ref = s.app_version_ref
    real_upgrade = ref.upgrade
    in_flight_at_upgrade: list[bool] = []

    def upgrade(value: str, source: str) -> bool:
        in_flight_at_upgrade.append(appversion._in_flight)  # pyright: ignore[reportPrivateUsage]
        return real_upgrade(value, source)  # pyright: ignore[reportArgumentType]

    monkeypatch.setattr(ref, "upgrade", upgrade)
    with PortalHttp(s) as http:
        assert rescue_rejected_version(http, s, clock=lambda: NOW) == "6.1.0"
    assert in_flight_at_upgrade == [True]  # waiters were still parked when it was adopted
    assert not appversion._in_flight  # pyright: ignore[reportPrivateUsage]
