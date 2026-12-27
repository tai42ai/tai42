"""Parse ``--key value`` CLI arguments and cast them to the options ``uvicorn.run`` takes."""

import json
from types import UnionType
from typing import Any, Literal, Union, get_args, get_origin, get_type_hints

# What the command itself gives the server, never an option.
_NOT_OPTIONS = ("app", "factory", "return")


def _is_value_token(token: str) -> bool:
    """Whether a token following a ``--key`` flag is that flag's value.

    ``--flag`` tokens and single-dash flags (``-q``) are not values; a
    single-dash token that parses as a negative number (``-5``, ``-5.5``) is a
    value; every other token is a value.
    """
    if token.startswith("--"):
        return False
    if token.startswith("-"):
        try:
            float(token)
        except ValueError:
            return False
        return True
    return True


def _get_cli_pairs(items: tuple[str, ...]) -> dict[str, str | None]:
    """Step 1: Structural Parse.

    Extracts --key value or --key=value into a raw string dictionary; a --key with no value after it holds ``None``.
    """
    pairs: dict[str, str | None] = {}
    i = 0
    while i < len(items):
        item = items[i]
        if not item.startswith("--"):
            i += 1
            continue

        raw_key = item[2:]
        if "=" in raw_key:
            key_part, value_str = raw_key.split("=", 1)
            key = key_part.replace("-", "_")
            pairs[key] = value_str
            i += 1
        else:
            key = raw_key.replace("-", "_")
            if i + 1 < len(items):
                next_item = items[i + 1]
                if _is_value_token(next_item):
                    pairs[key] = next_item
                    i += 2
                    continue

            pairs[key] = None
            i += 1
    return pairs


def _option(key: str) -> str:
    """The option as it is typed on the command line."""
    return "--" + key.replace("_", "-")


def _read_bool(value_str: str) -> bool:
    normalized = value_str.lower().strip()
    if normalized in ("true", "1", "yes", "on", "y"):
        return True
    if normalized in ("false", "0", "no", "off", "n"):
        return False
    raise ValueError(f"{value_str!r} is not a boolean (true/false, 1/0, yes/no, on/off, y/n)")


def _infer_and_cast(value_str: str, target_type: Any) -> Any:
    """Step 2: Smart Casting.

    Reads the value as ``target_type``, one member of an option's type; raises ``ValueError`` where it is not of it.
    """
    if target_type is bool:
        return _read_bool(value_str)
    if target_type in (int, float):
        try:
            return target_type(value_str)
        except ValueError:
            raise ValueError(f"{value_str!r} is not a number of type {target_type.__name__}") from None
    if get_origin(target_type) is Literal:
        if value_str in get_args(target_type):
            return value_str
        raise ValueError(f"{value_str!r} is not one of {', '.join(map(str, get_args(target_type)))}")

    # A structured value is written as JSON, and a text may be: ``list[tuple[str, str]]`` is checked by its
    # origin class, since a parameterized generic takes no ``isinstance``.
    check_type = get_origin(target_type) or target_type
    if check_type in (str, list, dict):
        try:
            value = json.loads(value_str)
        except ValueError:
            value = None
        if isinstance(value, check_type):
            return value
        if check_type is str:
            return value_str
        raise ValueError(f"{value_str!r} is not a JSON value of type {check_type.__name__}")
    raise ValueError(f"{value_str!r} is not a value the command line can give")


def _read_option(key: str, value_str: str | None, hint: Any) -> Any:
    """The option's value read as the first member of its type that takes it; refused by name where none does."""
    is_union = get_origin(hint) in (Union, UnionType)
    members = [member for member in get_args(hint) if member is not type(None)] if is_union else [hint]
    if value_str is None:
        if bool in members:
            return True
        raise ValueError(f"{_option(key)} needs a value")
    refusals = []
    for member in members:
        try:
            return _infer_and_cast(value_str, member)
        except ValueError as exc:
            refusals.append(str(exc))
    raise ValueError(f"{_option(key)}: {refusals[0]}")


def parse_and_validate_uvicorn_args(items: tuple[str, ...]) -> dict[str, Any]:
    """Main entry point for parsing and schema-matching.

    An option uvicorn does not take, one whose value is not of its type, or one that needs a value and is given
    none, raises ``ValueError`` naming it.
    """
    # Opt-in dependency (the "uvicorn" extra) — imported at call time so the
    # module (and the utils.runtime namespace) stays importable without it.
    from uvicorn.main import run

    raw_pairs = _get_cli_pairs(items)
    hints = {key: hint for key, hint in get_type_hints(run).items() if key not in _NOT_OPTIONS}
    final_kwargs: dict[str, Any] = {}

    for key, value_str in raw_pairs.items():
        if key not in hints:
            raise ValueError(f"{_option(key)} is not an option of the server")
        final_kwargs[key] = _read_option(key, value_str, hints[key])

    return final_kwargs
