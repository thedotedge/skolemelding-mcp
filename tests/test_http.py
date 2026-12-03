import logging
import re
from collections.abc import Iterator

import httpx
import pytest
import respx

from skolemelding_mcp.config import load_settings
from skolemelding_mcp.http import ALLOWLIST, ForbiddenRequest, PortalHttp

BASE = "https://portal.skoleplattform.no"


def _client() -> PortalHttp:
    return PortalHttp(load_settings({}))


def _allowed(method: str, target: str) -> bool:
    return any(m == method and p.fullmatch(target) for m, p in ALLOWLIST)


@respx.mock
def test_allowed_read_passes() -> None:
    route = respx.get(f"{BASE}/api/MyProfile/GetChildInfo").mock(
        return_value=httpx.Response(200, json={"ok": True})
    )
    with _client() as http:
        r = http.request("GET", "/api/MyProfile/GetChildInfo", bearer="t")
    assert r.status_code == 200
    h = route.calls.last.request.headers
    assert h["user-agent"] == "okhttp/4.12.0"
    assert h["accept"] == "application/json"
    assert h["authorization"] == "Bearer t"


@respx.mock
def test_case_insensitive_and_query_and_json_form() -> None:
    respx.get(f"{BASE}/api/myprofile/getchildinfo").mock(return_value=httpx.Response(200))
    q = respx.get(url__startswith=f"{BASE}/api/MyChildsTeachers").mock(
        return_value=httpx.Response(200)
    )
    post = respx.post(f"{BASE}/api/messagesearchmobile/").mock(return_value=httpx.Response(200))
    tok = respx.post(f"{BASE}/token").mock(return_value=httpx.Response(200))
    with _client() as http:
        http.request("GET", "/api/myprofile/getchildinfo")
        http.request("GET", "/api/MyChildsTeachers?&schoolId=1&childId=2")
        http.request("POST", "/api/messagesearchmobile/", json={"Page": 1})
        http.request("POST", "/token", form={"a": "b"})
    assert q.call_count == 1
    assert post.calls.last.request.headers["content-type"] == "application/json"
    assert "authorization" not in post.calls.last.request.headers
    assert tok.calls.last.request.headers["content-type"].startswith(
        "application/x-www-form-urlencoded"
    )


@respx.mock
def test_idporten_and_attachment_allowed() -> None:
    d = respx.get("https://idporten.no/.well-known/openid-configuration").mock(
        return_value=httpx.Response(200)
    )
    t = respx.post("https://idporten.no/token").mock(return_value=httpx.Response(200))
    a = respx.get(f"{BASE}/globalassets/placeholder/attachment-1.pdf").mock(
        return_value=httpx.Response(200)
    )
    with _client() as http:
        http.request("GET", "https://idporten.no/.well-known/openid-configuration")
        http.request("POST", "https://idporten.no/token", form={"x": "y"})
        http.request("GET", "/globalassets/placeholder/attachment-1.pdf")
    assert d.called and t.called and a.called


@pytest.mark.parametrize(
    "path",
    [
        "/globalassets/skole/Ukeplan%20uke%2049.pdf",
        "/globalassets/skole/Ukeplan uke 49..pdf",
        "/globalassets/x/Møte 12:00.pdf",
        "/globalassets/a/..hidden.pdf",
    ],
)
def test_attachment_names_with_dots_and_colons_allowed(path: str) -> None:
    with respx.mock(assert_all_called=False) as m:
        m.get(url__startswith=f"{BASE}/globalassets/").mock(return_value=httpx.Response(200))
        with _client() as http:
            assert http.request("GET", path).status_code == 200
        assert m.calls.call_count == 1


@pytest.mark.parametrize(
    ("method", "path"),
    [
        ("GET", "/api/message/MarkMessageRead"),
        ("POST", "/api/threadmessage"),
        ("POST", "/api/pushNotification/save"),
        ("POST", "/api/parent/toggle-internet"),
        ("POST", "/api/Message/RegisterAbsentMessage"),
        ("POST", "/api/MyProfile/GetChildInfo"),
        ("GET", "/token"),
        ("GET", "/api/unknown"),
        ("GET", "/globalassets/../api/threadmessage"),
        ("GET", "/globalassets/a//b.pdf"),
        ("GET", "/globalassets/https://evil.test/x"),
        ("GET", "/globalassets/%2e%2e/x"),
        ("GET", "/globalassets/a/../b"),
        ("GET", "/globalassets/a/./b"),
        ("GET", "/globalassets/./b"),
        ("GET", "/globalassets/a/.."),
        ("GET", "/globalassets/a/."),
        ("GET", "/globalassets/a\\b.pdf"),
        ("GET", "/globalassets/a%2Fb.pdf"),
        ("GET", "/globalassets/a/%5cb.pdf"),
        ("GET", "/globalassets/a/b%2E.pdf"),
        ("GET", "/globalassets/javascript:alert(1)"),
        ("GET", "/globalassets/c:/x.pdf"),
        ("GET", "//evil.test/api/v1/mobilesettings"),
        ("GET", "https://evil.test/api/v1/mobilesettings"),
        ("GET", "https://idporten.no.evil.test/token"),
        ("POST", "https://idporten.no@evil.test/token"),
        ("GET", "http://idporten.no/.well-known/openid-configuration"),
        ("GET", "https://idporten.no/api/v1/mobilesettings"),
        ("POST", "https://idporten.no/api/exchange-app-token"),
        ("GET", "api/v1/mobilesettings"),
        ("GET", "/globalassets/"),
        ("GET", "/globalassets"),
        ("GET", "/globalassets//x"),
        ("GET", "/globalassets/a/"),
        ("GET", "/globalassets/a/b.pdf?x=1"),
        ("GET", "/globalassets/a/b.pdf?"),
        ("GET", "/globalassets/a/b.pdf#frag"),
        ("GET", "/globalassets/a/%2E%2E/b.pdf"),
        ("GET", "/globalassets/a/%252e%252e/b.pdf"),
        ("GET", "/globalassets/a/%25/b.pdf"),
        ("GET", "/globalassets/a/b%.pdf"),
        ("GET", "/globalassets/%2e/b.pdf"),
    ],
)
def test_forbidden_raises_before_send(method: str, path: str) -> None:
    with respx.mock(assert_all_called=False) as m:
        with _client() as http, pytest.raises(ForbiddenRequest):
            http.request(method, path)
        assert m.calls.call_count == 0


def test_allowlist_has_no_write_endpoints() -> None:
    write_paths = [
        "/api/message/MarkMessageRead",
        "/api/message/MarkMessageHidden",
        "/api/message/ToggleMessageFavourite",
        "/api/message/ConfirmFeedbackWithPossibleQuestion",
        "/api/threadmessage",
        "/api/Message/RegisterAbsentMessage",
        "/api/Message/AddAbsentMessageComment",
        "/api/Message/sync-unread",
        "/api/FileUpload/UploadImage",
        "/api/FileUpload/DeleteAttachment",
        "/api/Group/Insert",
        "/api/Group/Update",
        "/api/Group/DeleteGroup",
        "/api/MyProfile/SetEmailNotification",
        "/api/myprofile/SetParentChildViewableOptions",
        "/api/myprofile/setbiometricsetting",
        "/api/myprofile/insertorupdatepincode",
        "/api/MyProfileV1/VerifyPinCode",
        "/api/parent/toggle-internet",
        "/api/pushNotification/save",
        "/api/pushNotification/clearbadge",
        "/api/log/error",
        "/api/log/info",
        "/api/sentmessages",
    ]
    for path in write_paths:
        for method in ("GET", "POST", "PUT", "PATCH", "DELETE", "HEAD"):
            assert not _allowed(method, path), (method, path)
            assert not _allowed(method, path.lower()), (method, path)


def test_allowlist_patterns_are_compiled_case_insensitive() -> None:
    assert all(isinstance(p, re.Pattern) and p.flags & re.IGNORECASE for _, p in ALLOWLIST)


@respx.mock
def test_logs_never_contain_bearer(caplog: pytest.LogCaptureFixture) -> None:
    respx.get(url__startswith=f"{BASE}/api/MyChildsTeachers").mock(return_value=httpx.Response(200))
    with caplog.at_level(logging.DEBUG, logger="skolemelding_mcp.http"), _client() as http:
        http.request("GET", "/api/MyChildsTeachers?&schoolId=SECRETQ", bearer="SECRET-TOKEN-123")
    assert caplog.records
    text = "\n".join(r.getMessage() for r in caplog.records)
    assert "SECRET-TOKEN-123" not in text
    assert "SECRETQ" not in text
    assert "/api/MyChildsTeachers" in text
    assert "200" in text


PLAY = "https://play.google.com/store/apps/details?id=com.cgi.oslomelding.foresatte&hl=en"


@respx.mock
def test_play_store_page_allowed_without_token_or_cookies() -> None:
    route = respx.get(PLAY).mock(
        return_value=httpx.Response(200, text="<html/>", headers={"set-cookie": "NID=1; Path=/"})
    )
    respx.get(f"{BASE}/api/MyProfile/GetChildInfo").mock(
        return_value=httpx.Response(200, headers={"set-cookie": "portal=1; Path=/"})
    )
    with _client() as http:
        http.request("GET", "/api/MyProfile/GetChildInfo", bearer="t")
        http.request("GET", PLAY)
        http.request("GET", PLAY)
    h = route.calls.last.request.headers
    assert "authorization" not in h
    assert "cookie" not in h
    assert "Mozilla/5.0" in h["user-agent"]
    assert "okhttp" not in h["user-agent"]


def test_play_store_never_carries_bearer() -> None:
    with respx.mock(assert_all_called=False) as m:
        with _client() as http, pytest.raises(ForbiddenRequest):
            http.request("GET", PLAY, bearer="SECRET")
        assert m.calls.call_count == 0


@pytest.mark.parametrize(
    ("method", "url"),
    [
        ("POST", PLAY),
        ("GET", "https://play.google.com/store/apps/details?id=com.evil.app&hl=en"),
        ("GET", "https://play.google.com/store/apps/details"),
        ("GET", "https://play.google.com/store/search?q=x"),
        ("GET", "https://play.google.com/"),
        (
            "GET",
            "https://play.google.com:8443/store/apps/details?id=com.cgi.oslomelding.foresatte&hl=en",
        ),
        (
            "GET",
            "https://x@play.google.com/store/apps/details?id=com.cgi.oslomelding.foresatte&hl=en",
        ),
        ("GET", "http://play.google.com/store/apps/details?id=com.cgi.oslomelding.foresatte&hl=en"),
        (
            "GET",
            "https://play.google.com.evil.test/store/apps/details?id=com.cgi.oslomelding.foresatte&hl=en",
        ),
        ("GET", "https://play.google.com/token"),
        ("POST", "https://play.google.com/token"),
        ("GET", "https://idporten.no/store/apps/details?id=com.cgi.oslomelding.foresatte&hl=en"),
    ],
)
def test_other_play_store_requests_refused(method: str, url: str) -> None:
    with respx.mock(assert_all_called=False) as m:
        with _client() as http, pytest.raises(ForbiddenRequest):
            http.request(method, url)
        assert m.calls.call_count == 0


def test_token_never_goes_to_idporten() -> None:
    with respx.mock(assert_all_called=False) as m:
        with _client() as http, pytest.raises(ForbiddenRequest):
            http.request("POST", "https://idporten.no/token", bearer="SECRET", form={"a": "b"})
        assert m.calls.call_count == 0


def test_final_url_must_be_the_configured_portal_host() -> None:
    import dataclasses

    settings = dataclasses.replace(load_settings({}), base_url="https://evil.test")
    with respx.mock(assert_all_called=False) as m:
        with PortalHttp(settings) as http, pytest.raises(ForbiddenRequest):
            http.request("GET", "/api/MyProfile/GetChildInfo", bearer="SECRET")
        assert m.calls.call_count == 0


def test_forbidden_message_never_echoes_the_path() -> None:
    with _client() as http, pytest.raises(ForbiddenRequest) as info:
        http.request("GET", "/api/SECRET-PATH?x=SECRET-QUERY")
    assert "SECRET" not in str(info.value)


@respx.mock
def test_logs_never_contain_attachment_path(caplog: pytest.LogCaptureFixture) -> None:
    respx.get(url__startswith=f"{BASE}/globalassets/").mock(return_value=httpx.Response(200))
    with caplog.at_level(logging.DEBUG, logger="skolemelding_mcp.http"), _client() as http:
        http.request("GET", "/globalassets/SECRET-NAME/Report.pdf", bearer="t")
    text = "\n".join(r.getMessage() for r in caplog.records)
    assert "SECRET-NAME" not in text and "Report" not in text
    assert "/globalassets/" in text


@respx.mock
def test_json_response_over_cap_is_refused(monkeypatch: pytest.MonkeyPatch) -> None:
    import skolemelding_mcp.http as http_mod

    monkeypatch.setattr(http_mod, "MAX_JSON_BYTES", 100)
    respx.get(f"{BASE}/api/MyProfile/GetChildInfo").mock(
        return_value=httpx.Response(200, content=b"x" * 101)
    )
    with _client() as http, pytest.raises(http_mod.ResponseTooLarge):
        http.request("GET", "/api/MyProfile/GetChildInfo", bearer="t")


def _chunks(n: int, size: int) -> Iterator[bytes]:
    for _ in range(n):
        yield b"x" * size


@respx.mock
def test_streamed_attachment_over_cap_is_refused(monkeypatch: pytest.MonkeyPatch) -> None:
    import skolemelding_mcp.http as http_mod

    monkeypatch.setattr(http_mod, "MAX_ATTACHMENT_BYTES", 1000)
    respx.get(f"{BASE}/globalassets/a/b.pdf").mock(
        return_value=httpx.Response(200, content=_chunks(20, 100))
    )
    with _client() as http, pytest.raises(http_mod.ResponseTooLarge) as info:
        http.request("GET", "/globalassets/a/b.pdf", bearer="t")
    assert str(info.value).startswith("Attachment too large to download (>")


@respx.mock
def test_declared_length_over_cap_is_refused(monkeypatch: pytest.MonkeyPatch) -> None:
    import skolemelding_mcp.http as http_mod

    monkeypatch.setattr(http_mod, "MAX_ATTACHMENT_BYTES", 10)
    respx.get(f"{BASE}/globalassets/a/b.pdf").mock(
        return_value=httpx.Response(200, headers={"content-length": "999999"}, content=b"")
    )
    with _client() as http, pytest.raises(http_mod.ResponseTooLarge):
        http.request("GET", "/globalassets/a/b.pdf", bearer="t")


def test_attachment_cap_is_50_mb_and_json_10_mb() -> None:
    import skolemelding_mcp.http as http_mod

    assert http_mod.MAX_ATTACHMENT_BYTES == 50 * 1024 * 1024
    assert http_mod.MAX_JSON_BYTES == 10 * 1024 * 1024
    assert http_mod.MAX_PLAY_BYTES == 2 * 1024 * 1024
    assert http_mod.PLAY_DEADLINE_SECONDS == 10.0


@respx.mock
def test_overall_deadline_while_reading_body() -> None:
    ticks = iter(range(0, 10_000, 50))
    respx.get(f"{BASE}/globalassets/a/b.pdf").mock(
        return_value=httpx.Response(200, content=_chunks(50, 10))
    )
    http = PortalHttp(load_settings({}), clock=lambda: float(next(ticks)))
    with http, pytest.raises(httpx.TimeoutException):
        http.request("GET", "/globalassets/a/b.pdf", bearer="t")


@respx.mock
def test_play_page_body_capped(monkeypatch: pytest.MonkeyPatch) -> None:
    import skolemelding_mcp.http as http_mod

    monkeypatch.setattr(http_mod, "MAX_PLAY_BYTES", 10)
    respx.get(PLAY).mock(return_value=httpx.Response(200, content=b"<html>" * 10))
    with _client() as http, pytest.raises(http_mod.ResponseTooLarge):
        http.request("GET", PLAY)


@respx.mock
def test_gzip_body_is_decoded_once() -> None:
    import gzip

    body = gzip.compress(b'{"ok": true}')
    respx.get(f"{BASE}/api/MyProfile/GetChildInfo").mock(
        return_value=httpx.Response(200, content=body, headers={"content-encoding": "gzip"})
    )
    with _client() as http:
        assert http.request("GET", "/api/MyProfile/GetChildInfo").json() == {"ok": True}
