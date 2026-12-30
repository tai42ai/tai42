"""The one check that keeps a secret out of plain text in a stored document whose values may be ``!ENV`` markers.

A document's reader is served its RESOLVED view (``!ENV`` markers materialized), so the natural
round-trip — read it, edit it, post it back — carries the values its markers stand for.
:func:`seal_resolved_secrets` walks the outgoing document against the stored one: what nobody
changed keeps its marker in its own place, or gets it back there, and what was changed is refused
where it would store in plain text what a marker or a variable marked secret holds.

A list's element has no key to be known by, so it is paired with the stored element it stands for:
the same one, the one of the same identity, an unchanged one, or the one at its place.
"""

from __future__ import annotations

import math
from collections.abc import Callable, Iterable, Iterator, Mapping
from dataclasses import dataclass, field
from typing import Any, Final

from tai42_kit.utils.data.env_markers import is_env_marker, scan_env_marker_refs

from tai42_skeleton.settings.env_secret_marks import SECRET_MARKS_ENV_VAR, parse_secret_marks

#: The keys a list's element is known by, the first one two elements share deciding.
_IDENTITY_KEYS: Final = ("title", "name", "module", "id")


class ResolvedSecretError(ValueError):
    """A write would store in plain text what an ``!ENV`` marker or a variable marked secret holds.

    A ``ValueError``, so an operation's ``except ValueError`` answers it as a 400: the document
    posted is at fault. The message names the place and the variables, never a value.
    """


@dataclass(frozen=True)
class MarkedDocument:
    """A stored document in its two views: its ``!ENV`` markers kept as strings, and resolved."""

    preserved: Any
    expanded: Any


@dataclass(frozen=True)
class _Changed:
    """A value the write changed: its place, and the variables its own marker placed inside a longer text."""

    place: str
    value: Any
    own: Mapping[str, str]


@dataclass(frozen=True)
class _Secrets:
    """What no changed value may hold, each beside the variables that hold it.

    ``texts`` are the whole texts markers resolve to; ``values`` those of the variables marked
    secret, held by any text they stand in; ``numbers`` those of them that are numbers.
    """

    texts: dict[str, str] = field(default_factory=dict)
    values: dict[str, str] = field(default_factory=dict)
    numbers: dict[int | float, str] = field(default_factory=dict)

    def held_by(self, leaf: Any, own: Mapping[str, str]) -> str | None:
        """The variables whose secret ``leaf`` holds in plain text, or ``None``; a marker's own text holds none."""
        if isinstance(leaf, str):
            if is_env_marker(leaf):
                return None
            if leaf in self.texts:
                return self.texts[leaf]
            for value, variable in (*own.items(), *self.values.items()):
                if value in leaf:
                    return variable
        number = _number(leaf)
        return None if number is None else self.numbers.get(number)


def seal_resolved_secrets(
    document: dict[str, Any],
    stored: MarkedDocument,
    env: Mapping[str, str],
    *,
    beside: Iterable[MarkedDocument] = (),
) -> None:
    """Put back in ``document`` the markers of what nobody changed, then refuse a secret in what was changed.

    ``document`` is about to replace ``stored`` and is edited in place. ``env`` is the env
    ``stored`` was resolved against. ``beside`` are the other stored documents whose markers' texts
    ``document`` may not hold either.

    A value equal to the stored one, or to what its marker resolves to, is unchanged: it keeps or
    gets back its marker and is not searched. A changed value raises :class:`ResolvedSecretError`
    where it is, or holds:

    * a whole text equal to the text a marker resolves to;
    * the value of a variable its own marker placed inside a longer text;
    * the value of a variable marked secret, anywhere in a text;
    * the number of a variable marked secret, as a number or as its digits.
    """
    changed: list[_Changed] = []
    _restore_markers(document, stored.preserved, stored.expanded, env, changed, place="")
    if not changed:
        return
    secrets = _secrets([stored, *beside], env)
    for change in changed:
        for place, leaf in _leaves(change.value, change.place):
            variables = secrets.held_by(leaf, change.own)
            if variables is not None:
                raise ResolvedSecretError(
                    f"{place} would store in plain text the value of {variables}; "
                    "write the variable there as an !ENV marker"
                )


def _restore_markers(
    incoming: Any, preserved: Any, expanded: Any, env: Mapping[str, str], changed: list[_Changed], *, place: str
) -> Any:
    """``incoming`` with the marker of every value nobody changed in its place; each changed value joins ``changed``."""
    if isinstance(incoming, dict) and isinstance(preserved, dict):
        for key in list(incoming):
            child = f"{place}.{key}" if place else str(key)
            if key in preserved:
                incoming[key] = _restore_markers(
                    incoming[key], preserved[key], _resolved(expanded, key, preserved), env, changed, place=child
                )
            else:
                changed.append(_Changed(child, incoming[key], {}))
        return incoming
    if isinstance(incoming, list) and isinstance(preserved, list):
        pairs = _paired_elements(incoming, preserved, expanded)
        gone = [index for index in range(len(preserved)) if index not in pairs.values()]
        for index, element in enumerate(incoming):
            child = f"{place}[{index}]"
            if index in pairs:
                at = pairs[index]
                incoming[index] = _restore_markers(element, preserved[at], expanded[at], env, changed, place=child)
            else:
                # Which element that is gone it came from is not known, so each one's variables are its own.
                own = {k: v for at in gone for k, v in _placed_values(preserved[at], expanded[at], env).items()}
                changed.append(_Changed(child, element, own))
        return incoming
    if _unchanged(incoming, preserved, expanded):
        return preserved
    changed.append(_Changed(place, incoming, _placed_values(preserved, expanded, env)))
    return incoming


def _paired_elements(incoming: list[Any], preserved: list[Any], expanded: list[Any]) -> dict[int, int]:
    """The index in the stored list of each ``incoming`` element that stands for a stored one, by its own index."""
    pairs: dict[int, int] = {}
    free = dict.fromkeys(range(len(preserved)))

    def pair(stands_for: Callable[[int], Iterable[int]]) -> None:
        for index in range(len(incoming)):
            if index not in pairs and (at := next(iter(stands_for(index)), None)) is not None:
                pairs[index] = at
                del free[at]

    def nearest(index: int) -> list[int]:
        return [index, *free] if index in free else list(free)

    def identified(index: int) -> list[int]:
        alike = [at for at in free if _same_identity(incoming[index], preserved[at], expanded[at])]
        return alike if len(alike) == 1 else []

    def at_its_place(index: int) -> list[int]:
        kind = next((kind for kind in (dict, list) if isinstance(incoming[index], kind)), None)
        if index not in free or kind is None or not isinstance(preserved[index], kind):
            return []
        return [] if _same_identity(incoming[index], preserved[index], expanded[index]) is False else [index]

    pair(lambda index: (at for at in nearest(index) if _same(incoming[index], preserved[at])))
    pair(identified)
    pair(lambda index: (at for at in nearest(index) if _unchanged(incoming[index], preserved[at], expanded[at])))
    pair(at_its_place)
    return pairs


def _resolved(expanded: Any, key: Any, preserved: Any) -> Any:
    """The resolved value under ``key``, the stored one where the resolved view reads the key as another scalar.

    The two views are read by two YAML versions: ``on`` is a text to one and a yes to the other.
    """
    return expanded.get(key, preserved[key])


def _same_identity(element: Any, preserved: Any, expanded: Any) -> bool | None:
    """Whether two elements are known by one identity; ``None`` where they share no key to be known by."""
    if not (isinstance(element, dict) and isinstance(preserved, dict)):
        return None
    key = next((key for key in _IDENTITY_KEYS if key in element and key in preserved), None)
    return None if key is None else _unchanged(element[key], preserved[key], expanded[key])


def _same(one: Any, other: Any) -> bool:
    """Deep equality in which ``True`` is not ``1``."""
    if isinstance(one, dict) and isinstance(other, dict):
        return one.keys() == other.keys() and all(_same(value, other[key]) for key, value in one.items())
    if isinstance(one, list) and isinstance(other, list):
        return len(one) == len(other) and all(map(_same, one, other))
    return isinstance(one, bool) == isinstance(other, bool) and one == other


def _unchanged(incoming: Any, preserved: Any, expanded: Any) -> bool:
    """Whether every value of ``incoming`` is the stored one, its marker kept or resolved."""
    if isinstance(incoming, dict) and isinstance(preserved, dict):
        return incoming.keys() == preserved.keys() and all(
            _unchanged(value, preserved[key], _resolved(expanded, key, preserved)) for key, value in incoming.items()
        )
    if isinstance(incoming, list) and isinstance(preserved, list):
        return len(incoming) == len(preserved) and all(map(_unchanged, incoming, preserved, expanded))
    return _same(incoming, preserved) or _same(incoming, expanded)


def _markers(preserved: Any, expanded: Any) -> Iterator[tuple[str, Any]]:
    """Every marker of a document that names a variable, beside what it resolves to."""
    if isinstance(preserved, dict):
        for key, value in preserved.items():
            yield from _markers(value, _resolved(expanded, key, preserved))
    elif isinstance(preserved, list):
        for value, resolved in zip(preserved, expanded, strict=True):
            yield from _markers(value, resolved)
    elif is_env_marker(preserved) and scan_env_marker_refs(preserved):
        yield preserved, expanded


def _placed_values(preserved: Any, expanded: Any, env: Mapping[str, str]) -> dict[str, str]:
    """The value of each variable a marker of ``preserved`` places inside a longer text, beside its name."""
    return {
        value: ref.var
        for marker, resolved in _markers(preserved, expanded)
        if isinstance(resolved, str)
        for ref in scan_env_marker_refs(marker)
        if (value := env.get(ref.var)) and value != resolved
    }


def _secrets(documents: Iterable[MarkedDocument], env: Mapping[str, str]) -> _Secrets:
    secrets = _Secrets()
    for document in documents:
        for marker, resolved in _markers(document.preserved, document.expanded):
            if isinstance(resolved, str) and resolved:
                secrets.texts[resolved] = ", ".join(ref.var for ref in scan_env_marker_refs(marker))
    for variable in parse_secret_marks(env.get(SECRET_MARKS_ENV_VAR)):
        value = env.get(variable)
        if not value:
            continue
        secrets.values[value] = variable
        number = _number(value)
        if number is not None:
            secrets.numbers[number] = variable
    return secrets


def _number(leaf: Any) -> int | float | None:
    """The number ``leaf`` is, or whose digits it is; ``None`` for every other value, a yes or no among them."""
    if isinstance(leaf, bool) or not isinstance(leaf, (int, float, str)):
        return None
    if not isinstance(leaf, str):
        return leaf
    for read in (int, float):
        try:
            number = read(leaf)
        except ValueError:
            continue
        return number if math.isfinite(number) else None
    return None


def _leaves(node: Any, place: str) -> Iterator[tuple[str, Any]]:
    """Every scalar of ``node`` with its place."""
    if isinstance(node, dict):
        for key, value in node.items():
            yield from _leaves(value, f"{place}.{key}" if place else str(key))
    elif isinstance(node, list):
        for index, value in enumerate(node):
            yield from _leaves(value, f"{place}[{index}]")
    else:
        yield place, node
