"""The runtime's declarations: an engine-originated turn's origin; the tool bridge as a reach."""

from __future__ import annotations

import inspect

import pytest
from pydantic import ValidationError

from tai42_contract.agent_kinds import EngineOrigin, ToolBridge, ToolReach


def test_an_engine_origin_carries_the_vendor_kind_as_given() -> None:
    assert EngineOrigin(kind="scheduled").model_dump() == {"source": "engine", "kind": "scheduled"}


def test_an_engine_origin_the_engine_has_not_named_carries_a_null_kind() -> None:
    assert EngineOrigin(kind=None).model_dump() == {"source": "engine", "kind": None}


def test_an_engine_origin_kind_is_never_empty() -> None:
    with pytest.raises(ValidationError, match="kind"):
        EngineOrigin(kind="")


def test_the_tool_bridge_offers_the_reach_as_the_reachs_three_forms() -> None:
    assert ToolReach in inspect.getmro(ToolBridge)
