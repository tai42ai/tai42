"""Tests for the door declaration's shape and its literals."""

from __future__ import annotations

from typing import Any, get_args

import pytest
from pydantic import ValidationError

from tai42_contract.doors import DoorDeclaration, DoorIdentity, DoorRunKind, DoorThread


def _declaration(**overrides: Any) -> dict[str, Any]:
    base: dict[str, Any] = {
        "name": "api:presets",
        "identity": "caller",
        "thread": "one-shot",
        "may_start": ["tool-run"],
        "studio_page": None,
        "owner": "tai42_skeleton.routers.presets",
    }
    base.update(overrides)
    return base


def test_the_literals_are_the_declared_vocabulary():
    assert get_args(DoorIdentity) == ("caller", "record", "continuation", "platform", "public")
    assert get_args(DoorThread) == ("session", "one-shot", "none")
    assert get_args(DoorRunKind) == ("model-call", "tool-run", "tool-submit")


def test_a_declaration_round_trips_and_is_frozen():
    declaration = DoorDeclaration.model_validate(_declaration())
    assert declaration.may_start == ("tool-run",)
    assert declaration.model_dump(mode="json")["may_start"] == ["tool-run"]
    with pytest.raises(ValidationError):
        declaration.name = "other"  # type: ignore[misc]


def test_equality_is_the_fields():
    assert DoorDeclaration.model_validate(_declaration()) == DoorDeclaration.model_validate(_declaration())
    assert DoorDeclaration.model_validate(_declaration()) != DoorDeclaration.model_validate(
        _declaration(studio_page="presets")
    )


@pytest.mark.parametrize(
    "overrides",
    [
        {"name": ""},
        {"name": "api: presets"},
        {"identity": "operator"},
        {"thread": "forever"},
        {"may_start": ["session-turn"]},
        {"may_start": ["tool-run", "tool-run"]},
        {"owner": ""},
        {"extra": 1},
    ],
)
def test_a_malformed_declaration_is_refused(overrides: dict[str, Any]):
    with pytest.raises(ValidationError):
        DoorDeclaration.model_validate(_declaration(**overrides))


def test_may_start_defaults_empty():
    declaration = DoorDeclaration(
        name="health", identity="public", thread="none", owner="tai42_skeleton.routers.health"
    )
    assert declaration.may_start == ()
    assert declaration.studio_page is None
