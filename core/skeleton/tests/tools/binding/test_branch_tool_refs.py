"""What reads the tool names of a branch, by the kind of its outermost layer."""

from __future__ import annotations

from typing import Any

import pytest
from tai42_contract.extensions import ExtensionKind
from tai42_contract.tools import ComposedToolRef

from tai42_skeleton.tools.binding.branch_tool_refs import layer_tool_refs


def _factory(func: Any, name: str, description: str) -> Any:
    return func


class _Reserving:
    """A factory that keeps the parameter ``after`` for itself."""

    reserved_params = frozenset({"after"})

    def __call__(self, func: Any, name: str, description: str) -> Any:
        return func


_reserving = _Reserving()


def _values(kwargs: dict[str, Any]) -> list[ComposedToolRef]:
    """Every value of the blob, as a name."""
    return [ComposedToolRef(name=value) for value in kwargs.values()]


def _after(extended_tool: str, kwargs: dict[str, Any]) -> list[ComposedToolRef]:
    return [ComposedToolRef(name=f"{extended_tool}:{kwargs['after']}")]


_BLOB = {"tool": "a", "after": "b"}


@pytest.mark.parametrize(
    ("kind", "factory", "declared", "names"),
    [
        (ExtensionKind.WRAPPER, _factory, None, ["a", "b"]),
        (ExtensionKind.WRAPPER, _reserving, None, ["a"]),
        (ExtensionKind.WRAPPER, _reserving, _after, ["base:b", "a"]),
        (ExtensionKind.BACKEND, _factory, None, ["a", "b"]),
        (ExtensionKind.BACKEND, _factory, _after, ["base:b", "a", "b"]),
        (ExtensionKind.TRANSFORMER, _reserving, _after, ["base:b"]),
    ],
)
def test_a_layer_reads_its_own_names_and_hands_the_rest_beneath(kind, factory, declared, names) -> None:
    extractor = layer_tool_refs(kind, factory, declared, "base", _values)
    assert extractor is not None
    assert [ref.name for ref in extractor(_BLOB)] == names
    assert _BLOB == {"tool": "a", "after": "b"}


@pytest.mark.parametrize("kind", list(ExtensionKind))
def test_a_layer_over_a_tool_that_reads_none_reads_its_own_alone(kind: ExtensionKind) -> None:
    assert layer_tool_refs(kind, _reserving, None, "base", None) is None
    extractor = layer_tool_refs(kind, _reserving, _after, "base", None)
    assert extractor is not None
    assert [ref.name for ref in extractor(_BLOB)] == ["base:b"]


def test_a_layer_of_its_own_schema_that_declares_none_reads_none() -> None:
    assert layer_tool_refs(ExtensionKind.TRANSFORMER, _factory, None, "base", _values) is None
