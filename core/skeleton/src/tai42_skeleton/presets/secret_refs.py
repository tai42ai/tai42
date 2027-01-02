"""Resolve ``!ENV`` secret references baked into a preset's ``fixed_kwargs``.

A ``fixed_kwargs`` scalar-string leaf written ``!ENV ${VAR}`` (or ``!ENV
${VAR:default}``) is a secret REFERENCE, not a stored credential: the store keeps
the marker verbatim and every read / list / version / export returns it, while
:func:`resolve_secret_refs` — called once at the bind chokepoint — materialises
each reference from the process environment for the in-memory tool only.

A present variable resolves to its value wrapped in
:class:`~tai42_contract.secrets.SecretValue`, so the framework masks it wherever a
bound run is recorded; an absent variable WITH a ``:default`` resolves to that
default text in the CLEAR (an opt-in non-secret config value, never a credential);
an absent REQUIRED variable — a bare ``${VAR}`` — raises loudly naming the variable
and the leaf, never a silent empty or ``"N/A"`` bake. The marker grammar is the
platform's one authority (:data:`~tai42_kit.utils.data.env_markers.ENV_REF`).

A resolved value keeps its reference (:class:`ReferencedSecret`), so what must store it stores the
reference in its place: :func:`take_out_secrets` takes each such value out of a structure, and
:func:`put_back_secrets` reads the references again at those places alone.

The read views :func:`redact_baked_secrets` and :func:`mask_all_baked_secrets` mask a
baked value a read-scoped principal must not see, the first as the base tool's input schema
says it is a secret. :func:`keep_masked_values` is their
inverse at a write: a mask sent back stands for the stored value it was read over.
"""

from __future__ import annotations

import os
from collections.abc import Mapping, Sequence
from copy import deepcopy
from typing import Any

from tai42_contract.secrets import SECRET_PLACEHOLDER, SecretValue
from tai42_kit.utils.data.env_markers import escape_json_pointer_token, is_env_marker, parse_env_marker
from tai42_kit.utils.data.json_schema_util.argument_schema import ArgumentSchema, PlaceReading

#: The place of a sent value the stored kwargs do not hold; a stored ``None`` is a value.
_NOT_STORED = object()

#: A secret's place in a JSON-shaped structure, key by key, and the reference it is read by.
type SecretPlace = tuple[list[str | int], str]


class ReferencedSecret(SecretValue):
    """A secret read from the environment that names the ``!ENV`` reference it was read by."""

    __slots__ = ("reference",)

    def __init__(self, value: str, reference: str) -> None:
        """Wrap ``value``, read by ``reference``."""
        super().__init__(value)
        self.reference = reference


def take_out_secrets(value: dict[str, Any]) -> tuple[dict[str, Any], list[SecretPlace]]:
    """``value`` with ``None`` in each secret's place, and each such place with its reference.

    A secret that names no reference raises :class:`ValueError` naming its place: it could not be read again.
    """
    places: list[SecretPlace] = []
    return {key: _taken_out(child, [key], places) for key, child in value.items()}, places


def _taken_out(node: Any, path: list[str | int], places: list[SecretPlace]) -> Any:
    if isinstance(node, SecretValue):
        places.append((path, _reference_of(node, path)))
        return None
    if isinstance(node, Mapping):
        return {key: _taken_out(child, [*path, key], places) for key, child in node.items()}
    if isinstance(node, (list, tuple)):
        return [_taken_out(child, [*path, index], places) for index, child in enumerate(node)]
    return node


def _reference_of(secret: SecretValue, path: Sequence[str | int]) -> str:
    if isinstance(secret, ReferencedSecret):
        return secret.reference
    raise ValueError(f"the secret at {_pointer(path)} names no reference it could be read by again")


def _pointer(path: Sequence[str | int]) -> str:
    return "".join(f"/{escape_json_pointer_token(str(part))}" for part in path)


def put_back_secrets(value: dict[str, Any], places: Sequence[SecretPlace]) -> dict[str, Any]:
    """A copy of ``value`` with each reference of ``places`` resolved in its place, every other text left a text."""
    whole = deepcopy(value)
    for path, reference in places:
        node: Any = whole
        for part in path[:-1]:
            node = node[part]
        node[path[-1]] = _resolve_leaf(reference, _pointer(path))
    return whole


def resolve_secret_refs(fixed_kwargs: dict[str, Any]) -> dict[str, Any]:
    """Return ``fixed_kwargs`` with every ``!ENV`` secret-reference leaf resolved.

    Walks every scalar string leaf (through nested dicts and lists). A leaf that is
    not an ``!ENV`` marker — and every non-string value — passes through unchanged,
    so a literal kwarg bakes exactly as authored. A marker leaf resolves per the
    module rules: a present variable → its value wrapped in :class:`ReferencedSecret`; an
    absent variable with a ``:default`` → the default text; an absent required
    variable, or a marker that is not a single ``${VAR[:default]}`` reference → a
    loud :class:`ValueError` naming the variable and the leaf's json-pointer. The
    input is never mutated — a fresh structure is returned.
    """
    return {key: _resolve(value, f"/{escape_json_pointer_token(str(key))}") for key, value in fixed_kwargs.items()}


def _resolve(node: Any, pointer: str) -> Any:
    """Rebuild ``node`` resolving every ``!ENV`` scalar leaf; non-string leaves pass through."""
    if isinstance(node, Mapping):
        return {key: _resolve(value, f"{pointer}/{escape_json_pointer_token(str(key))}") for key, value in node.items()}
    if isinstance(node, (list, tuple)):
        return [_resolve(value, f"{pointer}/{index}") for index, value in enumerate(node)]
    if isinstance(node, str):
        return _resolve_leaf(node, pointer)
    return node


def _resolve_leaf(leaf: str, pointer: str) -> Any:
    """Resolve a single scalar leaf: an ``!ENV`` marker → its value, else the leaf unchanged."""
    if not is_env_marker(leaf):
        return leaf
    ref = parse_env_marker(leaf)
    if ref is None:
        raise ValueError(
            f"preset secret reference at {pointer} is malformed: a fixed_kwargs !ENV value "
            "must be exactly '!ENV ${VAR}' or '!ENV ${VAR:default}' — a single environment "
            "reference with no surrounding text or extra references"
        )
    var = ref.var
    if var in os.environ:
        return ReferencedSecret(os.environ[var], leaf)
    if ref.default is not None:
        return ref.default
    raise ValueError(
        f"preset secret reference at {pointer} resolves to no environment variable: "
        f"set {var}, or give the reference a default ('!ENV ${{{var}:...}}')"
    )


def redact_baked_secrets(fixed_kwargs: dict[str, Any], base_parameters: Mapping[str, Any]) -> dict[str, Any]:
    """Return ``fixed_kwargs`` with every baked value under a SECRET-typed leaf masked.

    A read-view transform for the preset read doors (``get_preset`` / ``get_version`` /
    ``list_versions``): the stored body and the bind / execute paths keep the real
    value — only the value handed to a read-scoped principal is masked. ``base_parameters``
    is the base tool's input JSON schema; a value it says is a secret
    (:class:`~tai42_kit.utils.data.json_schema_util.argument_schema.ArgumentSchema`) reads as the platform mask
    (:data:`~tai42_contract.secrets.SECRET_PLACEHOLDER`). One option of a union is enough: a value a
    caller could route to a secret option is never surfaced in the clear.

    An ``!ENV ${VAR[:default]}`` marker is left verbatim: it is a reference the store
    keeps, never a baked credential, so masking it would hide nothing and lose the
    reference. A non-secret leaf, and a value under a PERMISSIVE (``Any`` / ``object``)
    branch that pydantic never types as secret, pass through unchanged. The input is
    never mutated — a fresh structure is returned.

    This is NOT the backup export: ``versioning/backup.py`` produces a deliberately
    secret-bearing, default-off opaque dump meant to restore verbatim, so it reads the
    store directly and is never routed through this seam — masking there would corrupt a
    restore.
    """
    schema = ArgumentSchema(base_parameters)
    arguments = schema.arguments()
    return {key: _redact_value(value, schema, schema.below(arguments, key)) for key, value in fixed_kwargs.items()}


def _redact_value(value: Any, schema: ArgumentSchema, reading: PlaceReading) -> Any:
    if reading.secret:
        return value if is_env_marker(value) else SECRET_PLACEHOLDER
    if isinstance(value, Mapping):
        return {key: _redact_value(child, schema, schema.below(reading, str(key))) for key, child in value.items()}
    if isinstance(value, (list, tuple)):
        return [_redact_value(child, schema, schema.below(reading, index)) for index, child in enumerate(value)]
    return value


def mask_all_baked_secrets(fixed_kwargs: dict[str, Any]) -> dict[str, Any]:
    """Mask every baked leaf (markers kept) — the fail-closed read-view when no base schema is available.

    An unbindable preset (its base tool's plugin absent) offers no input schema to tell
    a secret leaf from a plain config one, so a read masks every baked value rather than
    risk surfacing a baked credential. An ``!ENV ${VAR[:default]}`` marker is a
    reference the store keeps, not a credential, so it is left verbatim. The input is
    never mutated — a fresh structure is returned.
    """
    return {key: _mask_all(value) for key, value in fixed_kwargs.items()}


def _mask_all(value: Any) -> Any:
    """Rebuild ``value`` masking every scalar leaf; an ``!ENV`` marker leaf is kept verbatim."""
    if isinstance(value, Mapping):
        return {key: _mask_all(child) for key, child in value.items()}
    if isinstance(value, (list, tuple)):
        return [_mask_all(child) for child in value]
    if is_env_marker(value):
        return value
    return SECRET_PLACEHOLDER


def keep_masked_values(sent: dict[str, Any], stored: Mapping[str, Any]) -> dict[str, Any]:
    """Return ``sent`` with every mask in it replaced by the value ``stored`` holds at the same place.

    A read answers a baked credential as :data:`~tai42_contract.secrets.SECRET_PLACEHOLDER`, so a writer who
    sends the read's kwargs back sends the mask where the credential stays as it is. A list's entry is the
    stored one at its place while both lists have one length and the entry reads as that one, its masks
    aside. Entries that read alike cannot be told apart, so they keep the stored order. A mask with no
    stored value at its place raises :class:`ValueError` naming the place. The inputs are never mutated.
    """
    return _keep_masked(sent, stored, "")


def _keep_masked(sent: Any, stored: Any, pointer: str) -> Any:
    if sent == SECRET_PLACEHOLDER:
        if stored is _NOT_STORED:
            raise ValueError(
                f"the value at {pointer} is the mask {SECRET_PLACEHOLDER} and stands for no stored value: "
                "send the value itself"
            )
        return stored
    if isinstance(sent, Mapping):
        held = stored if isinstance(stored, Mapping) else {}
        return {
            key: _keep_masked(value, held.get(key, _NOT_STORED), f"{pointer}/{escape_json_pointer_token(str(key))}")
            for key, value in sent.items()
        }
    if isinstance(sent, (list, tuple)):
        paired = isinstance(stored, (list, tuple)) and len(stored) == len(sent)
        return [
            _keep_masked(
                value,
                stored[index] if paired and _reads_as(value, stored[index]) else _NOT_STORED,
                f"{pointer}/{index}",
            )
            for index, value in enumerate(sent)
        ]
    return sent


def _reads_as(sent: Any, stored: Any) -> bool:
    """Whether a read of ``stored`` could answer ``sent``: equal but for its masks, none of them over a reference."""
    if sent == SECRET_PLACEHOLDER:
        return not is_env_marker(stored)
    if isinstance(sent, Mapping) and isinstance(stored, Mapping):
        return sent.keys() == stored.keys() and all(_reads_as(value, stored[key]) for key, value in sent.items())
    if isinstance(sent, (list, tuple)) and isinstance(stored, (list, tuple)):
        return len(sent) == len(stored) and all(map(_reads_as, sent, stored))
    return sent == stored


__all__ = [
    "ReferencedSecret",
    "SecretPlace",
    "keep_masked_values",
    "mask_all_baked_secrets",
    "put_back_secrets",
    "redact_baked_secrets",
    "resolve_secret_refs",
    "take_out_secrets",
]
