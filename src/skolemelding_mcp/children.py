"""Resolve a user-supplied child selector to exactly one child."""

import unicodedata

from skolemelding_mcp.api.models import Child

_MAP = str.maketrans({"ø": "o", "å": "a"})


class ChildRequired(Exception):
    """A child must be named (none given, or the selector is ambiguous)."""


class ChildNotFound(Exception):
    """No child matches the selector."""


def _fold(text: str) -> str:
    s = text.casefold().replace("æ", "ae").translate(_MAP)
    s = unicodedata.normalize("NFKD", s)
    return "".join(c for c in s if not unicodedata.combining(c)).strip()


def first_word(full_name: str) -> str:
    """The first whitespace-separated word of ``full_name``, or "" if it has none."""
    words = full_name.split()
    return words[0] if words else ""


def _listing(children: list[Child]) -> str:
    firsts = [_fold(c.first_name) for c in children]
    parts: list[str] = []
    for c, f in zip(children, firsts, strict=True):
        name = c.full_name if firsts.count(f) > 1 and c.full_name else c.first_name
        parts.append(f"{name} (id {c.id})")
    return ", ".join(parts)


def resolve_child(children: list[Child], selector: str | None) -> Child:
    if not children:
        raise ChildNotFound("No children are linked to this account.")
    if selector is None or not selector.strip():
        if len(children) == 1:
            return children[0]
        raise ChildRequired(f"Several children are linked; name one: {_listing(children)}.")
    sel = selector.strip()
    for c in children:
        if c.id == sel:
            return c
    folded = _fold(sel)
    matches = [
        c
        for c in children
        if folded in {_fold(c.first_name), _fold(c.full_name), _fold(first_word(c.full_name))}
    ]
    if not matches:
        raise ChildNotFound(f"No child matches {selector!r}. Children: {_listing(children)}.")
    if len(matches) > 1:
        raise ChildRequired(
            f"{selector!r} matches several children; use an id: {_listing(matches)}."
        )
    return matches[0]
