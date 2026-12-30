"""The tool names a preset over an extension branch composes: held for its sharees, and held against a delete."""

from __future__ import annotations

from collections.abc import Awaitable, Callable
from typing import Any

import pytest
from tai42_contract.presets import PRESET_KIND
from tai42_contract.sessions import AGENT_TEMPLATE_KIND

from tai42_skeleton.app import instance
from tai42_skeleton.manifest import Manifest
from tai42_skeleton.operations import BadRequestError, ConflictError
from tai42_skeleton.operations import presets as preset_ops
from tai42_skeleton.operations.presets.ownership import preset_in_flight
from tai42_skeleton.operations.reference_graph import StoredPresets, kwargs_references
from tai42_skeleton.sessions.template_reach import template_holding
from tai42_skeleton.tools.binding.errors import UnreachedToolError
from tai42_skeleton.tools.dispatch_gate import tools_in_reach
from tai42_skeleton.tools.stage_frames import record_frame

from ..._coroutine_running import run_within
from ..._fakes.caller_identity import bound_caller_identity
from .conftest import _MANIFEST, _create, _preset
from .test_held_tool_names import _agent

pytestmark = pytest.mark.usefixtures("versioning_pg", "ownership_gate_on", "door_context")

_COMBOS = {"echo": [["andthen", "exta"]], "plan_tool": [["exta", "andthen"], ["jqpass"]]}
_REFS = {"plan": {"refs": ["weather"]}}


def _in_app(body: Callable[[], Awaitable[None]]) -> None:
    tools = [{**row, "extensions": _COMBOS} for row in _MANIFEST["tools"]]
    run_within(instance.app.app_context(Manifest.model_validate({**_MANIFEST, "tools": tools})), body)


async def _composed(target: str, kwargs: dict[str, Any]) -> list[tuple[str, str | None]]:
    refs = await kwargs_references(target, kwargs, "fixed_kwargs", body_root=True)
    return [(ref.name, ref.site) for ref in refs if ref.registry == "tool"]


def test_a_branch_composes_the_names_its_layers_read() -> None:
    async def body() -> None:
        assert await _composed("plan_tool_exta", _REFS) == await _composed("plan_tool", _REFS) == [("weather", None)]
        first, then = ("echo", "first"), ("weather", "then")
        assert await _composed("echo_andthen", {"then": "weather"}) == [first, then]
        assert await _composed("echo_andthen_exta", {"then": "weather"}) == [first, then]
        assert await _composed("plan_tool_exta_andthen", {**_REFS, "then": "echo"}) == [
            ("plan_tool_exta", "first"),
            ("weather", "first > tool_kwargs"),
            ("echo", "then"),
        ]
        # A layer of its own schema that declares nothing composes nothing.
        assert await _composed("plan_tool_jqpass", _REFS) == []

    _in_app(body)


def test_a_presets_branch_composes_what_its_base_reads_through_a_rebind_too() -> None:
    async def body() -> None:
        with bound_caller_identity("alice"):
            await _create("planner", "plan_tool", extensions=[["exta"]])
            await _create("sender", "echo", extensions=[["exta"]])
        assert await _composed("planner_exta", _REFS) == [("weather", None)]
        assert await _composed("sender_exta", _REFS) == []
        await instance.app.preset_manager.reload("planner")
        assert await _composed("planner_exta", _REFS) == [("weather", None)]
        with bound_caller_identity("alice"):
            await preset_ops.delete_preset(name="planner")
        assert instance.app.tools.tool_refs_extractor("planner_exta") is None

    _in_app(body)


async def _shared_pair() -> None:
    """Alice's private ``second``, and her ``pair`` running it after ``echo``, shared with bob."""
    await _preset("alice", "second")
    with bound_caller_identity("alice"):
        await _create("pair", "echo_andthen", fixed_kwargs={"then": "second"})
        await preset_ops.share_preset("pair", ["bob"])


def test_a_shared_preset_over_a_branch_runs_its_owner_s_private_second_tool_for_a_sharee() -> None:
    async def body() -> None:
        await _shared_pair()
        held = await preset_in_flight("pair")
        assert held is not None
        assert held.tools == {"echo", "echo_andthen", "second"}
        with bound_caller_identity("bob"):
            assert await instance.app.tools.run_tool("pair", {"text": "hi"}) == "hi, second"
            with record_frame(PRESET_KIND, "pair"):
                assert await tools_in_reach(instance.app, ["second"]) == {"second"}
            with pytest.raises(UnreachedToolError, match=r"^unknown tool: second$"):
                await instance.app.tools.run_tool("second", {})

    _in_app(body)


def test_a_shared_agent_s_stacked_branch_runs_for_a_sharee_through_every_layer_it_calls_by_name() -> None:
    async def body() -> None:
        await _preset("alice", "second")
        with bound_caller_identity("alice"):
            await _create("mine", "echo", extensions=[["exta", "andthen", "extb", "shaped"], ["extb"]])
        template = await _agent("alice", "helper", ["mine_exta_andthen_extb", "second"])
        # The layers beneath the one listed, and neither the one over it nor another stack's.
        layers = {"mine", "mine_exta", "mine_exta_andthen", "mine_exta_andthen_extb"}
        assert (await template_holding(template)).tools == {*layers, "second"}
        given = {"text": "hi", "then": "second"}
        with bound_caller_identity("bob"):
            with record_frame(AGENT_TEMPLATE_KIND, "helper"):
                assert await instance.app.tools.run_tool("mine_exta_andthen_extb", given) == "hi|a, second|b"
            with pytest.raises(UnreachedToolError, match=r"^unknown tool: mine_exta$"):
                await instance.app.tools.run_tool("mine_exta", {"text": "hi"})

    _in_app(body)


def test_a_preset_over_a_branch_holds_its_second_tool_against_a_delete() -> None:
    async def body() -> None:
        await _shared_pair()
        assert await (await StoredPresets.read()).compositions_of("second") == {"pair": ["second"]}
        with bound_caller_identity("alice"):
            with pytest.raises(ConflictError, match="preset 'pair' composes 'second'"):
                await preset_ops.delete_preset(name="second")
            await preset_ops.delete_preset(name="pair")
            await preset_ops.delete_preset(name="second")

    _in_app(body)


def test_a_preset_over_a_branch_naming_a_tool_nothing_serves_is_refused() -> None:
    async def body() -> None:
        with (
            bound_caller_identity("alice"),
            pytest.raises(BadRequestError, match=r"^composed tool 'gone' at then is not a registered tool$"),
        ):
            await _create("pair", "echo_andthen", fixed_kwargs={"then": "gone"})

    _in_app(body)
