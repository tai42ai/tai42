"""The delete referee registry — the body behind ``app.tools.register_delete_referee``
(register / kinds / duplicate-raise / snapshot / reset)."""

from __future__ import annotations

from types import SimpleNamespace
from typing import Any, cast

import pytest
from tai42_contract.tools import TOOLS_REFEREE_KIND, ReferenceHolder

from tai42_skeleton.app.facets.tools import ToolsFacet
from tai42_skeleton.tools.delete_referees import ToolDeleteRefereeRegistry


async def _empty(_names: frozenset[str]) -> dict[str, list[ReferenceHolder]]:
    return {}


async def _holder(names: frozenset[str]) -> dict[str, list[ReferenceHolder]]:
    return {name: [ReferenceHolder(kind="hook", tag="hooks", name="h", summary="hook 'h'")] for name in names}


def test_registry_collects_and_snapshots() -> None:
    reg = ToolDeleteRefereeRegistry()
    assert reg.of_kind("tools") == []
    reg.register(_empty, "tools")
    reg.register(_holder, "tools")
    assert reg.of_kind("tools") == [_empty, _holder]
    reg.of_kind("tools").clear()  # ``of_kind()`` is a snapshot copy
    assert reg.of_kind("tools") == [_empty, _holder]


def test_registry_answers_the_referees_of_the_asked_kind_alone() -> None:
    reg = ToolDeleteRefereeRegistry()
    reg.register(_empty, "tools")
    reg.register(_holder, "connections")
    assert reg.of_kind("tools") == [_empty]
    assert reg.of_kind("connections") == [_holder]
    assert reg.of_kind("files") == []


def test_one_provider_registers_once_per_kind_it_answers() -> None:
    reg = ToolDeleteRefereeRegistry()
    reg.register(_holder, "tools")
    reg.register(_holder, "connections")
    assert reg.of_kind("tools") == [_holder]
    assert reg.of_kind("connections") == [_holder]
    with pytest.raises(ValueError, match="already registered for the kind 'connections'"):
        reg.register(_holder, "connections")


def test_registry_rejects_duplicate_provider() -> None:
    reg = ToolDeleteRefereeRegistry()
    reg.register(_empty, "tools")
    with pytest.raises(ValueError, match="already registered"):
        reg.register(_empty, "tools")


def test_registry_reset_clears() -> None:
    reg = ToolDeleteRefereeRegistry()
    reg.register(_empty, "tools")
    reg.register(_holder, "connections")
    reg.reset()
    assert reg.of_kind("tools") == []
    assert reg.of_kind("connections") == []


def test_facet_registers_and_reads_the_tools_kind_where_none_is_given() -> None:
    app = SimpleNamespace(_delete_referee_registry=ToolDeleteRefereeRegistry())
    tools = ToolsFacet(cast(Any, app))
    tools.register_delete_referee(_empty)
    tools.register_delete_referee(_holder, "connections")
    assert TOOLS_REFEREE_KIND == "tools"
    assert tools.delete_referees() == tools.delete_referees("tools") == [_empty]
    assert tools.delete_referees("connections") == [_holder]
