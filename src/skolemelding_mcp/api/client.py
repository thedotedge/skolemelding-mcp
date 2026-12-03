"""Typed read-only API over the portal."""

import itertools
import logging
import posixpath
import threading
from collections.abc import Iterator
from datetime import date, datetime
from typing import Any, Protocol
from urllib.parse import quote, unquote

import httpx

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
from skolemelding_mcp.cache import TtlCache
from skolemelding_mcp.config import Settings
from skolemelding_mcp.http import ForbiddenRequest
from skolemelding_mcp.jsonutil import Json, as_dicts, as_list, as_str

_log = logging.getLogger(__name__)
_EPOCH = "1970-01-01T00:00:00+00:00"
_SIGNED_OUT = object()  # never equal to a sign-in generation (which may be None)


class ApiSession(Protocol):
    """What the API needs from a session (``auth.session.Session`` in production)."""

    @property
    def settings(self) -> Settings: ...

    def current_generation(self) -> str | None:
        """The current sign-in's id; raises NotSignedIn when signed out."""
        ...

    def call(
        self,
        method: str,
        path: str,
        *,
        params: dict[str, str] | None = None,
        json: object = None,
        form: dict[str, str] | None = None,
    ) -> httpx.Response: ...


def _dt(value: object) -> datetime | None:
    try:
        return datetime.fromisoformat(as_str(value))
    except ValueError:
        return None


def _attachments(raw: object, ids: Iterator[int] | None = None) -> list[Attachment]:
    """Parse attachments; ``ids`` numbers them across a whole message (one shared counter)."""
    counter = itertools.count(1) if ids is None else ids
    out: list[Attachment] = []
    for item in as_list(raw):
        if isinstance(item, str):
            path, size, ctype = item, None, None
        elif isinstance(item, dict):
            d: Json = item  # pyright: ignore[reportUnknownVariableType]
            path = as_str(d.get("Path") or d.get("Url") or d.get("RelativePath"))
            size = d.get("Size") if isinstance(d.get("Size"), int) else None
            ctype = as_str(d.get("ContentType")) or None
        else:
            continue
        if not path:
            continue
        i = next(counter)
        name = unquote(posixpath.basename(path.split("?")[0])) or f"attachment-{i}"
        out.append(Attachment(id=str(i), filename=name, path=path, size=size, content_type=ctype))
    return out


def _summary(m: Json) -> MessageSummary | None:
    sent_at = _dt(m.get("Timestamp"))
    if sent_at is None:
        return None
    threads = as_dicts(m.get("Threads"))
    return MessageSummary(
        id=str(m.get("Id")),
        # The app opens a thread-less message with threadId = its message id (live-verified).
        thread_id=(as_str(threads[0].get("ThreadId")) if threads else "") or str(m.get("Id")),
        subject=as_str(m.get("Header")),
        sender=as_str(m.get("From")),
        sent_at=sent_at,
        unread=not bool(m.get("IsMessageSeen")),
        has_attachments=bool(m.get("Attachments")),
        needs_reply=bool(m.get("IsFeedBackQuestion") or m.get("IsFeedBackReadConfirmation")),
        is_reply_allowed=bool(m.get("IsReplyAllowed")),
        preview=as_str(m.get("Body")),
    )


def _for_child(m: Json, on_behalf_of: str) -> bool:
    """True when the item belongs to the child: its ``OnBehalfOf``, or shared with it through
    ``OnBehalfOfList`` (one message sent to several siblings)."""
    if as_str(m.get("OnBehalfOf")) == on_behalf_of:
        return True
    return any(as_str(x) == on_behalf_of for x in as_list(m.get("OnBehalfOfList")))


def _entry(
    d: Json, *, text_key: str, ts_key: str, fallback: datetime, ids: Iterator[int]
) -> ThreadEntry | None:
    author = as_str(d.get("From") or d.get("Author") or d.get("DisplayName"))
    body = as_str(d.get(text_key) or d.get("Body") or d.get("ThreadText"))
    if not author and not body:
        return None
    sent_at = _dt(d.get(ts_key) or d.get("Timestamp") or d.get("TimeStamp")) or fallback
    return ThreadEntry(
        author=author,
        sent_at=sent_at,
        body_html=body,
        attachments=_attachments(d.get("Attachments"), ids),
    )


class SkolemeldingApi:
    def __init__(self, session: ApiSession, cache: TtlCache) -> None:
        self._session = session
        self._cache = cache
        self._lock = threading.Lock()
        self._generation: str | object | None = None

    def _sync(self) -> None:
        """Never serve cached data across a sign-out or a new sign-in (in any process).

        Runs before every read, cached or not. The session reads the stored sign-in each time,
        so a sign-out or sign-in in another process is seen on the next call; clearing the
        cache also keeps fetches still in flight from storing the old sign-in's data.
        """
        try:
            generation = self._session.current_generation()
        except NotSignedIn:
            with self._lock:
                self._cache.clear()
                self._generation = _SIGNED_OUT
            raise
        with self._lock:
            if generation != self._generation:
                self._cache.clear()
                self._generation = generation

    @classmethod
    def create(cls, session: ApiSession) -> SkolemeldingApi:
        """The production setup: responses cached for 60 seconds."""
        return cls(session, TtlCache(60))

    def _get(self, path: str, params: dict[str, str] | None = None) -> Any:
        response = self._session.call("GET", path, params=params)
        response.raise_for_status()
        return response.json()

    def parent_name(self) -> str | None:
        """The signed-in parent's display name (never the portal userName, which is a
        national identity number). None when the portal does not provide one."""
        self._sync()
        return self._cache.get_or_set(("parent_name",), self._load_parent_name)

    def _child_info(self) -> Json:
        """Raw GetChildInfo, cached on its own so children() and parent_name() share it."""
        return self._cache.get_or_set(
            ("raw", "GetChildInfo"), lambda: self._get("/api/MyProfile/GetChildInfo")
        )

    def _mobile_settings(self, version: str) -> Json:
        """Raw mobilesettings, cached on its own so children() and parent_name() share it."""
        return self._cache.get_or_set(
            ("raw", "mobilesettings", version),
            lambda: self._get("/api/v1/mobilesettings", {"appVersion": version}),
        )

    def _load_parent_name(self) -> str | None:
        info = self._child_info()
        name = f"{as_str(info.get('FirstName'))} {as_str(info.get('LastName'))}".strip()
        if name:
            return name
        settings = self._mobile_settings(self._session.settings.app_version)
        domain_user = settings.get("DomainUser")
        user: Json = domain_user if isinstance(domain_user, dict) else {}  # pyright: ignore[reportUnknownVariableType]
        return as_str(user.get("Name")).strip() or None

    def children(self) -> list[Child]:
        self._sync()
        version = self._session.settings.app_version
        return self._cache.get_or_set(("children", version), lambda: self._load_children(version))

    def _load_children(self, version: str) -> list[Child]:
        data = self._mobile_settings(version)
        full: dict[str, str] = {}
        try:
            info = self._child_info()
            for o in as_dicts(info.get("ParentChildOptions")):
                full[as_str(o.get("UserName"))] = (
                    f"{as_str(o.get('FirstName'))} {as_str(o.get('LastName'))}".strip()
                )
        except Exception:  # enrichment is best-effort
            full = {}
        children: list[Child] = []
        for dep in as_dicts(data.get("DependantUsers")):
            u: Json = dep.get("DomainUser") or {}
            uid = as_str(u.get("UserName"))
            name = as_str(u.get("Name"))
            grade = u.get("SchoolGrade")
            children.append(
                Child(
                    id=uid,
                    first_name=name.split()[0] if name.split() else name,
                    full_name=full.get(uid) or name,
                    school_id=as_str(u.get("PrimarySchoolCode")) or None,
                    school_name=as_str(u.get("PrimarySchoolName")) or None,
                    class_name=str(grade) if grade is not None else None,
                    on_behalf_of=uid,
                )
            )
        return children

    def messages(
        self,
        child: Child,
        *,
        unread_only: bool = False,
        since: date | None = None,
        query: str = "",
        limit: int = 20,
        cursor: str | None = None,
    ) -> Page[MessageSummary]:
        self._sync()
        page = int(cursor) if cursor else 1
        key = ("messages", child.id, unread_only, since, query, limit, page)
        return self._cache.get_or_set(
            key, lambda: self._load_messages(child, unread_only, since, query, limit, page)
        )

    def _load_messages(
        self, child: Child, unread_only: bool, since: date | None, query: str, limit: int, page: int
    ) -> Page[MessageSummary]:
        body: Json = {
            "Page": page,
            "PageSize": limit,
            "SearchTerm": query,
            "SearchInbox": True,
            "SendHiddenMessages": False,
            "FilterSender": [],
            "FilterUnreadMessages": unread_only,
            "FilterFeedbackRequired": False,
            "FilterFeedbackIsQuestion": False,
            "FilterIsAbsentMessage": False,
            "FilterFavouriteMessages": False,
            "AuthorUserCategory": None,
            "FilterInkluder": None,
            "FromDate": None,
            "ToDate": None,
            "OnBehalfOf": child.on_behalf_of,
        }
        response = self._session.call("POST", "/api/messagesearchmobile/", json=body)
        response.raise_for_status()
        raw: list[Json] = as_dicts(response.json().get("Result"))
        dated = 0  # items on the page with a parseable timestamp (any child)
        older = 0  # ... of which are older than ``since``
        items: list[MessageSummary] = []
        for m in raw:
            sent_at = _dt(m.get("Timestamp"))
            if sent_at is not None:
                dated += 1
                older += since is not None and sent_at.date() < since
            if not _for_child(m, child.on_behalf_of):
                continue
            summary = _summary(m)
            if summary is None:
                _log.debug("skipping message %s: no parseable timestamp", m.get("Id"))
                continue
            if since is not None and summary.sent_at.date() < since:
                continue
            items.append(summary)
        # Don't trust strict newest-first order: stop only when the whole page is older.
        all_older = since is not None and dated > 0 and older == dated
        more = len(raw) == limit and not all_older
        return Page(items=items, next_cursor=str(page + 1) if more else None)

    def message(self, child: Child, message_id: str, thread_id: str) -> MessageDetail:
        self._sync()
        params = {
            "messageId": message_id,
            "threadId": thread_id,
            "isReplyAllowed": "false",
            "onBehalfOf": child.on_behalf_of,
        }
        key = ("message", child.id, *sorted(params.items()))
        return self._cache.get_or_set(key, lambda: self._load_message(params))

    def _load_message(self, params: dict[str, str]) -> MessageDetail:
        m: Json = self._get("/api/message/GetMessageWithId", params)
        summary = _summary(m) or _summary({**m, "Timestamp": _EPOCH})
        assert summary is not None
        ids = itertools.count(1)  # attachment ids are unique across all entries
        first = ThreadEntry(
            author=summary.sender,
            sent_at=summary.sent_at,
            body_html=as_str(m.get("Body")),
            attachments=_attachments(m.get("Attachments"), ids),
        )
        extra = [
            _entry(x, text_key="ThreadText", ts_key="TimeStamp", fallback=summary.sent_at, ids=ids)
            for x in (*as_dicts(m.get("Replies")), *as_dicts(m.get("Threads")))
        ]
        entries = [first, *(e for e in extra if e is not None)]
        question = as_str(m.get("QuestionText")) or None if m.get("IsFeedBackQuestion") else None
        confirmed = [x for x in as_list(m.get("YesNames")) if isinstance(x, str)]
        return MessageDetail(
            summary=summary, entries=entries, question=question, confirmed_by=confirmed
        )

    def attachment_bytes(self, att: Attachment) -> bytes:
        self._sync()
        if not att.path.startswith("/globalassets/"):
            raise ForbiddenRequest("Refusing to fetch a path that is not an attachment.")
        response = self._session.call("GET", att.path)
        response.raise_for_status()
        return response.content

    def teachers(self, child: Child) -> list[Teacher]:
        self._sync()
        school = quote(child.school_id or "", safe="")
        path = (
            f"/api/MyChildsTeachers?&schoolId={school}&childId={quote(child.on_behalf_of, safe='')}"
        )
        key = ("teachers", child.id, child.school_id)
        return self._cache.get_or_set(key, lambda: self._load_teachers(path))

    def _load_teachers(self, path: str) -> list[Teacher]:
        data: Json = self._get(path)
        users = as_dicts(data.get("Users"))
        users.sort(key=lambda u: not bool(u.get("IsMine")))
        out: list[Teacher] = []
        for u in users:
            groups = [
                as_str(g.get("Description") or g.get("FullName")) for g in as_dicts(u.get("Groups"))
            ]
            out.append(
                Teacher(
                    name=as_str(u.get("FullName")),
                    role=", ".join(g for g in groups if g) or None,
                    email=as_str(u.get("Email")) or None,
                    phone=None,
                )
            )
        return out
