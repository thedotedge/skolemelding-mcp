from skolemelding_mcp.api.models import Child
from skolemelding_mcp.recipients import limit_names, limit_recipients, split_parties

CHILD = Child(
    id="kari0001",
    first_name="Kari",
    full_name="Kari Nordmann",
    school_id="s1",
    school_name="Skole",
    class_name="3A",
    on_behalf_of="kari0001",
)

CLASS_LIST = (
    "Ola Hansen (Per Hansen (F), Liv Hansen (F)), "
    "Kari Nordmann (Mor Nordmann (F), Far Nordmann (F)), "
    "Nils Berg (Eva Berg (F)), "
    "Siri Dahl (Tor Dahl (F), Ane Dahl (F))"
)


def test_split_parties_respects_parentheses() -> None:
    assert split_parties(CLASS_LIST) == [
        "Ola Hansen (Per Hansen (F), Liv Hansen (F))",
        "Kari Nordmann (Mor Nordmann (F), Far Nordmann (F))",
        "Nils Berg (Eva Berg (F))",
        "Siri Dahl (Tor Dahl (F), Ane Dahl (F))",
    ]
    assert split_parties(" A ,, B ") == ["A", "B"]
    assert split_parties("") == []


def test_class_list_keeps_own_family_and_counts_the_rest() -> None:
    out = limit_recipients(CLASS_LIST, CHILD)
    assert out == "Kari Nordmann (Mor Nordmann (F), Far Nordmann (F)) + 3 other families"
    for name in ("Ola", "Per Hansen", "Nils", "Eva", "Siri", "Tor Dahl"):
        assert name not in out


def test_teacher_and_own_guardian_unchanged() -> None:
    assert limit_recipients("Lærer Larsen, Kari Nordmann (F)", CHILD) == (
        "Lærer Larsen, Kari Nordmann (F)"
    )
    assert limit_recipients("Lærer Larsen", CHILD) == "Lærer Larsen"


def test_single_other_family_is_kept() -> None:
    # One other family is a conversation partner, not a mailing list.
    text = "Per Hansen (Ola Hansen (F)), Kari Nordmann (F)"
    assert limit_recipients(text, CHILD) == text


def test_teacher_plus_class_list() -> None:
    out = limit_recipients(f"Lærer Larsen, {CLASS_LIST}", CHILD)
    assert out.startswith("Lærer Larsen, Kari Nordmann (")
    assert out.endswith("+ 3 other families")


def test_class_list_without_own_child() -> None:
    other = "Ola Hansen (Per Hansen (F)), Nils Berg (Eva Berg (F))"
    assert limit_recipients(other, CHILD) == "2 families"


def test_long_plain_name_lists_are_capped() -> None:
    names = ", ".join(f"Elev {i}" for i in range(1, 8))
    assert limit_recipients(names, CHILD) == "Elev 1, Elev 2, Elev 3 + 4 others"


def test_own_child_match_is_case_insensitive() -> None:
    text = "Ola Hansen (Per Hansen (F)), KARI NORDMANN (F), Nils Berg (Eva Berg (F))"
    assert limit_recipients(text, CHILD) == "KARI NORDMANN (F) + 2 other families"


def test_limit_names_for_confirmations() -> None:
    assert limit_names([], CHILD) == ""
    assert limit_names(["Mor Nordmann (Kari Nordmann)"], CHILD) == "Mor Nordmann (Kari Nordmann)"
    assert limit_names(["Per Hansen", "Eva Berg", "Tor Dahl"], CHILD) == "3 others"
    assert limit_names(["Per Hansen", "Mor Nordmann (Kari Nordmann)", "Eva Berg"], CHILD) == (
        "Mor Nordmann (Kari Nordmann) + 2 others"
    )
    assert limit_names(["Per Hansen"], CHILD) == "1 other"


def test_class_groups_are_named_not_counted_as_families() -> None:
    # Seen live: a message to two classes, "<class> (<roles>)", e.g. guardians + pupils.
    assert limit_recipients("3A (F + E), 3B (F + E)", CHILD) == "3A (F + E), 3B (F + E)"
    assert limit_recipients("Lærer Larsen, 10C (F)", CHILD) == "Lærer Larsen, 10C (F)"
    mixed = f"3A (F + E), {CLASS_LIST}"
    assert limit_recipients(mixed, CHILD).startswith("3A (F + E), Kari Nordmann (")
