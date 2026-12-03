from datetime import datetime

from pydantic import BaseModel


class Child(BaseModel):
    id: str
    first_name: str
    full_name: str
    school_id: str | None
    school_name: str | None
    class_name: str | None
    on_behalf_of: str


class MessageSummary(BaseModel):
    id: str
    thread_id: str
    subject: str
    sender: str
    sent_at: datetime
    unread: bool
    has_attachments: bool
    needs_reply: bool
    is_reply_allowed: bool
    preview: str = ""


class Attachment(BaseModel):
    id: str
    filename: str
    path: str
    size: int | None = None
    content_type: str | None = None


class ThreadEntry(BaseModel):
    author: str
    sent_at: datetime
    body_html: str
    attachments: list[Attachment]


class MessageDetail(BaseModel):
    summary: MessageSummary
    entries: list[ThreadEntry]
    question: str | None
    confirmed_by: list[str]


class Teacher(BaseModel):
    name: str
    role: str | None
    email: str | None
    phone: str | None


class Page[T](BaseModel):
    items: list[T]
    next_cursor: str | None
