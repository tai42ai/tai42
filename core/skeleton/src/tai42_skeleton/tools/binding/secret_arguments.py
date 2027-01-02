"""Reveal the :class:`~tai42_contract.secrets.SecretValue` arguments a tool's input validation would reject.

A tool validates its arguments with pydantic before its body runs, and a ``SecretValue`` is not a
``str`` (nor any scalar): a secret sitting in a typed string leaf — a ``token: str`` parameter, a
``list[str]`` element, a typed model field, a ``dict[str, str]`` value — would be rejected at that
validation, so the value would never reach the tool. :func:`reveal_for_validation` reveals each such
value, and leaves wrapped one the tool's schema takes as it is (``Any`` / ``object``), so it is masked
wherever the run is recorded.

A parameter the tool marks ``Annotated[T, SecretArgument]`` takes the wrapper itself and sends its
revealed value only where it leaves the platform, so its key stays wrapped (:func:`secret_accepting_keys`).
"""

from __future__ import annotations

import inspect
from collections.abc import Callable, Iterable, Mapping
from typing import Any

from tai42_contract.secrets import SecretValue
from tai42_kit.utils.data.json_schema_util.argument_schema import ArgumentSchema, PlaceReading
from tai42_kit.utils.data.secret_argument import accepts_secrets
from tai42_kit.utils.lc import resolved_type_hints

from tai42_skeleton.tools.binding.schema import _declaring_function


def secret_accepting_keys(fn: Callable[..., Any], keys: Iterable[str]) -> frozenset[str]:
    """The ``keys`` whose parameter of ``fn`` is marked ``Annotated[T, SecretArgument]``.

    A key ``fn`` does not declare is one of its ``**extra`` keys, accepting when ``**extra`` is marked.
    """
    hints = resolved_type_hints(_declaring_function(fn))
    parameters = inspect.signature(fn).parameters
    extra = next((p.name for p in parameters.values() if p.kind is inspect.Parameter.VAR_KEYWORD), None)
    accepting: set[str] = set()
    for key in keys:
        name = key if key in parameters and key != extra else extra
        if name is not None and accepts_secrets(hints.get(name)):
            accepting.add(key)
    return frozenset(accepting)


def reveal_for_validation(
    values: dict[str, Any], parameters: Mapping[str, Any], *, accepting: frozenset[str] = frozenset()
) -> dict[str, Any]:
    """Return ``values`` with every ``SecretValue`` the tool's validation takes as plain text only revealed.

    ``parameters`` is the tool's input JSON schema, read by
    :class:`~tai42_kit.utils.data.json_schema_util.argument_schema.ArgumentSchema`. ``str | None`` is revealed;
    ``str | Any`` takes the wrapper unchanged, so the value stays wrapped, as does every value under a
    permissive container. A non-secret value passes through unchanged. The input is never mutated.

    A key in ``accepting`` names a parameter that takes the wrapper itself
    (:func:`secret_accepting_keys`) and is left as given.
    """
    schema = ArgumentSchema(parameters)
    arguments = schema.arguments()
    return {
        key: value if key in accepting else _reveal_value(value, schema, schema.below(arguments, key))
        for key, value in values.items()
    }


def _reveal_value(value: Any, schema: ArgumentSchema, reading: PlaceReading) -> Any:
    if isinstance(value, SecretValue):
        return value.reveal() if reading.text else value
    if isinstance(value, Mapping):
        return {key: _reveal_value(child, schema, schema.below(reading, str(key))) for key, child in value.items()}
    if isinstance(value, (list, tuple)):
        return [_reveal_value(child, schema, schema.below(reading, index)) for index, child in enumerate(value)]
    return value


__all__ = ["reveal_for_validation", "secret_accepting_keys"]
