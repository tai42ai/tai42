"""The runtime's models: an engine-originated turn's origin."""

from __future__ import annotations

import pytest
from pydantic import ValidationError

from tai42_contract.agent_kinds import EngineOrigin


def test_an_engine_origin_carries_the_vendor_kind_as_given() -> None:
    assert EngineOrigin(kind="scheduled").model_dump() == {"source": "engine", "kind": "scheduled"}


def test_an_engine_origin_the_engine_has_not_named_carries_a_null_kind() -> None:
    assert EngineOrigin(kind=None).model_dump() == {"source": "engine", "kind": None}


def test_an_engine_origin_kind_is_never_empty() -> None:
    with pytest.raises(ValidationError, match="kind"):
        EngineOrigin(kind="")
