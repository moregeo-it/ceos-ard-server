"""Anchors of comments on selected text: what was selected, and how to find it again after edits.

A selection in the source is given as UTF-16 offsets into the text with `\\n` line breaks, as editors and
browsers count. In a YAML file, the anchor records the field around the selection, and the quote is taken from
the field's parsed value. Elsewhere, and for selections across fields, the quote is taken from the file.

A selection in a form is given as the text and its context in the field's value, and searched for in the file.

To find the text again: search the quote in the field, then in the whole file. Repeated passages are told
apart by the text around them, then by the distance to the original line.
"""

import hashlib
import json
import re
from bisect import bisect_left
from dataclasses import dataclass
from functools import cached_property

import yaml

from app.utils.pfs_utils import PlainStringSafeLoader

# Characters of context kept before and after the quote
CONTEXT = 30
MAX_QUOTE = 10000
# A larger value is only hashed, not copied
MAX_VALUE_COPY = 64 * 1024
# Keys that identify an item of a list, as positions change
ITEM_KEYS = ("id", "name", "title")
YAML_SUFFIXES = (".yaml", ".yml")


class InvalidSelection(ValueError):
    pass


class SelectionMismatch(ValueError):
    """The file doesn't have the selected text at the given range, e.g. it changed since it was loaded."""


def normalize_line_breaks(text: str) -> str:
    return text.replace("\r\n", "\n").replace("\r", "\n")


def _collapse(text: str) -> str:
    return " ".join(text.split())


def _pattern(quote: str) -> re.Pattern | None:
    """The quote, with any whitespace matching any whitespace: indentation and folding differ between source and value."""
    words = quote.split()
    return re.compile(r"\s+".join(map(re.escape, words))) if words else None


def _hash(value) -> str:
    return hashlib.sha256(json.dumps(value, sort_keys=True, ensure_ascii=False, default=str).encode("utf-8")).hexdigest()


def field_pointer(segments: list) -> str:
    def escape(segment) -> str:
        part = str(segment["index"]) if isinstance(segment, dict) else str(segment)
        return part.replace("~", "~0").replace("/", "~1")

    return "".join(f"/{escape(segment)}" for segment in segments)


@dataclass
class Match:
    start: int
    end: int
    # JSON Pointer of the field the quote was found in, if any
    field: str | None


class SourceFile:
    """The saved text of a file, with its YAML node tree parsed on first use."""

    def __init__(self, text: str, name: str):
        self.text = normalize_line_breaks(text)
        self.is_yaml = name.lower().endswith(YAML_SUFFIXES)
        # Characters outside the BMP take two UTF-16 code units
        self._astral = [i for i, char in enumerate(self.text) if ord(char) > 0xFFFF]

    @cached_property
    def root(self) -> yaml.Node | None:
        if not self.is_yaml:
            return None
        try:
            return yaml.compose(self.text, Loader=PlainStringSafeLoader)
        except yaml.YAMLError:
            # A broken file can still be commented on, without fields
            return None

    def to_index(self, offset: int) -> int:
        shift = 0
        for index in self._astral:
            start = index + shift
            if start >= offset:
                break
            if start + 1 == offset:
                raise InvalidSelection("The selection starts or ends inside a character")
            shift += 1
        return offset - shift

    def to_offset(self, index: int) -> int:
        return index + bisect_left(self._astral, index)

    def line(self, index: int) -> int:
        return self.text.count("\n", 0, index) + 1

    def position(self, start: int, end: int) -> dict:
        return {
            "from": self.to_offset(start),
            "to": self.to_offset(end),
            "start_line": self.line(start),
            "end_line": self.line(max(start, end - 1)),
        }

    # --- Fields

    def find_enclosing(self, start: int, end: int) -> tuple[yaml.Node, list] | None:
        """The innermost value node around [start, end), and its path. None at the top level."""
        node, segments = self.root, []
        if node is None:
            return None
        while True:
            for segment, child in self._children(node):
                if child.start_mark.index <= start and end <= child.end_mark.index and child.start_mark.index < child.end_mark.index:
                    node, segments = child, [*segments, segment]
                    break
            else:
                return (node, segments) if segments else None

    def find_field(self, segments: list) -> tuple[yaml.Node, list] | None:
        """The node at a stored path, with its current path. List items are found by their key, if they had one."""
        node, current = self.root, []
        for segment in segments:
            if node is None:
                return None
            if isinstance(segment, dict):
                if not isinstance(node, yaml.SequenceNode):
                    return None
                found = None
                if "value" in segment:
                    items = [(i, item) for i, item in enumerate(node.value) if self._item_id(item, segment.get("key")) == segment["value"]]
                    if items:
                        found = min(items, key=lambda pair: abs(pair[0] - segment["index"]))
                elif segment["index"] < len(node.value):
                    found = (segment["index"], node.value[segment["index"]])
                if found is None:
                    return None
                index, node = found
                current.append(self._item_segment(index, node))
            else:
                if not isinstance(node, yaml.MappingNode):
                    return None
                node = next((value for key, value in node.value if isinstance(key, yaml.ScalarNode) and key.value == segment), None)
                current.append(segment)
        return (node, current) if node is not None else None

    def find_pointer(self, pointer: str) -> tuple[yaml.Node, list] | None:
        """The node at a JSON Pointer, and its path with list items by their key. None if it isn't a field of the YAML."""
        if self.root is None or not pointer.startswith("/"):
            return None
        node, segments = self.root, []
        for part in pointer[1:].split("/"):
            part = part.replace("~1", "/").replace("~0", "~")
            if isinstance(node, yaml.MappingNode):
                node = next((value for key, value in node.value if isinstance(key, yaml.ScalarNode) and key.value == part), None)
                segments.append(part)
            elif isinstance(node, yaml.SequenceNode) and part.isdigit() and int(part) < len(node.value):
                node = node.value[int(part)]
                segments.append(self._item_segment(int(part), node))
            else:
                return None
            if node is None:
                return None
        return node, segments

    def _children(self, node: yaml.Node):
        if isinstance(node, yaml.MappingNode):
            for key, value in node.value:
                if isinstance(key, yaml.ScalarNode):
                    yield key.value, value
        elif isinstance(node, yaml.SequenceNode):
            for index, item in enumerate(node.value):
                yield self._item_segment(index, item), item

    @staticmethod
    def _item_id(item: yaml.Node, key: str | None):
        if key is None:
            return item.value if isinstance(item, yaml.ScalarNode) else None
        if isinstance(item, yaml.MappingNode):
            for item_key, value in item.value:
                if isinstance(item_key, yaml.ScalarNode) and item_key.value == key and isinstance(value, yaml.ScalarNode):
                    return value.value
        return None

    @classmethod
    def _item_segment(cls, index: int, item: yaml.Node) -> dict:
        if isinstance(item, yaml.ScalarNode):
            return {"index": index, "value": item.value}
        for key in ITEM_KEYS:
            if (value := cls._item_id(item, key)) is not None:
                return {"index": index, "key": key, "value": value}
        return {"index": index}

    @staticmethod
    def value_of(node: yaml.Node):
        loader = PlainStringSafeLoader("")
        try:
            return loader.construct_document(node)
        finally:
            loader.dispose()

    # --- Search

    def search(self, quote: str, prefix: str, suffix: str, line: int, start: int = 0, end: int | None = None) -> tuple[int, int] | None:
        """The best match of the quote within [start, end): the most surrounding text in common, then the nearest line."""
        pattern = _pattern(quote)
        if pattern is None:
            return None
        end = len(self.text) if end is None else end
        prefix, suffix = _collapse(prefix), _collapse(suffix)
        best, best_score = None, None
        for match in pattern.finditer(self.text, start, end):
            before = _collapse(self.text[max(0, match.start() - 3 * CONTEXT) : match.start()])
            after = _collapse(self.text[match.end() : match.end() + 3 * CONTEXT])
            score = (_common_suffix(prefix, before) + _common_prefix(suffix, after), -abs(self.line(match.start()) - line))
            if best_score is None or score > best_score:
                best, best_score = (match.start(), match.end()), score
        return best


def _common_prefix(a: str, b: str) -> int:
    n = 0
    for x, y in zip(a, b, strict=False):
        if x != y:
            break
        n += 1
    return n


def _common_suffix(a: str, b: str) -> int:
    return _common_prefix(a[::-1], b[::-1])


def create_anchor(source: SourceFile, offset_from: int, offset_to: int, selected: str) -> dict:
    """The anchor of a selection in the saved file. `selected` is the text the client saw there."""
    start, end = source.to_index(offset_from), source.to_index(offset_to)
    if not 0 <= start < end <= len(source.text):
        raise InvalidSelection("The selection is empty or outside the file")
    if source.text[start:end] != normalize_line_breaks(selected):
        raise SelectionMismatch("The file has changed since it was loaded. Reload it and select the text again.")
    # Surrounding whitespace isn't part of what is commented on
    start += len(selected) - len(selected.lstrip())
    end -= len(selected) - len(selected.rstrip())
    if start >= end:
        raise InvalidSelection("Select some text to comment on")
    if end - start > MAX_QUOTE:
        raise InvalidSelection(f"Select at most {MAX_QUOTE} characters")

    anchor = {
        "field": None,
        "value_hash": None,
        "value": None,
        "quote": source.text[start:end],
        "prefix": source.text[max(0, start - CONTEXT) : start],
        "suffix": source.text[end : end + CONTEXT],
        "scope": "file",
        "lines": {"start": source.line(start), "end": source.line(end - 1)},
    }

    if (enclosing := source.find_enclosing(start, end)) is not None:
        node, segments = enclosing
        value = _record_field(anchor, source, node, segments)
        if isinstance(node, yaml.ScalarNode) and isinstance(value, str):
            anchor.update(_quote_in_value(source, node, value, start, end))
    return anchor


def create_form_anchor(source: SourceFile, pointer: str, selected: str, prefix: str, suffix: str) -> dict:
    """The anchor of text selected in a form field, given with its context in the field's value.

    A form shows parsed values, so the text is searched for: in the field if it is a field of the YAML file,
    otherwise in the whole file, e.g. when a codec turns a Markdown file into the form's fields."""
    quote = normalize_line_breaks(selected).strip()
    if not quote:
        raise InvalidSelection("Select some text to comment on")
    if len(quote) > MAX_QUOTE:
        raise InvalidSelection(f"Select at most {MAX_QUOTE} characters")
    prefix, suffix = normalize_line_breaks(prefix)[-CONTEXT:], normalize_line_breaks(suffix)[:CONTEXT]

    found = source.find_pointer(pointer)
    match = None
    if found is not None:
        node = found[0]
        match = source.search(quote, prefix, suffix, source.line(node.start_mark.index), node.start_mark.index, node.end_mark.index)
        value = source.value_of(node)
        if match is None and isinstance(value, str) and normalize_line_breaks(value).strip() == quote:
            # The whole value, which isn't in the source as such, e.g. as it has escapes
            match = _value_span(source, node)
    if match is None:
        match = source.search(quote, prefix, suffix, 1)
    if match is None:
        raise SelectionMismatch("The selected text isn't in the saved file. Save your changes or reload the file, and select it again.")

    start, end = match
    anchor = {
        "field": None,
        "value_hash": None,
        "value": None,
        # The form's own path of the field, for formats that aren't YAML
        "form_field": pointer,
        "quote": quote,
        "prefix": prefix,
        "suffix": suffix,
        "scope": "value",
        "lines": {"start": source.line(start), "end": source.line(end - 1)},
    }
    if found is not None:
        _record_field(anchor, source, *found)
    return anchor


def _value_span(source: SourceFile, node: yaml.Node) -> tuple[int, int]:
    """Where a field's value is in the source, without the whitespace after it."""
    start, end = node.start_mark.index, node.end_mark.index
    while end > start and source.text[end - 1].isspace():
        end -= 1
    return start, end


def _record_field(anchor: dict, source: SourceFile, node: yaml.Node, segments: list):
    """Record the YAML field of the anchor, with a copy of its value. Returns the value."""
    value = source.value_of(node)
    anchor["field"] = segments
    anchor["value_hash"] = _hash(value)
    if len(json.dumps(value, ensure_ascii=False, default=str)) <= MAX_VALUE_COPY:
        anchor["value"] = value
    return value


def _quote_in_value(source: SourceFile, node: yaml.ScalarNode, value: str, start: int, end: int) -> dict:
    """The quote and its context taken from the parsed value, which is what the field holds. Nothing if they differ,
    e.g. in an escape sequence; then the source text is kept."""
    pattern = _pattern(source.text[start:end])
    span_start = node.start_mark.index
    # The how-many-th occurrence in the source is the same one in the value
    nth = sum(1 for match in pattern.finditer(source.text, span_start, node.end_mark.index) if match.start() < start)
    matches = list(pattern.finditer(value))
    if nth >= len(matches):
        return {}
    match = matches[nth]
    return {
        "quote": match.group(0),
        "prefix": value[max(0, match.start() - CONTEXT) : match.start()],
        "suffix": value[match.end() : match.end() + CONTEXT],
        "scope": "value",
    }


def resolve_anchor(source: SourceFile, anchor: dict) -> Match | None:
    """Where the anchored text is now, or None if it can't be found."""
    quote, prefix, suffix, line = anchor["quote"], anchor["prefix"], anchor["suffix"], anchor["lines"]["start"]
    if anchor.get("field") and (found := source.find_field(anchor["field"])) is not None:
        node, segments = found
        field = field_pointer(segments)
        span = (node.start_mark.index, node.end_mark.index)
        if (match := source.search(quote, prefix, suffix, line, *span)) is not None:
            return Match(*match, field)
        if _hash(source.value_of(node)) == anchor["value_hash"]:
            # Unchanged, but the quote isn't in the source as such, e.g. it was escaped: the whole field
            return Match(*_value_span(source, node), field)
    if (match := source.search(quote, prefix, suffix, line)) is not None:
        enclosing = source.find_enclosing(*match)
        return Match(*match, field_pointer(enclosing[1]) if enclosing else None)
    return None
