"""Keep other families' names out of tool output.

The portal's ``From`` field lists every participant of a message. For a class-wide message
that is each child in the class with their guardians, e.g.
``Ola Hansen (Per Hansen (F), Liv Hansen (F)), Nils Berg (Eva Berg (F))``. Those families
never chose to have their names sent to anyone's AI provider, so only staff, your own
family, class groups and a single conversation partner are named; the rest become a count.
"""

import re
from collections.abc import Iterable

from skolemelding_mcp.api.models import Child

# Plain names (no parentheses) are usually staff; past this many it's a list of pupils.
_MAX_PLAIN = 3
# A bracket of role codes only: "(F)", "(F + E)". After a person's name it means "guardian
# of"; after a class or group name it addresses the whole group.
_ROLES = re.compile(r"\(\s*[A-Za-zÆØÅæøå]{1,2}(?:\s*\+\s*[A-Za-zÆØÅæøå]{1,2})*\s*\)")
_GROUP_WORD = re.compile(r"(?i)\b(?:trinn|klasse|gruppe|sfo|aks|alle)\b")
HIDDEN_LIST = "recipient list hidden"


class OwnFamily:
    """Full names of the signed-in parent and all their children.

    Only names of two or more words count: a first name alone (a fallback when the
    full name couldn't be looked up) would match strangers.
    """

    def __init__(self, names: Iterable[str | None]) -> None:
        words = [n.split() for n in names if n]
        self._patterns = [
            re.compile(r"(?<!\w)" + r"\s+".join(map(re.escape, w)) + r"(?!\w)", re.IGNORECASE)
            for w in words
            if len(w) >= 2
        ]

    @classmethod
    def of(cls, children: Iterable[Child], parent_name: str | None = None) -> OwnFamily:
        return cls([*(c.full_name for c in children), parent_name])

    def matches(self, party: str) -> bool:
        return any(p.search(party) for p in self._patterns)


def split_parties(text: str) -> list[str]:
    """Split on commas outside parentheses: one entry per person or family."""
    parties: list[str] = []
    depth = 0
    current: list[str] = []
    for ch in text:
        if ch == "(":
            depth += 1
        elif ch == ")":
            depth = max(depth - 1, 0)
        elif ch == "," and depth == 0:
            parties.append("".join(current))
            current = []
            continue
        current.append(ch)
    parties.append("".join(current))
    return [p.strip() for p in parties if p.strip()]


def _is_group(party: str) -> bool:
    """A whole class or group addressed by role, e.g. "3A (F + E)" or "Trinn 3 (F)"."""
    head, sep, rest = party.partition("(")
    head = head.strip()
    if not sep or _ROLES.fullmatch(f"({rest}") is None:
        return False
    return any(c.isdigit() for c in head) or head.isupper() or bool(_GROUP_WORD.search(head))


def _plural(n: int, one: str, many: str) -> str:
    return f"{n} {one if n == 1 else many}"


def limit_recipients(text: str, own: OwnFamily) -> str:
    """``text`` with other families' names replaced by a count when there are several."""
    if text.count("(") != text.count(")") and "," in text:
        # Can't tell where one party ends, so nothing can be named safely.
        return HIDDEN_LIST
    parties = split_parties(text)
    is_family = ["(" in p and not own.matches(p) and not _is_group(p) for p in parties]
    hide_families = sum(is_family) > 1
    kept: list[str] = []
    hidden_families = 0
    hidden_plain = 0
    for p, family in zip(parties, is_family, strict=True):
        if family:
            if hide_families:
                hidden_families += 1
            else:
                kept.append(p)
        elif "(" in p or own.matches(p):
            kept.append(p)  # own family or a class group
        elif sum("(" not in k and not own.matches(k) for k in kept) < _MAX_PLAIN:
            kept.append(p)
        else:
            hidden_plain += 1
    extra: list[str] = []
    if hidden_families:
        extra.append(_plural(hidden_families, "other family", "other families"))
    if hidden_plain:
        extra.append(_plural(hidden_plain, "other", "others"))
    if not extra:
        return ", ".join(kept)
    if not kept:
        return " + ".join(e.replace("other ", "", 1) for e in extra)
    return " + ".join([", ".join(kept), *extra])


def limit_names(names: Iterable[str], own: OwnFamily) -> str:
    """Names of people who confirmed a message: your own family named, the rest counted."""
    kept: list[str] = []
    hidden = 0
    for n in names:
        if own.matches(n):
            kept.append(n)
        else:
            hidden += 1
    if not hidden:
        return ", ".join(kept)
    count = _plural(hidden, "other", "others")
    return " + ".join([", ".join(kept), count]) if kept else count
