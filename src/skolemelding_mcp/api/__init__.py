"""Typed read API for the Skolemelding portal."""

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

__all__ = [
    "Attachment",
    "Child",
    "MessageDetail",
    "MessageSummary",
    "Page",
    "SkolemeldingApi",
    "Teacher",
    "ThreadEntry",
]
