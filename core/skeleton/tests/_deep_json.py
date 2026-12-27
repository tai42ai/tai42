"""JSON nested as deep as the parser reads."""

from __future__ import annotations

import json


def _array(levels: int) -> str:
    return "[" * levels + "]" * levels


def _parses(levels: int) -> bool:
    try:
        json.loads(_array(levels))
    except RecursionError:
        return False
    return True


def deepest_json_array() -> str:
    """An array nested nearly as deep as the parser reads: a few levels are left for a caller deeper in the stack."""
    parsed, refused = 1, 2
    while _parses(refused):
        parsed, refused = refused, refused * 2
    while refused - parsed > 1:
        middle = (parsed + refused) // 2
        if _parses(middle):
            parsed = middle
        else:
            refused = middle
    return _array(parsed - 100)
