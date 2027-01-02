"""How a list setting is read from the text of an env var, or from a list."""

import json
from typing import Any


def read_string_list(value: object) -> list[str]:
    """The items of a list setting's raw ``value``, each stripped, the empty ones dropped.

    ``value`` is a list, a JSON list as text (text that starts with ``[``) or comma-separated text. Any
    other shape and an item that is no string raise ``ValueError`` naming it alone; so does malformed JSON.
    """
    if isinstance(value, str):
        text = value.strip()
        value = json.loads(text) if text.startswith("[") else text.split(",")
    items: list[Any] = value if isinstance(value, list) else [value]
    refused = [item for item in items if not isinstance(item, str)]
    if refused:
        raise ValueError(f"must be a comma-separated string or a list of strings, got {refused[0]!r}")
    return [item for item in (part.strip() for part in items) if item]
