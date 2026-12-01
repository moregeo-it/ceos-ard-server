"""Anchors of comments on selected text: creating them, and finding the text again after edits."""

import pytest

from app.utils.text_anchor import InvalidSelection, SelectionMismatch, SourceFile, create_anchor, create_form_anchor, resolve_anchor

REQUIREMENT = """id: mmr
title: Metadata Machine Readability
background: |-
    The first line of the background.
    The second line, about radar.
requirements:
    -   id: alpha
        description: Alpha text.
    -   id: beta
        description: Beta text.
references:
    - castagna2025
    - kiselev2015
"""


def anchor_on(text: str, selected: str, name: str = "x.yaml", nth: int = 0) -> dict:
    source = SourceFile(text, name)
    start = -1
    for _ in range(nth + 1):
        start = source.text.index(selected, start + 1)
    return create_anchor(source, source.to_offset(start), source.to_offset(start + len(selected)), selected)


def found(text: str, anchor: dict, name: str = "x.yaml") -> tuple[str, str | None] | None:
    """The text the anchor points to, and its field."""
    source = SourceFile(text, name)
    match = resolve_anchor(source, anchor)
    return (source.text[match.start : match.end], match.field) if match else None


def test_text_in_a_field():
    anchor = anchor_on(REQUIREMENT, "Machine")

    assert anchor["field"] == ["title"]
    assert (anchor["quote"], anchor["prefix"], anchor["suffix"]) == ("Machine", "Metadata ", " Readability")
    assert anchor["scope"] == "value"
    assert anchor["value"] == "Metadata Machine Readability"
    assert anchor["lines"] == {"start": 2, "end": 2}
    assert found(REQUIREMENT, anchor) == ("Machine", "/title")


def test_text_in_a_block_is_quoted_without_indentation():
    anchor = anchor_on(REQUIREMENT, "background.\n    The second")

    assert anchor["field"] == ["background"]
    assert anchor["quote"] == "background.\nThe second"
    assert anchor["prefix"] == "The first line of the "
    assert anchor["lines"] == {"start": 4, "end": 5}
    assert found(REQUIREMENT, anchor) == ("background.\n    The second", "/background")


def test_list_items_are_found_by_their_id():
    anchor = anchor_on(REQUIREMENT, "Beta")
    assert anchor["field"] == ["requirements", {"index": 1, "key": "id", "value": "beta"}, "description"]

    alpha, beta = "    -   id: alpha\n        description: Alpha text.\n", "    -   id: beta\n        description: Beta text.\n"
    reordered = REQUIREMENT.replace(alpha + beta, beta + alpha)
    assert found(reordered, anchor) == ("Beta", "/requirements/0/description")


def test_list_items_without_a_key_are_their_value():
    anchor = anchor_on(REQUIREMENT, "kiselev2015")
    assert anchor["field"] == ["references", {"index": 1, "value": "kiselev2015"}]
    assert found(REQUIREMENT.replace("    - castagna2025\n", ""), anchor) == ("kiselev2015", "/references/0")


def test_a_selection_across_fields_is_quoted_from_the_file():
    anchor = anchor_on(REQUIREMENT, "Alpha text.\n    -   id: beta")

    assert anchor["field"] == ["requirements"]
    assert anchor["scope"] == "file"
    assert anchor["quote"] == "Alpha text.\n    -   id: beta"
    assert found(REQUIREMENT, anchor) == ("Alpha text.\n    -   id: beta", "/requirements")


def test_a_selection_on_keys_at_the_top_level_has_no_field():
    anchor = anchor_on(REQUIREMENT, "id: mmr\ntitle")
    assert anchor["field"] is None
    assert anchor["value_hash"] is None
    assert found(REQUIREMENT, anchor) == ("id: mmr\ntitle", None)


def test_the_text_moves_with_edits():
    anchor = anchor_on(REQUIREMENT, "about radar")

    moved = "# A comment\n\n" + REQUIREMENT.replace("The second line, about radar.", "The second line, now longer and about radar.")
    assert found(moved, anchor) == ("about radar", "/background")


def test_text_moved_to_another_field_is_found_in_the_file():
    anchor = anchor_on(REQUIREMENT, "about radar")

    moved = REQUIREMENT.replace("    The second line, about radar.\n", "").replace("Alpha text.", "Alpha text about radar.")
    assert found(moved, anchor) == ("about radar", "/requirements/0/description")


def test_removed_text_is_not_found_until_it_comes_back():
    anchor = anchor_on(REQUIREMENT, "about radar")

    assert found(REQUIREMENT.replace("about radar", "about optics"), anchor) is None
    assert found(REQUIREMENT, anchor) == ("about radar", "/background")


def test_repeated_text_is_told_apart_by_the_text_around_it():
    text = "One cat sleeps here.\nTwo cat plays there.\n"
    anchor = anchor_on(text, "cat", name="x.md", nth=1)
    assert anchor["field"] is None

    source = SourceFile("Intro.\n" + text, "x.md")
    match = resolve_anchor(source, anchor)
    assert match.start == source.text.index("cat plays")


def test_repeated_text_in_a_field_keeps_its_occurrence():
    anchor = anchor_on("a: the cat and the cat\n", "cat", nth=1)
    assert (anchor["quote"], anchor["prefix"], anchor["suffix"]) == ("cat", "the cat and the ", "")

    source = SourceFile("a: the cat and the cat\n", "x.yaml")
    match = resolve_anchor(source, anchor)
    assert match.start == source.text.rindex("cat")


def test_an_unchanged_value_written_differently_points_to_the_field():
    anchor = anchor_on("title: café\n", "café")
    assert found('title: "caf\\u00e9"\n', anchor) == ('"caf\\u00e9"', "/title")


def test_utf16_offsets():
    text = "title: 😀 Accuracy\n"
    source = SourceFile(text, "x.yaml")
    # The emoji takes two UTF-16 code units
    anchor = create_anchor(source, 10, 18, "Accuracy")
    assert anchor["quote"] == "Accuracy"

    match = resolve_anchor(source, anchor)
    assert source.position(match.start, match.end) == {"from": 10, "to": 18, "start_line": 1, "end_line": 1}

    with pytest.raises(InvalidSelection):
        create_anchor(source, 8, 18, "\udc00 Accuracy")


def test_windows_line_breaks_count_as_one():
    anchor = anchor_on("id: x\r\ntitle: Accuracy\r\n", "Accuracy")
    assert anchor["lines"] == {"start": 2, "end": 2}
    assert found("id: x\ntitle: Accuracy\n", anchor) == ("Accuracy", "/title")


def test_surrounding_whitespace_is_not_quoted():
    anchor = anchor_on(REQUIREMENT, " Machine ")
    assert anchor["quote"] == "Machine"


@pytest.mark.parametrize(
    "offsets,selected,error",
    [
        ((7, 15), "Metadata", SelectionMismatch),
        ((0, 4), "id:x", SelectionMismatch),
        ((3, 4), " ", InvalidSelection),
        ((5, 2000), "x", InvalidSelection),
    ],
)
def test_invalid_selections(offsets, selected, error):
    with pytest.raises(error):
        create_anchor(SourceFile(REQUIREMENT, "x.yaml"), *offsets, selected)


def test_broken_yaml_is_anchored_like_text():
    text = "title: [unclosed\ndescription: Some text.\n"
    anchor = anchor_on(text, "Some text")
    assert anchor["field"] is None
    assert found(text, anchor) == ("Some text", None)


# A glossary term, which a codec turns into form fields that aren't paths in the file
TERM = """---
title: Pixel
---

## 1 Definition

The smallest element of an image.

### Notes

An element of an image, not of a sensor.
"""


def test_text_in_a_form_field_of_yaml():
    anchor = create_form_anchor(SourceFile(REQUIREMENT, "x.yaml"), "/background", "about radar", "The second line, ", ".")

    assert anchor["field"] == ["background"]
    assert anchor["form_field"] == "/background"
    assert (anchor["quote"], anchor["prefix"], anchor["suffix"]) == ("about radar", "The second line, ", ".")
    assert anchor["lines"] == {"start": 5, "end": 5}
    assert found(REQUIREMENT, anchor) == ("about radar", "/background")


def test_a_whole_field_with_escapes_is_the_field():
    text = 'title: "Say \\"hi\\" now"\nid: x\n'
    anchor = create_form_anchor(SourceFile(text, "x.yaml"), "/title", 'Say "hi" now', "", "")

    assert anchor["field"] == ["title"]
    assert found(text, anchor) == ('"Say \\"hi\\" now"', "/title")
    assert found(text.replace("now", "later"), anchor) is None


def test_list_items_selected_in_a_form_are_found_by_their_id():
    anchor = create_form_anchor(SourceFile(REQUIREMENT, "x.yaml"), "/requirements/1/description", "Beta", "", " text.")
    assert anchor["field"] == ["requirements", {"index": 1, "key": "id", "value": "beta"}, "description"]


def test_text_in_a_form_field_of_another_format_is_searched_in_the_file():
    # The first "element of an image" is in the definition, the selected one in the notes
    anchor = create_form_anchor(SourceFile(TERM, "pixel.md"), "/definitions/0/notes", "element of an image", "An ", ", not of a sensor.")

    assert anchor["field"] is None
    assert anchor["form_field"] == "/definitions/0/notes"
    assert anchor["lines"] == {"start": 11, "end": 11}

    source = SourceFile("Intro.\n" + TERM, "pixel.md")
    match = resolve_anchor(source, anchor)
    assert source.line(match.start) == 12


def test_form_selections_must_be_in_the_saved_file():
    with pytest.raises(SelectionMismatch):
        create_form_anchor(SourceFile(TERM, "pixel.md"), "/title", "Picture element", "", "")
    with pytest.raises(InvalidSelection):
        create_form_anchor(SourceFile(TERM, "pixel.md"), "/title", " \n ", "", "")
