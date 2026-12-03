import json
from datetime import date
from pathlib import Path
from typing import Any

import httpx
import pytest

from skolemelding_mcp.api import Attachment, SkolemeldingApi
from skolemelding_mcp.api.models import Child
from skolemelding_mcp.auth.portal import NotSignedIn
from skolemelding_mcp.cache import TtlCache
from skolemelding_mcp.config import Settings, load_settings
from skolemelding_mcp.http import ForbiddenRequest

FIX = Path(__file__).parent.parent / "fixtures"


def fixture(name: str) -> Any:
    return json.loads((FIX / name).read_text())


class FakeSession:
    def __init__(self, routes: dict[str, Any]) -> None:
        self.routes = routes
        self.requests: list[tuple[str, str, dict[str, str] | None, object]] = []
        self.settings: Settings = load_settings({})
        self.generation: str | None = "g1"

    def current_generation(self) -> str | None:
        return self.generation

    def call(
        self,
        method: str,
        path: str,
        *,
        params: dict[str, str] | None = None,
        json: object = None,
        form: dict[str, str] | None = None,
    ) -> httpx.Response:
        self.requests.append((method, path, params, json))
        bare = path.split("?")[0]
        body = self.routes[bare]
        if isinstance(body, httpx.Response):
            return body
        return httpx.Response(200, json=body, request=httpx.Request(method, "https://x" + path))


KARI = Child(
    id="kari0001",
    first_name="Kari",
    full_name="Kari Nordmann",
    school_id="abc",
    school_name="School 1",
    class_name="5",
    on_behalf_of="kari0001",
)
OLA = KARI.model_copy(update={"id": "ola00002", "on_behalf_of": "ola00002", "first_name": "Ola"})


def make(routes: dict[str, Any]) -> tuple[SkolemeldingApi, FakeSession]:
    s = FakeSession(routes)
    return SkolemeldingApi(s, TtlCache()), s


def test_children_from_fixture() -> None:
    api, s = make(
        {
            "/api/v1/mobilesettings": fixture("mobilesettings.json"),
            "/api/MyProfile/GetChildInfo": fixture("get_child_info.json"),
        }
    )
    kids = api.children()
    assert [c.first_name for c in kids] == ["Kari", "Ola"]
    assert [c.id for c in kids] == ["kari0001", "ola00002"]
    assert kids[0].full_name == "Kari Nordmann"
    assert kids[0].on_behalf_of == "kari0001"
    assert kids[0].school_name == "School 1"
    assert s.requests[0][2] == {"appVersion": s.settings.app_version}
    api.children()
    assert len(s.requests) == 2  # cached


def test_children_enrichment_failure_ignored() -> None:
    api, _ = make(
        {
            "/api/v1/mobilesettings": fixture("mobilesettings.json"),
            "/api/MyProfile/GetChildInfo": httpx.Response(
                500, request=httpx.Request("GET", "https://x")
            ),
        }
    )
    assert [c.full_name for c in api.children()] == ["Kari", "Ola"]


def search() -> dict[str, Any]:
    return fixture("messagesearch_page1.json")


def test_messages_request_body() -> None:
    api, s = make({"/api/messagesearchmobile/": search()})
    api.messages(OLA, unread_only=True, query="tur", limit=5)
    method, path, _, body = s.requests[0]
    assert (method, path) == ("POST", "/api/messagesearchmobile/")
    assert body == {
        "Page": 1,
        "PageSize": 5,
        "SearchTerm": "tur",
        "SearchInbox": True,
        "SendHiddenMessages": False,
        "FilterSender": [],
        "FilterUnreadMessages": True,
        "FilterFeedbackRequired": False,
        "FilterFeedbackIsQuestion": False,
        "FilterIsAbsentMessage": False,
        "FilterFavouriteMessages": False,
        "AuthorUserCategory": None,
        "FilterInkluder": None,
        "FromDate": None,
        "ToDate": None,
        "OnBehalfOf": "ola00002",
    }


def test_messages_mapping_and_child_filter() -> None:
    api, _ = make({"/api/messagesearchmobile/": search()})
    page = api.messages(OLA, limit=50)
    assert page.items
    assert all(m.id for m in page.items)
    raw = [m for m in search()["Result"] if "ola00002" in (m["OnBehalfOf"], *m["OnBehalfOfList"])]
    assert len(page.items) == len(raw)
    m2 = next(m for m in page.items if m.id == "1000002")
    assert m2.thread_id == "00000000-0000-0000-0000-000000000001"
    assert m2.sent_at.utcoffset() is not None
    assert m2.needs_reply is False and m2.is_reply_allowed is True
    assert m2.preview
    assert page.next_cursor is None  # short page


def test_messages_cursor_paging() -> None:
    api, s = make({"/api/messagesearchmobile/": search()})
    n = len(search()["Result"])
    page = api.messages(KARI, limit=n, cursor="2")
    assert s.requests[0][3]["Page"] == 2  # type: ignore[index]
    assert page.next_cursor == "3"
    short = api.messages(KARI, limit=n + 1, cursor="2")
    assert short.next_cursor is None


def test_messages_since_is_client_side() -> None:
    api, s = make({"/api/messagesearchmobile/": search()})
    n = len(search()["Result"])
    page = api.messages(OLA, limit=n, since=date(2026, 1, 2))
    assert s.requests[0][3]["FromDate"] is None  # type: ignore[index]
    assert all(m.sent_at.date() >= date(2026, 1, 2) for m in page.items)
    assert [m.id for m in page.items] == ["1000001", "1000002"]  # 1000003 is older
    assert page.next_cursor == "2"  # the page was full and not everything on it was older


def test_messages_shared_with_siblings_visible_for_both() -> None:
    api, _ = make({"/api/messagesearchmobile/": search()})
    ola = [m.id for m in api.messages(OLA, limit=50).items]
    kari = [m.id for m in api.messages(KARI, limit=50).items]
    assert "1000001" in ola and "1000001" in kari  # OnBehalfOfList has both children
    assert "1000002" in ola and "1000002" not in kari


def _dated(ids_and_days: list[tuple[str, str]]) -> dict[str, Any]:
    raw = search()
    template = raw["Result"][1]
    raw["Result"] = [
        {**template, "Id": i, "Timestamp": f"{day}T10:00:00+01:00"} for i, day in ids_and_days
    ]
    return raw


def test_messages_since_out_of_order_page_keeps_paging() -> None:
    raw = _dated([("1", "2025-12-01"), ("2", "2026-01-05")])  # not strictly newest-first
    api, _ = make({"/api/messagesearchmobile/": raw})
    page = api.messages(OLA, limit=2, since=date(2026, 1, 2))
    assert [m.id for m in page.items] == ["2"]
    assert page.next_cursor == "2"


def test_messages_since_stops_when_whole_page_is_older() -> None:
    raw = _dated([("1", "2025-12-01"), ("2", "2025-11-05")])
    api, _ = make({"/api/messagesearchmobile/": raw})
    page = api.messages(OLA, limit=2, since=date(2026, 1, 2))
    assert page.items == []
    assert page.next_cursor is None


def test_message_query_params() -> None:
    api, s = make({"/api/message/GetMessageWithId": fixture("get_message.json")})
    d = api.message(OLA, "1000002", "")
    assert s.requests[0][2] == {
        "messageId": "1000002",
        "threadId": "",
        "isReplyAllowed": "false",
        "onBehalfOf": "ola00002",
    }
    assert d.summary.id == "1000002"
    assert d.entries[0].author == "Teacher 2"
    assert d.question is None and d.confirmed_by == []


def test_message_replies_question_and_attachments() -> None:
    raw = fixture("get_message.json")
    raw["IsFeedBackQuestion"] = True
    raw["QuestionText"] = "Kommer du?"
    raw["YesNames"] = ["Parent 1"]
    raw["Attachments"] = ["/globalassets/a/My%20File.pdf"]
    raw["Replies"] = [
        {"From": "Parent 1", "ThreadText": "<p>Ja</p>", "TimeStamp": "2026-01-06T10:00:00+01:00"}
    ]
    api, _ = make({"/api/message/GetMessageWithId": raw})
    d = api.message(OLA, "1000002", "t")
    assert d.question == "Kommer du?" and d.confirmed_by == ["Parent 1"]
    assert d.entries[0].attachments[0].filename == "My File.pdf"
    assert d.entries[0].attachments[0].id == "1"
    assert [e.body_html for e in d.entries][-1] == "<p>Ja</p>"


def test_attachment_bytes() -> None:
    resp = httpx.Response(200, content=b"PDF", request=httpx.Request("GET", "https://x"))
    api, s = make({"/globalassets/p/a.pdf": resp})
    att = Attachment(id="1", filename="a.pdf", path="/globalassets/p/a.pdf")
    assert api.attachment_bytes(att) == b"PDF"
    bad = Attachment(id="1", filename="x", path="/api/pushNotification/SECRET")
    with pytest.raises(ForbiddenRequest) as info:
        api.attachment_bytes(bad)
    assert "SECRET" not in str(info.value)
    assert len(s.requests) == 1


def test_teachers_literal_query() -> None:
    api, s = make({"/api/MyChildsTeachers": fixture("my_childs_teachers.json")})
    ts = api.teachers(KARI)
    assert "MyChildsTeachers?&schoolId=abc&childId=kari0001" in s.requests[0][1]
    assert s.requests[0][2] is None
    assert [t.name for t in ts] == ["Teacher 1", "Teacher 2", "Teacher 3"]
    assert ts[0].role and ts[0].phone is None


def test_messages_skip_items_without_timestamp() -> None:
    raw = search()
    del raw["Result"][1]["Timestamp"]  # Id 1000002, Ola
    raw["Result"][2]["Timestamp"] = "garbage"  # Id 1000003, Ola
    api, _ = make({"/api/messagesearchmobile/": raw})
    page = api.messages(OLA, limit=50)
    assert [m.id for m in page.items] == ["1000001"]  # only the dated item shared with Kari


def test_message_entries_fallback_and_skip_empty() -> None:
    raw = fixture("get_message.json")
    raw["Replies"] = [
        {"From": "Parent 1", "ThreadText": "<p>Hei</p>"},  # no timestamp
        {"TimeStamp": "2026-01-06T10:00:00+01:00"},  # no text, no author
    ]
    api, _ = make({"/api/message/GetMessageWithId": raw})
    d = api.message(OLA, "1000002", "")
    assert len(d.entries) == 2
    assert d.entries[1].body_html == "<p>Hei</p>"
    assert d.entries[1].sent_at == d.summary.sent_at


def test_messages_other_child_older_item_does_not_cut() -> None:
    raw = search()
    other = dict(raw["Result"][-1])
    other["OnBehalfOf"] = "kari0001"
    other["Timestamp"] = "2000-01-01T00:00:00+01:00"
    raw["Result"] = [raw["Result"][1], other]
    api, _ = make({"/api/messagesearchmobile/": raw})
    page = api.messages(OLA, limit=2, since=date(2026, 1, 2))
    assert [m.id for m in page.items] == ["1000002"]
    assert page.next_cursor == "2"


def test_message_attachment_ids_unique_across_entries() -> None:
    raw = fixture("get_message.json")
    raw["Attachments"] = ["/globalassets/a/main.pdf"]
    raw["Replies"] = [
        {
            "From": "Teacher 2",
            "ThreadText": "<p>Vedlegg</p>",
            "TimeStamp": "2026-01-06T10:00:00+01:00",
            "Attachments": ["/globalassets/a/reply.pdf"],
        }
    ]
    api, _ = make({"/api/message/GetMessageWithId": raw})
    d = api.message(OLA, "1000002", "t")
    ids = [(a.id, a.filename) for e in d.entries for a in e.attachments]
    assert ids == [("1", "main.pdf"), ("2", "reply.pdf")]


def test_messages_without_threads_use_message_id_as_thread_id() -> None:
    api, _ = make({"/api/messagesearchmobile/": search()})
    page = api.messages(OLA, limit=50)
    by_id = {m.id: m.thread_id for m in page.items}
    assert by_id["1000002"] == "00000000-0000-0000-0000-000000000001"
    assert all(t for t in by_id.values())
    assert by_id["1000003"] == "1000003"


def test_parent_name_from_child_info() -> None:
    api, s = make({"/api/MyProfile/GetChildInfo": fixture("get_child_info.json")})
    assert api.parent_name() == "Parent Nordmann"
    assert api.parent_name() == "Parent Nordmann"
    assert len(s.requests) == 1  # cached


def test_parent_name_falls_back_to_mobilesettings() -> None:
    info = fixture("get_child_info.json")
    info["FirstName"] = info["LastName"] = None
    api, _ = make(
        {
            "/api/MyProfile/GetChildInfo": info,
            "/api/v1/mobilesettings": fixture("mobilesettings.json"),
        }
    )
    assert api.parent_name() == "Parent 1"


def test_parent_name_none_when_missing() -> None:
    api, _ = make({"/api/MyProfile/GetChildInfo": {}, "/api/v1/mobilesettings": {}})
    assert api.parent_name() is None


def test_children_and_parent_name_share_raw_fetches() -> None:
    api, s = make(
        {
            "/api/v1/mobilesettings": fixture("mobilesettings.json"),
            "/api/MyProfile/GetChildInfo": {"ParentChildOptions": []},
        }
    )
    api.children()
    assert api.parent_name() == "Parent 1"  # falls back to mobilesettings
    paths = [path for _, path, _, _ in s.requests]
    assert sorted(paths) == ["/api/MyProfile/GetChildInfo", "/api/v1/mobilesettings"]


def test_cache_cleared_when_the_sign_in_generation_changes() -> None:
    api, s = make({"/api/MyProfile/GetChildInfo": {"FirstName": "Kari", "LastName": "N"}})
    assert api.parent_name() == "Kari N"
    assert api.parent_name() == "Kari N"
    assert len(s.requests) == 1
    s.generation = "g2"
    api.parent_name()
    assert len(s.requests) == 2


def test_fetch_in_flight_across_a_sign_in_change_is_not_cached() -> None:
    api, s = make({"/api/MyProfile/GetChildInfo": {"FirstName": "Kari", "LastName": "N"}})
    real_call = s.call
    calls = 0

    def switching_call(method: str, path: str, **kw: Any) -> httpx.Response:
        nonlocal calls
        calls += 1
        response = real_call(method, path, **kw)
        if calls == 1:
            # Another process signed in as someone else while this fetch was in flight, and
            # another data call (a different cache key) noticed it.
            s.generation = "g2"
            with pytest.raises(KeyError):
                api.teachers(KARI)
        return response

    s.call = switching_call  # type: ignore[method-assign]
    assert api.parent_name() == "Kari N"
    api.parent_name()
    paths = [path for _, path, _, _ in s.requests]
    assert paths.count("/api/MyProfile/GetChildInfo") == 2  # the stale result was not kept


def test_signed_out_clears_the_cache() -> None:
    api, s = make({"/api/MyProfile/GetChildInfo": {"FirstName": "Kari", "LastName": "N"}})
    api.parent_name()

    def signed_out() -> str | None:
        raise NotSignedIn()

    s.current_generation = signed_out  # type: ignore[method-assign]
    for _ in range(2):
        with pytest.raises(NotSignedIn):
            api.parent_name()
    assert len(api._cache) == 0  # pyright: ignore[reportPrivateUsage]
