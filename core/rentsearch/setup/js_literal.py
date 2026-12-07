"""Read one JavaScript literal out of a page's source, without running any JavaScript.

Some public maps ship their data as literals inside an inline <script>:
`const ROWS = [{name:"Astoria",rent:3150}, ...];`. That is almost JSON -- but not quite:
keys are bare, strings may use single quotes, arrays end with a trailing comma, and
comments can sit anywhere. `json.loads` refuses all four, and a regex that quotes keys
also rewrites any string that happens to contain `, word:`. So this is a small parser
for the literal subset: objects, arrays, strings, numbers, true/false/null.

Anything else -- a reference to another variable, a function call, an expression --
raises LiteralError naming what it found, which is exactly the hint whoever writes the
extraction recipe needs.
"""

from __future__ import annotations

import math
import re
from typing import Any

_SPACE = re.compile(r"(?:\s+|//[^\n]*|/\*.*?\*/)*", re.S)
_NUMBER = re.compile(r"[-+]?(?:0[xX][0-9a-fA-F]+|(?:\d+\.?\d*|\.\d+)(?:[eE][-+]?\d+)?)")
_IDENT = re.compile(r"[A-Za-z_$][\w$]*")
_STRING_BODY = {
    '"': re.compile(r'(?:[^"\\\n]|\\.)*', re.S),
    "'": re.compile(r"(?:[^'\\\n]|\\.)*", re.S),
    "`": re.compile(r"(?:[^`\\$]|\\.|\$(?!\{))*", re.S),
}
_ESCAPE = re.compile(r"\\(u\{[0-9a-fA-F]+\}|u[0-9a-fA-F]{4}|x[0-9a-fA-F]{2}|\r\n|.)", re.S)
_SIMPLE_ESCAPES = {
    "n": "\n", "t": "\t", "r": "\r", "b": "\b", "f": "\f", "v": "\v", "0": "\0",
    "\n": "", "\r\n": "",  # a backslash at the end of a line continues the string
}
_CONSTANTS: dict[str, Any] = {
    "true": True, "false": False, "null": None, "undefined": None,
    "NaN": math.nan, "Infinity": math.inf,
}


class LiteralError(ValueError):
    """The text at `position` is not a plain literal."""

    def __init__(self, message: str, position: int):
        self.position = position
        super().__init__(f"{message} (at offset {position})")


def _skip(source: str, index: int) -> int:
    return _SPACE.match(source, index).end()


def _unescape(match: re.Match) -> str:
    code = match.group(1)
    if code.startswith("u{"):
        return chr(int(code[2:-1], 16))
    if code[0] in "ux" and len(code) > 1:
        return chr(int(code[1:], 16))
    return _SIMPLE_ESCAPES.get(code, code)


def _string(source: str, index: int) -> tuple[str, int]:
    quote = source[index]
    body = _STRING_BODY[quote].match(source, index + 1)
    end = body.end()
    if end >= len(source) or source[end] != quote:
        raise LiteralError("unterminated or interpolated string", index)
    return _ESCAPE.sub(_unescape, body.group(0)), end + 1


def _number(source: str, index: int) -> tuple[float | int, int]:
    match = _NUMBER.match(source, index)
    if not match:
        raise LiteralError("expected a number", index)
    text = match.group(0)
    if text.lstrip("+-").lower().startswith("0x"):
        value: float | int = int(text, 16)
    elif re.fullmatch(r"[-+]?\d+", text):
        value = int(text)
    else:
        value = float(text)
    return value, match.end()


def _value(source: str, index: int) -> tuple[Any, int]:
    index = _skip(source, index)
    if index >= len(source):
        raise LiteralError("ran out of text", index)
    char = source[index]

    if char == "[":
        items: list[Any] = []
        index = _skip(source, index + 1)
        while source[index:index + 1] != "]":
            item, index = _value(source, index)
            items.append(item)
            index = _skip(source, index)
            if source[index:index + 1] == ",":
                index = _skip(source, index + 1)
            elif source[index:index + 1] != "]":
                raise LiteralError("expected ',' or ']' in an array", index)
        return items, index + 1

    if char == "{":
        obj: dict[str, Any] = {}
        index = _skip(source, index + 1)
        while source[index:index + 1] != "}":
            if source[index:index + 1] in ("'", '"', "`"):
                key, index = _string(source, index)
            elif ident := _IDENT.match(source, index):
                key, index = ident.group(0), ident.end()
            elif num := _NUMBER.match(source, index):
                key, index = num.group(0), num.end()
            else:
                raise LiteralError("expected a property name", index)
            index = _skip(source, index)
            if source[index:index + 1] != ":":
                raise LiteralError(f"expected ':' after {key!r}", index)
            obj[key], index = _value(source, index + 1)
            index = _skip(source, index)
            if source[index:index + 1] == ",":
                index = _skip(source, index + 1)
            elif source[index:index + 1] != "}":
                raise LiteralError("expected ',' or '}' in an object", index)
        return obj, index + 1

    if char in ("'", '"', "`"):
        return _string(source, index)

    if char.isdigit() or char in "-+.":
        return _number(source, index)

    ident = _IDENT.match(source, index)
    if ident:
        word = ident.group(0)
        if word in _CONSTANTS:
            return _CONSTANTS[word], ident.end()
        raise LiteralError(f"found the expression {word!r}, not a literal", index)

    raise LiteralError(f"unexpected character {char!r}", index)


def parse_literal(source: str, start: int = 0) -> tuple[Any, int]:
    """Parse the one literal that begins at `start`: (value, offset just past it)."""
    return _value(source, start)
