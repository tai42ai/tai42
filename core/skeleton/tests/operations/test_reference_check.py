"""The write-time reference check: every name a write stores is looked up by that name, in the writer's own reach."""

from __future__ import annotations

from typing import Any

import pytest
from tai42_contract.ownership import EVERYONE
from tai42_contract.presets import PRESET_KIND
from tai42_contract.sessions import AgentTemplateBody, AgentTemplateOwnership

from tai42_skeleton.app import instance
from tai42_skeleton.operations import presets as preset_ops
from tai42_skeleton.operations.errors import BadRequestError
from tai42_skeleton.operations.reference_check import (
    RegistryReference,
    assert_references_resolve,
    reference_fault_lines,
)
from tai42_skeleton.ownership import check as check_module
from tai42_skeleton.sessions.template_store import agent_template_store
from tai42_skeleton.tools.binding.facet import ToolBinding
from tai42_skeleton.tools.stage_frames import record_frame

from .._fakes.caller_identity import bound_caller_identity
from .._fakes.live_principals import every_owner_live
from .._fakes.ownership_check import set_ownership_gate
from .presets.conftest import _create, _manifest


@pytest.fixture
def no_full_listing(monkeypatch: pytest.MonkeyPatch) -> None:
    async def _listed(self: ToolBinding) -> dict:
        raise AssertionError("the reference check listed every tool to check a name")

    monkeypatch.setattr(ToolBinding, "get_tools", _listed)


async def test_a_registered_tool_resolves_by_its_name(no_full_listing: None) -> None:
    async with instance.app.app_context(_manifest()):
        await assert_references_resolve([RegistryReference("base tool", "weather"), RegistryReference("tool", "echo")])


async def test_an_unregistered_tool_is_refused_by_its_name(no_full_listing: None) -> None:
    async with instance.app.app_context(_manifest()):
        with pytest.raises(BadRequestError) as caught:
            await assert_references_resolve(
                [
                    RegistryReference("base tool", "weather"),
                    RegistryReference("hook tool", "absent_tool", site="hooks[0]"),
                    RegistryReference("route tool", "absent_tool"),
                ]
            )
    assert str(caught.value) == (
        "hook tool 'absent_tool' at hooks[0] is not a registered tool\n"
        "route tool 'absent_tool' is not a registered tool"
    )


@pytest.fixture
def owned_records(monkeypatch: pytest.MonkeyPatch, versioning_pg: object) -> None:
    """Access control on over an empty store; every role reads every feature."""

    async def _readable(tags: Any) -> frozenset[str]:
        return frozenset(tags)

    set_ownership_gate(monkeypatch, enable=True)
    monkeypatch.setattr(check_module, "readable_feature_tags", _readable)
    every_owner_live(monkeypatch)


async def _unresolved(registry: Any, *names: str) -> list[str]:
    """The names among ``names`` a write by the acting principal may not store."""
    lines = await reference_fault_lines([RegistryReference("held", name, registry) for name in names])
    refused = [name for name in names if f"held {name!r} is not a registered {registry}" in lines]
    assert len(refused) == len(lines)
    return refused


@pytest.mark.usefixtures("owned_records")
async def test_a_preset_out_of_the_writer_s_reach_is_refused_as_a_tool_that_does_not_exist() -> None:
    async with instance.app.app_context(_manifest()):
        with bound_caller_identity("alice"):
            await _create("private", "echo", extensions=[["exta"]])
            await _create("shared", "echo", extensions=[["exta"]])
            await preset_ops.share_preset("shared", ["bob"])
        names = ("echo", "private", "private_exta", "shared", "shared_exta", "ghost")
        with bound_caller_identity("alice"):
            assert await _unresolved("tool", *names) == ["ghost"]
        with bound_caller_identity("bob"):
            assert await _unresolved("tool", *names) == ["private", "private_exta", "ghost"]
        assert await _unresolved("tool", *names) == ["ghost"]


@pytest.mark.usefixtures("owned_records")
async def test_a_write_under_a_shared_preset_s_run_names_nothing_the_preset_alone_reaches() -> None:
    async with instance.app.app_context(_manifest()):
        with bound_caller_identity("alice"):
            await _create("inner", "echo")
            await _create("outer", "plan_tool", fixed_kwargs={"plan": {"refs": ["inner"]}})
            await preset_ops.share_preset("outer", ["bob"])
        with bound_caller_identity("bob"), record_frame(PRESET_KIND, "outer"):
            assert await _unresolved("tool", "inner", "outer") == ["inner"]


@pytest.mark.usefixtures("owned_records")
async def test_a_preset_composing_one_out_of_its_writer_s_reach_is_not_stored() -> None:
    async with instance.app.app_context(_manifest()):
        with bound_caller_identity("alice"):
            await _create("inner", "echo")
        with (
            bound_caller_identity("bob"),
            pytest.raises(BadRequestError, match=r"^composed tool 'inner'.* is not a registered tool$"),
        ):
            await _create("mine", "plan_tool", fixed_kwargs={"plan": {"refs": ["inner"]}})
        assert [record.name for record in await instance.app.presets.store.list_presets()] == ["inner"]


@pytest.mark.usefixtures("owned_records")
async def test_an_agent_out_of_the_writer_s_reach_is_refused_as_one_that_does_not_exist() -> None:
    async with instance.app.app_context(_manifest()):
        body = AgentTemplateBody(kind="neutral", instructions="be brief")
        await agent_template_store().create("private", body, AgentTemplateOwnership(owner="alice"))
        await agent_template_store().create(
            "shared", body, AgentTemplateOwnership(owner="alice", visibility="shared", shared_with=EVERYONE)
        )
        names = ("private", "shared", "ghost")
        with bound_caller_identity("alice"):
            assert await _unresolved("agent", *names) == ["ghost"]
        with bound_caller_identity("bob"):
            assert await _unresolved("agent", *names) == ["private", "ghost"]
        assert await _unresolved("agent", *names) == ["ghost"]
