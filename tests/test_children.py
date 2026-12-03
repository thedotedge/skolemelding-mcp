import pytest

from skolemelding_mcp.api.models import Child
from skolemelding_mcp.children import ChildNotFound, ChildRequired, resolve_child


def child(cid: str, first: str, full: str | None = None) -> Child:
    return Child(
        id=cid,
        first_name=first,
        full_name=full or first,
        school_id="s",
        school_name="S",
        class_name=None,
        on_behalf_of=cid,
    )


def test_resolve_child_single_optional() -> None:
    k = child("kari0001", "Kari")
    assert resolve_child([k], None) is k


def test_resolve_child_required_when_many() -> None:
    kids = [child("kari0001", "Kari"), child("ola00002", "Ola")]
    with pytest.raises(ChildRequired) as e:
        resolve_child(kids, None)
    assert "Kari (id kari0001), Ola (id ola00002)" in str(e.value)


def test_resolve_child_none() -> None:
    with pytest.raises(ChildNotFound, match="No children are linked"):
        resolve_child([], None)


def test_resolve_child_not_found_lists_children() -> None:
    with pytest.raises(ChildNotFound, match="ola00002"):
        resolve_child([child("ola00002", "Ola")], "zed")


def test_resolve_child_casefold_and_ambiguity() -> None:
    o = child("oy1", "Øyvind", "Øyvind Hansen")
    k1, k2 = child("k1", "Kari"), child("k2", "Kari")
    kids = [o, k1, k2]
    assert resolve_child(kids, "oyvind") is o
    assert resolve_child(kids, "ØYVIND") is o
    assert resolve_child(kids, "øyvind") is o
    with pytest.raises(ChildRequired) as e:
        resolve_child(kids, "kari")
    assert "k1" in str(e.value) and "k2" in str(e.value)
    assert resolve_child(kids, "k2") is k2


def test_resolve_child_full_name_first_word() -> None:
    a = child("a1", "Ola", "Ola Nordmann")
    assert resolve_child([a, child("b", "Kari")], "ola") is a


def test_empty_full_name_does_not_crash() -> None:
    a = child("a1", "Ola", "")
    assert resolve_child([a], "ola") is a


def test_shared_first_name_listing_uses_full_names() -> None:
    k1, k2 = child("k1", "Kari", "Kari Hansen"), child("k2", "Kari", "Kari Berg")
    with pytest.raises(ChildRequired) as e:
        resolve_child([k1, k2], None)
    msg = str(e.value)
    assert "Kari Hansen (id k1)" in msg and "Kari Berg (id k2)" in msg
