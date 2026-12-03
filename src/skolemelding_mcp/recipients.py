"""Keep other families' names out of tool output.

The portal's ``From`` field lists every participant of a message. For a class-wide message
that is each child in the class with their guardians, e.g.
``Ola Hansen (Per Hansen (F), Liv Hansen (F)), Nils Berg (Eva Berg (F))``. Those families
never chose to have their names sent to anyone's AI provider, so only staff, your own
child's family and a single conversation partner are named; the rest become a count.
"""

import re
from collections.abc import Iterable

from skolemelding_mcp.api.models import Child

# Plain names (no parentheses) are usually staff; past this many it's a list of pupils.
_MAX_PLAIN = 3
# A whole class addressed by role, e.g. "3A (F + E)": guardians and pupils of 3A. No person.
_GROUP = re.compile(r"\d{1,2}\s?[A-Za-zÆØÅæøå]{0,3} \([A-ZÆØÅ]{1,2}(?:\s*\+\s*[A-ZÆØÅ]{1,2})*\)")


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
    return _GROUP.fullmatch(party) is not None


def _is_own(party: str, child: Child) -> bool:
    return bool(child.full_name) and child.full_name.casefold() in party.casefold()


def _join(kept: list[str], hidden: int, one: str, many: str) -> str:
    """``a, b + 3 others``; with nothing named, just the count (``3 families``)."""
    if not hidden:
        return ", ".join(kept)
    noun = one if hidden == 1 else many
    if not kept:
        return f"{hidden} {noun.removeprefix('other ')}"
    return f"{', '.join(kept)} + {hidden} {noun}"


def limit_recipients(text: str, child: Child) -> str:
    """``text`` with other families' names replaced by a count when there are several."""
    parties = split_parties(text)
    families = [p for p in parties if "(" in p and not _is_own(p, child) and not _is_group(p)]
    hide_families = len(families) > 1
    kept: list[str] = []
    hidden_families = 0
    hidden_plain = 0
    plain = 0
    for p in parties:
        if _is_own(p, child) or _is_group(p):
            kept.append(p)
        elif "(" in p:
            if hide_families:
                hidden_families += 1
            else:
                kept.append(p)
        elif plain < _MAX_PLAIN:
            plain += 1
            kept.append(p)
        else:
            hidden_plain += 1
    if hidden_families:
        out = _join(kept, hidden_families, "other family", "other families")
        return f"{out} + {hidden_plain} others" if hidden_plain else out
    return _join(kept, hidden_plain, "other", "others")


def limit_names(names: Iterable[str], child: Child) -> str:
    """Names of people who confirmed a message: your own family named, the rest counted."""
    kept: list[str] = []
    hidden = 0
    for n in names:
        if _is_own(n, child):
            kept.append(n)
        else:
            hidden += 1
    return _join(kept, hidden, "other", "others")
