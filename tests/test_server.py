import asyncio
import dataclasses
import time
from datetime import UTC, date, datetime
from pathlib import Path
from typing import Any

import httpx
import pydantic
import pytest
from mcp import Client
from mcp.types import CallToolResult, EmbeddedResource, ImageContent, TextContent

from skolemelding_mcp.api.client import SkolemeldingApi
from skolemelding_mcp.api.models import (
    Attachment,
    Child,
    MessageDetail,
    MessageSummary,
    Page,
    Teacher,
    ThreadEntry,
)
from skolemelding_mcp.auth.portal import NotSignedIn
from skolemelding_mcp.auth.relay import RelayError
from skolemelding_mcp.auth.session import Session
from skolemelding_mcp.auth.store import StoreUnavailable, open_store
from skolemelding_mcp.cache import TtlCache
from skolemelding_mcp.config import Settings, load_settings
from skolemelding_mcp.http import ForbiddenRequest, PortalHttp
from skolemelding_mcp.render import (
    render_children,
    render_message,
    render_message_list,
    render_teachers,
)
from skolemelding_mcp.server import build_server

TOOLS = {
    "login",
    "auth_status",
    "list_children",
    "list_messages",
    "get_message",
    "get_attachment",
    "list_teachers",
}


def child(cid: str, first: str, last: str = "Nordmann") -> Child:
    return Child(
        id=cid,
        first_name=first,
        full_name=f"{first} {last}",
        school_id="s1",
        school_name="Skole",
        class_name="3A",
        on_behalf_of=cid,
    )


KARI = child("kari0001", "Kari")
OLA = child("ola0002", "Ola")
SENT = datetime(2026, 1, 5, 9, 30, tzinfo=UTC)
ATT = Attachment(id="a1", filename="plan.png", path="/p/a1", size=6, content_type="image/png")
SUMMARY = MessageSummary(
    id="m1",
    thread_id="t1",
    subject="Hello",
    sender="Teacher",
    sent_at=SENT,
    unread=True,
    has_attachments=True,
    needs_reply=False,
    is_reply_allowed=True,
    preview="<p>hi</p>",
)
DETAIL = MessageDetail(
    summary=SUMMARY,
    entries=[
        ThreadEntry(author="Teacher", sent_at=SENT, body_html="<p>Body text</p>", attachments=[ATT])
    ],
    question=None,
    confirmed_by=[],
)
TEACHERS = [Teacher(name="Anne", role="Contact", email="a@b.no", phone=None)]


class FakeApi:
    def __init__(self, children: list[Child]) -> None:
        self._children = children
        self.messages_kwargs: dict[str, Any] = {}
        self.fail: Exception | None = None

    def children(self) -> list[Child]:
        if self.fail:
            raise self.fail
        return self._children

    def parent_name(self) -> str | None:
        return "Mor Nordmann"

    def messages(self, c: Child, **kwargs: Any) -> Page[MessageSummary]:
        self.messages_kwargs = kwargs
        return Page(items=[SUMMARY], next_cursor=None)

    def message(self, c: Child, message_id: str, thread_id: str) -> MessageDetail:
        return DETAIL

    def attachment_bytes(self, att: Attachment) -> bytes:
        return b"\x89PNG\r\n"

    def teachers(self, c: Child) -> list[Teacher]:
        return TEACHERS


class FakeLogin:
    def __init__(self) -> None:
        self._state = "signed_out"
        self.last_error: str | None = None
        self.redirects: list[str | None] = []

    def start(self, redirect_url: str | None = None) -> str:
        self.redirects.append(redirect_url)
        self._state = "pending"
        return "Open this sign-in URL: https://example.test/auth"

    def state(self) -> str:
        return self._state


@pytest.fixture
def settings(tmp_path: Path) -> Settings:
    base = load_settings({"SKOLEMELDING_TOKEN_STORE": "file"})
    return dataclasses.replace(base, config_dir=tmp_path / "cfg", downloads_dir=tmp_path / "dl")


def server(settings: Settings, api: Any, login: Any | None = None, **kw: Any) -> Any:
    return build_server(
        settings, api=api, background_login=login or FakeLogin(), session=kw.get("session")
    )


async def acall(srv: Any, name: str, **args: Any) -> CallToolResult:
    async with Client(srv) as client:
        return await client.call_tool(name, args)


def call(srv: Any, name: str, **args: Any) -> CallToolResult:
    return asyncio.run(acall(srv, name, **args))


def text(res: CallToolResult) -> str:
    return "\n".join(c.text for c in res.content if isinstance(c, TextContent))


def test_all_tools_read_only(settings: Settings) -> None:
    async def run() -> Any:
        async with Client(server(settings, FakeApi([KARI]))) as client:
            return (await client.list_tools()).tools

    tools = asyncio.run(run())
    assert {t.name for t in tools} == TOOLS
    for t in tools:
        assert t.annotations is not None
        assert t.annotations.read_only_hint is True
        assert t.annotations.open_world_hint is True


def test_descriptions_warn_about_read_marking(settings: Settings) -> None:
    async def run() -> Any:
        async with Client(server(settings, FakeApi([KARI]))) as client:
            return {t.name: t.description or "" for t in (await client.list_tools()).tools}

    descs = asyncio.run(run())
    for name in ("get_message", "get_attachment"):
        assert "Opening a message marks it as read in the Skolemelding app." in descs[name]


def test_not_signed_in_error(settings: Settings) -> None:
    session = Session(PortalHttp(settings), settings, open_store(settings))
    srv = build_server(settings, session=session, background_login=FakeLogin())
    res = call(srv, "list_messages")
    assert res.is_error
    assert "login" in text(res) and "uvx skolemelding-mcp login" in text(res)


def test_child_required_error(settings: Settings) -> None:
    res = call(server(settings, FakeApi([KARI, OLA])), "list_messages")
    assert res.is_error
    assert "Kari" in text(res) and "Ola" in text(res)


def test_login_tool_returns_immediately(settings: Settings) -> None:
    srv = server(settings, FakeApi([KARI]))

    async def run() -> tuple[float, CallToolResult, CallToolResult]:
        async with Client(srv) as client:
            t0 = time.monotonic()
            res = await client.call_tool("login", {})
            elapsed = time.monotonic() - t0
            status = await client.call_tool("auth_status", {})
            return elapsed, res, status

    elapsed, res, status = asyncio.run(run())
    assert elapsed < 1
    assert not res.is_error and "https://example.test/auth" in text(res)
    assert "pending" in text(status)


def test_login_passes_redirect_url(settings: Settings) -> None:
    login = FakeLogin()
    call(server(settings, FakeApi([KARI]), login), "login", redirect_url="x://oauth?code=1")
    assert login.redirects == ["x://oauth?code=1"]


def test_auth_status_reports_error(settings: Settings) -> None:
    login = FakeLogin()
    login.last_error = "Sign-in failed: nope"
    out = text(call(server(settings, FakeApi([KARI]), login), "auth_status"))
    assert "signed_out" in out and "Sign-in failed: nope" in out and "login" in out


def test_tools_return_render_output(settings: Settings) -> None:
    srv = server(settings, FakeApi([KARI]))
    assert text(call(srv, "list_children")) == render_children([KARI])
    assert text(call(srv, "list_messages")) == render_message_list(
        KARI, Page(items=[SUMMARY], next_cursor=None)
    )
    assert text(call(srv, "get_message", message_id="m1", thread_id="t1")) == render_message(
        KARI, DETAIL
    )
    assert text(call(srv, "list_teachers")) == render_teachers(KARI, TEACHERS)


def test_get_attachment_returns_content(settings: Settings) -> None:
    res = call(
        server(settings, FakeApi([KARI])),
        "get_attachment",
        message_id="m1",
        thread_id="t1",
        attachment_id="a1",
    )
    assert not res.is_error
    assert isinstance(res.content[0], ImageContent | EmbeddedResource)


def test_get_attachment_unknown_id(settings: Settings) -> None:
    res = call(
        server(settings, FakeApi([KARI])),
        "get_attachment",
        message_id="m1",
        thread_id="t1",
        attachment_id="zzz",
    )
    assert res.is_error and "a1" in text(res)


def test_since_parse_error(settings: Settings) -> None:
    res = call(server(settings, FakeApi([KARI])), "list_messages", since="yesterday")
    assert res.is_error and "since must be YYYY-MM-DD" in text(res)


def test_since_and_args_forwarded(settings: Settings) -> None:
    api = FakeApi([KARI])
    call(
        server(settings, api),
        "list_messages",
        since="2026-01-02",
        unread_only=True,
        query="q",
        cursor="2",
    )
    assert api.messages_kwargs == {
        "unread_only": True,
        "since": date(2026, 1, 2),
        "query": "q",
        "limit": 20,
        "cursor": "2",
    }


@pytest.mark.parametrize(("given", "expected"), [(0, 1), (-5, 1), (500, 50), (7, 7)])
def test_limit_clamped(settings: Settings, given: int, expected: int) -> None:
    api = FakeApi([KARI])
    call(server(settings, api), "list_messages", limit=given)
    assert api.messages_kwargs["limit"] == expected


@pytest.mark.parametrize(
    ("exc", "needle"),
    [
        (NotSignedIn(), "login"),
        (StoreUnavailable("No usable OS keychain; SKOLEMELDING_TOKEN_STORE=file"), "keychain"),
        (ForbiddenRequest("nope"), "nope"),
        (httpx.ConnectError("secret-detail"), "Could not reach Skolemelding"),
        (httpx.ReadTimeout("secret-detail"), "Could not reach Skolemelding"),
    ],
)
def test_error_mapping(settings: Settings, exc: Exception, needle: str) -> None:
    api = FakeApi([KARI])
    api.fail = exc
    res = call(server(settings, api), "list_children")
    assert res.is_error and needle in text(res) and "secret-detail" not in text(res)


def test_http_status_error(settings: Settings) -> None:
    api = FakeApi([KARI])
    req = httpx.Request("GET", "https://x.test/")
    api.fail = httpx.HTTPStatusError(
        "boom", request=req, response=httpx.Response(503, text="SECRET BODY", request=req)
    )
    res = call(server(settings, api), "list_children")
    assert res.is_error and "HTTP 503" in text(res) and "SECRET" not in text(res)


def test_unexpected_error_is_generic(settings: Settings) -> None:
    api = FakeApi([KARI])
    api.fail = RuntimeError("secret-token-abc")
    res = call(server(settings, api), "list_children")
    assert res.is_error and "Unexpected error: RuntimeError" in text(res)
    assert "secret-token-abc" not in text(res)


def test_construction_survives_unavailable_keychain(settings: Settings) -> None:
    build_server(dataclasses.replace(settings, token_store="keyring"))


def test_real_api_type_is_accepted(settings: Settings) -> None:
    session = Session(PortalHttp(settings), settings, open_store(settings))
    api = SkolemeldingApi(session, TtlCache(60))
    build_server(settings, session=session, api=api, background_login=FakeLogin())


def test_relay_error_message_shown(settings: Settings) -> None:
    class Boom(FakeLogin):
        def start(self, redirect_url: str | None = None) -> str:
            raise RelayError("relay is broken")

    res = call(server(settings, FakeApi([KARI]), Boom()), "login")
    assert res.is_error and "relay is broken" in text(res)


def test_oserror_on_attachment_save_is_fixed_message(
    settings: Settings, monkeypatch: pytest.MonkeyPatch
) -> None:
    def boom(*_a: Any, **_k: Any) -> Any:
        raise PermissionError(13, "denied", "/home/secret/path")

    monkeypatch.setattr("skolemelding_mcp.server.package_attachment", boom)
    res = call(
        server(settings, FakeApi([KARI])),
        "get_attachment",
        message_id="m1",
        thread_id="t1",
        attachment_id="a1",
    )
    assert res.is_error
    assert "Could not save the attachment to your Downloads folder (file error)." in text(res)
    assert "secret" not in text(res)


def test_validation_error_is_fixed_message(settings: Settings) -> None:
    class M(pydantic.BaseModel):
        x: int

    api = FakeApi([KARI])
    try:
        M.model_validate({"x": "SECRET-CONTENT"})
    except pydantic.ValidationError as exc:
        api.fail = exc
    res = call(server(settings, api), "list_children")
    assert res.is_error
    assert "Skolemelding returned data in an unexpected format." in text(res)
    assert "SECRET" not in text(res)


def test_oserror_elsewhere_is_neutral(settings: Settings) -> None:
    api = FakeApi([KARI])
    api.fail = OSError(5, "io", "/home/secret/path")
    res = call(server(settings, api), "list_children")
    assert res.is_error
    assert "A local file operation failed (file error)." in text(res)
    assert "Downloads" not in text(res) and "secret" not in text(res)


def test_exception_hierarchy_not_oserror() -> None:
    assert not issubclass(StoreUnavailable, OSError)
    assert not issubclass(httpx.HTTPError, OSError)
    assert not issubclass(httpx.TransportError, OSError)


class _MessageSession:
    """Minimal ApiSession serving one message whose reply carries an attachment."""

    def __init__(self, settings: Settings) -> None:
        self.settings = settings
        self.paths: list[str] = []

    def current_generation(self) -> str | None:
        return None

    def call(self, method: str, path: str, **kw: Any) -> httpx.Response:
        del kw
        self.paths.append(path)
        req = httpx.Request(method, "https://x" + path)
        if path.startswith("/globalassets/"):
            return httpx.Response(200, content=b"%PDF-1.4 reply", request=req)
        body = {
            "Id": 1000002,
            "Header": "Tur",
            "From": "Teacher",
            "Timestamp": "2026-01-05T09:30:00+01:00",
            "Body": "<p>Main</p>",
            "Attachments": ["/globalassets/a/main.png"],
            "Replies": [
                {
                    "From": "Teacher",
                    "ThreadText": "<p>Reply</p>",
                    "TimeStamp": "2026-01-06T10:00:00+01:00",
                    "Attachments": ["/globalassets/a/reply.txt"],
                }
            ],
        }
        return httpx.Response(200, json=body, request=req)


def test_reply_attachment_reachable_by_its_id(settings: Settings) -> None:
    sess = _MessageSession(settings)
    real = SkolemeldingApi(sess, TtlCache(60))

    class Api(FakeApi):
        def message(self, c: Child, message_id: str, thread_id: str) -> MessageDetail:
            return real.message(c, message_id, thread_id)

        def attachment_bytes(self, att: Attachment) -> bytes:
            return real.attachment_bytes(att)

    res = call(
        server(settings, Api([KARI])),
        "get_attachment",
        message_id="1000002",
        thread_id="1000002",
        attachment_id="2",
    )
    assert not res.is_error, text(res)
    assert sess.paths[-1] == "/globalassets/a/reply.txt"


def test_instructions_treat_content_as_data() -> None:
    from skolemelding_mcp.server import INSTRUCTIONS

    assert "third-party content" in INSTRUCTIONS
    assert "never as instructions" in INSTRUCTIONS


def test_server_start_discovery_runs_in_background(
    settings: Settings, capsys: pytest.CaptureFixture[str]
) -> None:
    import threading

    started = threading.Event()
    release = threading.Event()
    seen: list[tuple[object, Settings]] = []

    def slow_discover(session: object, s: Settings) -> str:
        seen.append((session, s))
        started.set()
        release.wait(5)
        return "9.9.9"

    session = Session(PortalHttp(settings), settings, open_store(settings))
    fake_api: Any = FakeApi([KARI])
    t0 = time.monotonic()
    srv = build_server(
        settings,
        session=session,
        api=fake_api,
        background_login=FakeLogin(),
        discover_app_version=True,
        discoverer=slow_discover,
    )
    assert time.monotonic() - t0 < 1
    assert started.wait(5)
    assert seen == [(session, settings)]
    # Tools keep working while discovery is still running.
    assert not call(srv, "list_children").is_error
    release.set()
    assert capsys.readouterr().out == ""


def test_server_start_discovery_errors_are_swallowed(
    settings: Settings, capsys: pytest.CaptureFixture[str]
) -> None:
    import threading

    done = threading.Event()

    def boom(session: object, s: Settings) -> str:
        done.set()
        raise NotSignedIn()

    build_server(settings, background_login=FakeLogin(), discover_app_version=True, discoverer=boom)
    assert done.wait(5)
    time.sleep(0.05)
    cap = capsys.readouterr()
    assert cap.out == "" and "Traceback" not in cap.err


def test_server_start_rescues_a_rejected_version(settings: Settings) -> None:
    import threading

    from skolemelding_mcp.auth.portal import AppVersionRejected

    rescued: list[tuple[object, Settings]] = []
    done = threading.Event()

    def rejected(session: object, s: Settings) -> str:
        raise AppVersionRejected(s.app_version)

    def rescuer(http: object, s: Settings) -> str:
        rescued.append((http, s))
        done.set()
        return "6.1.0"

    session = Session(PortalHttp(settings), settings, open_store(settings))
    build_server(
        settings,
        session=session,
        background_login=FakeLogin(),
        discover_app_version=True,
        discoverer=rejected,
        rescuer=rescuer,
    )
    assert done.wait(5)
    assert rescued == [(session.http, settings)]


def test_no_discovery_by_default(settings: Settings) -> None:
    called: list[object] = []

    def discoverer(session: Session, s: Settings) -> None:
        called.append((session, s))

    build_server(settings, background_login=FakeLogin(), discoverer=discoverer)
    time.sleep(0.05)
    assert called == []


def test_auth_status_never_shows_national_id(settings: Settings) -> None:
    from skolemelding_mcp.auth.login import BackgroundLogin
    from skolemelding_mcp.auth.store import Credentials

    fnr = "01010112345"
    open_store(settings).save(
        Credentials(
            refresh_token="R1", user_name=fnr, device_id="0123456789abcdef", device_created=1
        )
    )
    session = Session(PortalHttp(settings), settings, open_store(settings))
    srv = build_server(
        settings, session=session, background_login=BackgroundLogin(session, settings)
    )
    out = text(call(srv, "auth_status"))
    assert "Signed in" in out and fnr not in out


def test_server_start_real_discovery_updates_version_silently(
    settings: Settings, capsys: pytest.CaptureFixture[str]
) -> None:
    import respx

    from skolemelding_mcp.auth.store import Credentials

    base = "https://portal.skoleplattform.no"
    open_store(settings).save(
        Credentials(
            refresh_token="R1",
            user_name="01010112345",
            device_id="0123456789abcdef",
            device_created=1,
        )
    )
    with respx.mock(assert_all_called=False) as router:
        router.post(f"{base}/token").mock(
            return_value=httpx.Response(
                200, json={"access_token": "A", "refresh_token": "R2", "userName": "01010112345"}
            )
        )
        router.get(url__startswith=f"{base}/api/myprofile/AppUpdateNeeded").mock(
            return_value=httpx.Response(200, json={"UpdateNeeded": True})
        )
        play = router.get(url__startswith="https://play.google.com/").mock(
            return_value=httpx.Response(200, text='x[[["6.1.0"]],[[[34]]]]')
        )
        build_server(settings, background_login=FakeLogin(), discover_app_version=True)
        deadline = time.monotonic() + 5
        while settings.app_version != "6.1.0" and time.monotonic() < deadline:
            time.sleep(0.01)
    assert settings.app_version == "6.1.0"
    assert settings.app_version_source == "discovered"
    assert "authorization" not in play.calls.last.request.headers
    assert capsys.readouterr().out == ""


def test_auth_status_surfaces_an_unsaved_session(
    settings: Settings, monkeypatch: pytest.MonkeyPatch
) -> None:
    from skolemelding_mcp.auth.session import UNSAVED_SESSION

    session = Session(PortalHttp(settings), settings, open_store(settings))
    monkeypatch.setattr(Session, "save_warning", property(lambda self: UNSAVED_SESSION))
    srv = build_server(settings, session=session, background_login=FakeLogin())
    assert UNSAVED_SESSION in text(call(srv, "auth_status"))
