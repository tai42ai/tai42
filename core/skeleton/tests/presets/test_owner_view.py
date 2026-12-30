"""Whose the texts of a preset's body are when it is saved or bound."""

from __future__ import annotations

from collections.abc import Iterator
from types import SimpleNamespace
from typing import Any

import pytest
from tai42_contract.app import tai42_app
from tai42_contract.template import TemplatedText
from tai42_kit.presets.testing import StoredPresets

from tai42_skeleton.app import instance
from tai42_skeleton.presets import owner_view
from tai42_skeleton.presets.manager import branch_input_schema_error
from tai42_skeleton.presets.owner_view import texts_owner

from .._fakes.caller_identity import bound_caller_identity
from .._fakes.gated_stored_files import stage_gated_stored_files, stage_stored_file
from .._fakes.ownership_check import set_ownership_gate


@pytest.fixture
def presets(monkeypatch: pytest.MonkeyPatch) -> Iterator[StoredPresets]:
    """The presets that stand, access control on."""
    monkeypatch.setattr(owner_view, "component_store_configured", lambda _component: True)
    set_ownership_gate(monkeypatch, enable=True)
    stored = StoredPresets()
    app: Any = SimpleNamespace(presets=stored)
    with tai42_app.bound(app):
        yield stored


async def test_a_standing_preset_s_texts_are_its_owner_s_whoever_acts_read_once(presets: StoredPresets) -> None:
    presets.put("p", owner="alice")
    owner = texts_owner("p")
    with bound_caller_identity("root", is_admin=True):
        assert await owner() == "alice"
        presets.put("p", owner="bob")
        assert await owner() == "alice"
        assert await texts_owner("p")() == "bob"


async def test_a_preset_not_stored_yet_is_its_creator_s(presets: StoredPresets) -> None:
    with bound_caller_identity("key-1", owner="carol"):
        assert await texts_owner("p")() == "carol"
    assert await texts_owner("p")() == "deployment"


async def test_a_deployment_with_no_store_asks_none(presets: StoredPresets, monkeypatch: pytest.MonkeyPatch) -> None:
    presets.put("p", owner="alice")
    monkeypatch.setattr(owner_view, "component_store_configured", lambda _component: False)
    assert await texts_owner("p")() == "deployment"


async def test_the_schema_a_preset_s_branches_present_is_read_as_its_texts_owner(
    presets: StoredPresets, monkeypatch: pytest.MonkeyPatch
) -> None:
    files = stage_gated_stored_files(monkeypatch)
    schema = '{"type": "object", "properties": {"q": {"type": "string"}}, "additionalProperties": false}'
    stage_stored_file(files, "a/in.json", schema, owner="alice")
    presets.put("hers", owner="alice")
    presets.put("his", owner="bob")
    branches = [["exta"]]
    app: Any = SimpleNamespace(presets=presets, storage=instance.app.storage)

    with tai42_app.bound(app), bound_caller_identity("bob"):
        assert await branch_input_schema_error("hers", branches, TemplatedText(id="a/in.json")) is None
    with tai42_app.bound(app), bound_caller_identity("alice"):
        refusal = await branch_input_schema_error("his", branches, TemplatedText(id="a/in.json"))
    assert refusal is not None
    assert "'a/in.json' not found" in refusal
