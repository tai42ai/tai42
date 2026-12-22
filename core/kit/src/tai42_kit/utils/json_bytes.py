"""One value as UTF-8 JSON text, and how deep such a text nests."""

import json
from collections.abc import Callable
from typing import Any, NoReturn

_INT_MIN = -(2**63)
_INT_MAX = 2**64 - 1

# Maps every digit byte to ``d`` and every other byte to ``.``, so one C-level ``translate`` plus a substring search
# finds a run of 19 digits.
_DIGIT_MASK = bytes.maketrans(bytes(range(256)), bytes(b"d"[0] if 0x30 <= b <= 0x39 else b"."[0] for b in range(256)))
_DIGIT_RUN = b"d" * 19


def may_hold_wide_int(text: bytes) -> bool:
    """Whether the JSON ``text`` may hold an integer outside ``[-2**63, 2**64 - 1]``: each has 19 digits or more."""
    return _DIGIT_RUN in text.translate(_DIGIT_MASK)


# Turns every bracket into a square one and, with ``_NO_BRACKET``, leaves the brackets and the quotes alone.
_SQUARE = bytes.maketrans(b"{}", b"[]")
_NO_BRACKET = bytes(set(range(256)) - set(b'[]{}"'))


def nested_past(text: bytes, levels: int) -> bool:
    """Whether an object or array of the JSON ``text``, the outermost counted, lies deeper than ``levels``."""
    if text.count(b"[") + text.count(b"{") <= levels:
        return False
    if b"\\" in text:
        text = text.replace(b"\\\\", b"").replace(b'\\"', b"")
    # Every second part between quotes is a string's inside.
    brackets = b"".join(text.translate(_SQUARE, _NO_BRACKET).split(b'"')[::2])
    for _ in range(levels):
        if not brackets:
            return False
        # The innermost containers go, one level a turn.
        brackets = brackets.replace(b"[]", b"")
    return bool(brackets)


def _no_json_form(value: Any) -> NoReturn:
    raise TypeError(f"Object of type {type(value).__name__} is not JSON serializable")


def _bounded_int(text: str) -> int:
    number = int(text)
    if not _INT_MIN <= number <= _INT_MAX:
        raise ValueError(f"integer {text} exceeds the 64-bit range [{_INT_MIN}, {_INT_MAX}]")
    return number


def json_bytes(value: Any, *, default: Callable[[Any], Any] = _no_json_form, any_int: bool = False) -> bytes:
    """``value`` as compact UTF-8 JSON, ``default`` giving the JSON value of a type JSON does not know.

    A non-finite float is written ``null``. Every refusal is a ``TypeError``: a value or a key with no JSON form,
    whatever ``default`` raises, a lone surrogate, a value that holds itself, nesting past the interpreter's bound
    and, unless ``any_int``, an integer outside ``[-2**63, 2**64 - 1]``, which a reader of doubles would change.
    """
    try:
        return _encode(value, default, any_int)
    except TypeError:
        raise
    except Exception as exc:
        raise TypeError(str(exc)) from exc


def _dumps(value: Any, default: Callable[[Any], Any]) -> bytes:
    return json.dumps(value, default=default, ensure_ascii=False, separators=(",", ":")).encode()


def _encode(value: Any, default: Callable[[Any], Any], any_int: bool) -> bytes:
    data = _dumps(value, default)
    wide = not any_int and may_hold_wide_int(data)
    if not wide and b"NaN" not in data and b"Infinity" not in data:
        return data
    # A number's digits and a constant's name may also stand inside a string, so the text itself is read.
    constants: list[str] = []
    read = json.loads(data, parse_int=None if any_int else _bounded_int, parse_constant=constants.append)
    return _dumps(read, default) if constants else data
