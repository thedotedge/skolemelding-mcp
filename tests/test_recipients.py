from skolemelding_mcp.api.models import Child
from skolemelding_mcp.recipients import (
    HIDDEN_LIST,
    OwnFamily,
    limit_names,
    limit_recipients,
    split_parties,
)

CHILD = Child(
    id="kari0001",
    first_name="Kari",
    full_name="Kari Nordmann",
    school_id="s1",
    school_name="Skole",
    class_name="3A",
    on_behalf_of="kari0001",
)
OWN = OwnFamily.of([CHILD], "Mor Nordmann")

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
    out = limit_recipients(CLASS_LIST, OWN)
    assert out == "Kari Nordmann (Mor Nordmann (F), Far Nordmann (F)) + 3 other families"
    for name in ("Ola", "Per Hansen", "Nils", "Eva", "Siri", "Tor Dahl"):
        assert name not in out


def test_teacher_and_own_guardian_unchanged() -> None:
    assert limit_recipients("Lærer Larsen, Kari Nordmann (F)", OWN) == (
        "Lærer Larsen, Kari Nordmann (F)"
    )
    assert limit_recipients("Lærer Larsen", OWN) == "Lærer Larsen"


def test_single_other_family_is_kept() -> None:
    # One other family is a conversation partner, not a mailing list.
    text = "Per Hansen (Ola Hansen (F)), Kari Nordmann (F)"
    assert limit_recipients(text, OWN) == text


def test_teacher_plus_class_list() -> None:
    out = limit_recipients(f"Lærer Larsen, {CLASS_LIST}", OWN)
    assert out.startswith("Lærer Larsen, Kari Nordmann (")
    assert out.endswith("+ 3 other families")


def test_class_list_without_own_child() -> None:
    other = "Ola Hansen (Per Hansen (F)), Nils Berg (Eva Berg (F))"
    assert limit_recipients(other, OWN) == "2 families"


def test_long_plain_name_lists_are_capped() -> None:
    names = ", ".join(f"Elev {i}" for i in range(1, 8))
    assert limit_recipients(names, OWN) == "Elev 1, Elev 2, Elev 3 + 4 others"


def test_own_child_match_is_case_insensitive() -> None:
    text = "Ola Hansen (Per Hansen (F)), KARI NORDMANN (F), Nils Berg (Eva Berg (F))"
    assert limit_recipients(text, OWN) == "KARI NORDMANN (F) + 2 other families"


def test_limit_names_for_confirmations() -> None:
    assert limit_names([], OWN) == ""
    assert limit_names(["Mor Nordmann"], OWN) == "Mor Nordmann"
    assert limit_names(["Per Hansen", "Eva Berg", "Tor Dahl"], OWN) == "3 others"
    assert limit_names(["Per Hansen", "Mor Nordmann (Kari Nordmann)", "Eva Berg"], OWN) == (
        "Mor Nordmann (Kari Nordmann) + 2 others"
    )
    assert limit_names(["Per Hansen"], OWN) == "1 other"


def test_class_groups_are_named_not_counted_as_families() -> None:
    # Seen live: a message to two classes, "<class> (<roles>)", e.g. guardians + pupils.
    assert limit_recipients("3A (F + E), 3B (F + E)", OWN) == "3A (F + E), 3B (F + E)"
    assert limit_recipients("Lærer Larsen, 10C (F)", OWN) == "Lærer Larsen, 10C (F)"
    mixed = f"3A (F + E), {CLASS_LIST}"
    assert limit_recipients(mixed, OWN).startswith("3A (F + E), Kari Nordmann (")


def test_own_name_must_match_whole_words() -> None:
    own = OwnFamily.of([CHILD.model_copy(update={"full_name": "Ole Berg"})])
    text = (
        "Nicole Bergstrom (Ane Bergstrom (F)), Per Hansen (Liv Hansen (F)), Eva Dahl (Tor Dahl (F))"
    )
    assert limit_recipients(text, own) == "3 families"


def test_first_name_alone_never_matches() -> None:
    own = OwnFamily.of([CHILD.model_copy(update={"full_name": "Kari"})])
    text = "Karianne Lie (Mona Lie (F)), Per Hansen (Kari Hansen (F)), Eva Dahl (Tor Dahl (F))"
    assert limit_recipients(text, own) == "3 families"


def test_unbalanced_brackets_hide_the_whole_list() -> None:
    text = "Lærer L (kontaktlærer, Ola Hansen (Per (F)), Kari Nordmann (Mor (F)), Nils Berg (E (F))"
    assert limit_recipients(text, OWN) == HIDDEN_LIST
    assert limit_recipients("Lærer (vikar", OWN) == "Lærer (vikar"


def test_siblings_count_as_own_family() -> None:
    sibling = CHILD.model_copy(update={"id": "ola00002", "full_name": "Ola Nordmann"})
    own = OwnFamily.of([CHILD, sibling], "Mor Nordmann")
    text = "Kari Nordmann (Mor (F)), Ola Nordmann (Mor (F)), Per Hansen (Liv Hansen (F))"
    assert limit_recipients(text, own) == text


def test_other_group_formats() -> None:
    for text in (
        "Trinn 3 (F), Trinn 4 (F)",
        "SFO (F), 1.-4. trinn (f + e)",
        "3A-gruppe (F), 3B (F)",
    ):
        assert limit_recipients(text, OWN) == text


def test_one_hidden_plain_name_is_singular() -> None:
    text = "A, B, C, D, Ola H (P (F)), Nils B (E (F))"
    assert limit_recipients(text, OWN) == "A, B, C + 2 other families + 1 other"
