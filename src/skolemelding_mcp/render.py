"""Compact Markdown rendering of API models for the LLM."""

import re
from datetime import UTC, datetime
from html.parser import HTMLParser
from urllib.parse import urlsplit
from zoneinfo import ZoneInfo

from skolemelding_mcp.api.models import (
    Child,
    MessageDetail,
    MessageSummary,
    Page,
    Teacher,
)
from skolemelding_mcp.recipients import OwnFamily, limit_names, limit_recipients

OSLO = ZoneInfo("Europe/Oslo")
WEEKDAYS = ["man", "tir", "ons", "tor", "fre", "lør", "søn"]
MONTHS = ["jan", "feb", "mar", "apr", "mai", "jun", "jul", "aug", "sep", "okt", "nov", "des"]
PREVIEW_MAX = 160
EPOCH = datetime(1970, 1, 1, tzinfo=UTC)
_LINK_SCHEMES = frozenset({"http", "https", "mailto"})


def oslo_time(dt: datetime) -> str:
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=UTC)
    if dt == EPOCH:
        return "ukjent tidspunkt"
    d = dt.astimezone(OSLO)
    return f"{WEEKDAYS[d.weekday()]}. {d.day}. {MONTHS[d.month - 1]}. {d.year} {d:%H:%M}"


_BLOCK_TAGS = frozenset(
    {"p", "div", "li", "tr", "ul", "ol", "h1", "h2", "h3", "h4", "h5", "h6", "table", "blockquote"}
)


def _collapse(s: str) -> str:
    """Collapse every whitespace run to one space (keeps a leading/trailing space)."""
    return re.sub(r"\s+", " ", s)


class _TextExtractor(HTMLParser):
    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self.parts: list[str] = []
        self._skip = 0
        self._links: list[tuple[str | None, int]] = []

    def _at_line_start(self) -> bool:
        for part in reversed(self.parts):
            if part:
                return part.endswith("\n")
        return True

    def _newline(self) -> None:
        if not self._at_line_start():
            self.parts.append("\n")

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        if tag in ("script", "style"):
            self._skip += 1
        elif tag == "br":
            self.parts.append("\n")
        elif tag in _BLOCK_TAGS:
            self._newline()
            if tag == "li":
                self.parts.append("- ")
        elif tag == "a":
            self._links.append((dict(attrs).get("href"), len(self.parts)))

    def handle_endtag(self, tag: str) -> None:
        if tag in ("script", "style"):
            self._skip = max(0, self._skip - 1)
        elif tag in _BLOCK_TAGS:
            self._newline()
        elif tag in ("td", "th"):
            if not self._at_line_start() and not "".join(self.parts[-2:]).endswith(" "):
                self.parts.append(" ")
        elif tag == "a" and self._links:
            href, start = self._links.pop()
            text = "".join(self.parts[start:]).strip()
            url = _safe_href(href)
            if url and url != text:
                self.parts.append(f" ({url})")

    def handle_data(self, data: str) -> None:
        if self._skip:
            return
        data = _collapse(data)
        last = next((p for p in reversed(self.parts) if p), "")
        if self._at_line_start() or last == "- " or last.endswith(" "):
            data = data.lstrip()
        if data:
            self.parts.append(data)


def _safe_href(href: str | None) -> str | None:
    """The link target as plain text, only for http(s) and mailto; other schemes dropped."""
    if not href:
        return None
    url = re.sub(r"[\x00-\x20\x7f]", "", href)
    try:
        scheme = urlsplit(url).scheme.lower()
    except ValueError:
        return None
    return url if scheme in _LINK_SCHEMES else None


def neutralise(text: str) -> str:
    """Make third-party text inert as Markdown: no images, links or raw HTML can form.

    Backslashes are escaped first so an existing ``\\`` can't cancel the escapes below;
    every ``[`` (needed by links and ``![`` images) and ``<`` (raw HTML, autolinks) is escaped.
    """
    return text.replace("\\", "\\\\").replace("[", "\\[").replace("<", "\\<")


def html_to_text(html: str) -> str:
    parser = _TextExtractor()
    parser.feed(html)
    parser.close()
    text = "".join(parser.parts)
    text = "\n".join(line.rstrip() for line in text.splitlines())
    return re.sub(r"\n{3,}", "\n\n", text).strip()


def _inline(s: str) -> str:
    """Make a field safe for single-line Markdown interpolation."""
    s = neutralise(_ident(s))
    return s.replace("*", "\\*").replace("_", "\\_")


def _ident(s: str) -> str:
    """Identifier text kept verbatim apart from whitespace and backticks."""
    return _collapse(s).strip().replace("`", "")


def _code(s: str) -> str:
    """Inline code span; an empty value renders as "-" (an empty span is invalid Markdown)."""
    ident = _ident(s)
    return f"`{ident}`" if ident else "-"


def _quote(text: str) -> str:
    return "\n".join(f"> {line}".rstrip() for line in text.splitlines())


def _preview(html: str) -> str:
    text = " ".join(html_to_text(html).split())
    if len(text) > PREVIEW_MAX:
        text = text[:PREVIEW_MAX] + "…"
    return _inline(text)


def render_children(children: list[Child]) -> str:
    if not children:
        return "No children found."
    lines = ["## Children"]
    for c in children:
        lines.append(
            f"- **{_inline(c.full_name)}** (id: {_code(c.id)})"
            f" — school: {_inline(c.school_name or '-')}"
            f" — class: {_inline(c.class_name or '-')}"
        )
    return "\n".join(lines)


def _summary_line(own: OwnFamily, m: MessageSummary) -> str:
    marker = "●" if m.unread else "○"
    sender = _inline(limit_recipients(m.sender, own))
    line = f"- {marker} {oslo_time(m.sent_at)} — **{_inline(m.subject)}** — {sender}"
    if m.needs_reply:
        line += " · needs reply"
    if m.has_attachments:
        line += " · 📎"
    return f"{line} (message_id: {_code(m.id)}, thread_id: {_code(m.thread_id)})"


def render_message_list(
    child: Child, page: Page[MessageSummary], own: OwnFamily | None = None
) -> str:
    """``own``: your family's names (all children and you); defaults to ``child`` alone."""
    own = own or OwnFamily.of([child])
    if not page.items:
        if not page.next_cursor:
            return "No messages found."
        return (
            f"No matching messages on this page for {_inline(child.first_name)}.\n"
            f'More: call list_messages with cursor="{page.next_cursor}"'
        )
    lines = [f"## Messages for {_inline(child.first_name)}"]
    for m in page.items:
        lines.append(_summary_line(own, m))
        preview = _preview(m.preview)
        if preview:
            lines.append(f"  {preview}")
    lines.append("")
    if page.next_cursor:
        lines.append(f'More: call list_messages with cursor="{page.next_cursor}"')
    else:
        lines.append("No more messages.")
    return "\n".join(lines)


def render_message(child: Child, msg: MessageDetail, own: OwnFamily | None = None) -> str:
    own = own or OwnFamily.of([child])
    s = msg.summary
    sender = _inline(limit_recipients(s.sender, own))
    lines = [
        "_Opening this message marks it as read in the Skolemelding app._",
        "",
        f"## {_inline(s.subject)}",
        f"From: {sender} — {oslo_time(s.sent_at)} (for {_inline(child.first_name)})",
    ]
    if msg.question:
        lines += ["", f"Question: {_inline(msg.question)}"]
    if msg.confirmed_by:
        lines.append(f"Confirmed by: {_inline(limit_names(msg.confirmed_by, own))}")
    for e in msg.entries:
        lines += [
            "",
            f"### {_inline(limit_recipients(e.author, own))} — {oslo_time(e.sent_at)}",
            "",
            _quote(neutralise(html_to_text(e.body_html))),
        ]
        if e.attachments:
            lines += ["", "Attachments:"]
            for a in e.attachments:
                lines.append(f"- {_code(a.filename)} (attachment_id: {_code(a.id)})")
    return "\n".join(lines)


def render_teachers(child: Child, teachers: list[Teacher]) -> str:
    if not teachers:
        return f"No teachers found for {_inline(child.first_name)}."
    lines = [f"## Teachers for {_inline(child.first_name)}"]
    for t in teachers:
        parts = [_inline(t.name), _inline(t.role or "-"), _code(t.email) if t.email else "-"]
        line = "- " + " — ".join(parts)
        if t.phone:
            line += f" — {_inline(t.phone)}"
        lines.append(line)
    return "\n".join(lines)
