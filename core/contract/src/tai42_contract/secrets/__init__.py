"""Secrets contract: the generic secret-value envelope and its transforms.

``SecretValue`` wraps a real value so it never leaks through a repr, a log
line, or a JSON dump; ``reveal`` is the sole way out. ``mask_secrets`` and
``unwrap_secrets`` walk a JSON-shaped structure to replace wrapped values with
a placeholder or their revealed contents. ``SecretText`` types a text a caller gives
as a secret: a plain ``str`` whose JSON schema says so.
"""

from __future__ import annotations

from collections.abc import Callable, Mapping
from typing import Annotated, Any, Final, cast

from pydantic import Field

SECRET_PLACEHOLDER = "[secret]"  # noqa: S105 - the text shown where a secret was, never the secret

SECRET_MARK: Final[Mapping[str, Any]] = {"format": "password", "writeOnly": True}
"""The JSON-schema keywords that mark a value a secret, those a pydantic ``SecretStr`` renders. None pins a type."""

SecretText = Annotated[str, Field(json_schema_extra=dict(SECRET_MARK))]
"""A ``str`` its JSON schema marks a secret, as it marks a ``SecretStr``; the value itself is a plain ``str``."""


class SecretValue:
    """A wrapped value that resists accidental disclosure.

    ``reveal`` is the only path to the real value; ``repr``/``str`` yield the
    placeholder. The envelope refuses every generic transport by design — json
    (no serializer) AND pickle/copy/deepcopy (``__reduce__`` raises): an
    un-audited path that tries to move it raises ``TypeError`` and fails loudly
    instead of leaking. Comparison/hashing use identity (inherited): value
    equality would invite timing and log traps.
    """

    __slots__ = ("_value",)

    def __init__(self, value: Any) -> None:
        """Wrap ``value`` so it never leaks through a repr, log, or serialization path."""
        self._value = value

    def reveal(self) -> Any:
        """Return the wrapped real value — the sole path out of the envelope."""
        return self._value

    def __reduce__(self) -> Any:
        """Refuse pickle/copy/deepcopy by raising, blocking every generic serialization transport."""
        # The reduce protocol backs pickle, copy, and deepcopy alike; refusing
        # it here blocks every generic serialization transport at one hook.
        raise TypeError("SecretValue refuses serialization transport")

    def __repr__(self) -> str:
        """Return the placeholder form, never the wrapped value."""
        return f"SecretValue({SECRET_PLACEHOLDER})"

    __str__ = __repr__


def mask_secrets(obj: Any) -> Any:
    """Deep copy ``obj`` with every ``SecretValue`` replaced by the placeholder.

    Dicts/lists/tuples are recursed (tuples return as lists); every other value
    passes through by reference. Never calls ``reveal``. A self-referential
    structure raises ``RecursionError`` — cycles are already invalid JSON.
    """
    return _walk(obj, _to_placeholder)


def unwrap_secrets(obj: Any) -> Any:
    """Deep copy ``obj`` with every ``SecretValue`` replaced by its revealed value.

    Same walk and cycle contract as ``mask_secrets``.
    """
    return _walk(obj, _to_revealed)


def contains_secrets(obj: Any) -> bool:
    """Whether ``obj`` holds any ``SecretValue`` leaf.

    Recurses dict/list/tuple with the same walk contract as ``mask_secrets``;
    never calls ``reveal``. Short-circuits on the first secret found.
    """
    if isinstance(obj, SecretValue):
        return True
    if isinstance(obj, dict):
        mapping = cast("dict[Any, Any]", obj)
        return any(contains_secrets(value) for value in mapping.values())
    if isinstance(obj, (list, tuple)):
        sequence = cast("list[Any] | tuple[Any, ...]", obj)
        return any(contains_secrets(item) for item in sequence)
    return False


def _to_placeholder(_secret: SecretValue) -> str:
    return SECRET_PLACEHOLDER


def _to_revealed(secret: SecretValue) -> Any:
    return secret.reveal()


def _walk(obj: Any, on_secret: Callable[[SecretValue], Any]) -> Any:
    if isinstance(obj, SecretValue):
        return on_secret(obj)
    if isinstance(obj, dict):
        mapping = cast("dict[Any, Any]", obj)
        return {key: _walk(value, on_secret) for key, value in mapping.items()}
    if isinstance(obj, (list, tuple)):
        sequence = cast("list[Any] | tuple[Any, ...]", obj)
        return [_walk(item, on_secret) for item in sequence]
    return obj


__all__ = [
    "SECRET_MARK",
    "SECRET_PLACEHOLDER",
    "SecretText",
    "SecretValue",
    "contains_secrets",
    "mask_secrets",
    "unwrap_secrets",
]
