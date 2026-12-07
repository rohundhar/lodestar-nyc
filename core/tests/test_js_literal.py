"""The JavaScript literal reader behind the heatmap capture."""

from __future__ import annotations

import math

import pytest

from rentsearch.setup.js_literal import LiteralError, parse_literal


def value(text: str):
    parsed, _end = parse_literal(text)
    return parsed


def test_the_shapes_json_refuses():
    text = """[
      {name:"Astoria", 'rent': 3150, borough:'W. Queens',},  // a trailing comma
      /* a block comment */ [40.7307, -73.86519, 2575, 0],
    ]"""
    assert value(text) == [
        {"name": "Astoria", "rent": 3150, "borough": "W. Queens"},
        [40.7307, -73.86519, 2575, 0],
    ]


def test_strings_that_look_like_keys_are_left_alone():
    """The reason this is a parser and not a regex that quotes bare keys."""
    assert value('{note:"Busy, rent: high", x:1}') == {"note": "Busy, rent: high", "x": 1}


@pytest.mark.parametrize(
    "text,expected",
    [
        (r"'it\'s'", "it's"),
        (r'"tab\there"', "tab\there"),
        (r'"→"', "→"),
        (r'"\u{1F600}"', "😀"),
        (r'"\x41"', "A"),
        ("`plain template`", "plain template"),
    ],
)
def test_string_escapes(text: str, expected: str):
    assert value(text) == expected


@pytest.mark.parametrize(
    "text,expected",
    [("42", 42), ("-73.86519", -73.86519), ("2.5e3", 2500.0), (".5", 0.5), ("0x1F", 31)],
)
def test_numbers(text: str, expected):
    assert value(text) == expected


def test_constants():
    parsed = value("[true, false, null, undefined, Infinity, NaN]")
    assert parsed[:5] == [True, False, None, None, math.inf]
    assert math.isnan(parsed[5])


def test_it_starts_mid_source_and_reports_where_it_stopped():
    source = "const ROWS = [1, 2, 3]; const NEXT = {};"
    start = source.index("[")
    parsed, end = parse_literal(source, start)
    assert parsed == [1, 2, 3]
    assert source[end] == ";"


@pytest.mark.parametrize(
    "text,hint",
    [
        ("MEAN_1BR", "MEAN_1BR"),                     # a reference, not data
        ("[1, compute()]", "compute"),
        ('"never closed', "unterminated"),
        ("`hello ${name}`", "interpolated"),
        ("{a 1}", "':'"),
        ("[1 2]", "','"),
    ],
)
def test_anything_but_a_literal_is_refused_with_a_hint(text: str, hint: str):
    with pytest.raises(LiteralError, match=hint):
        value(text)
