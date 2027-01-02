"""The toolbox's batch, chain and output-schema branches of a private tool, held by what is shared with a sharee."""

from __future__ import annotations

from collections.abc import Awaitable, Callable
from typing import Any

import pytest
from tai42_contract.sessions import AGENT_TEMPLATE_KIND

from tai42_skeleton.app import instance
from tai42_skeleton.manifest import Manifest
from tai42_skeleton.operations.errors import BadRequestError, ConflictError
from tai42_skeleton.operations.presets.delete import delete_preset
from tai42_skeleton.operations.presets.ownership import preset_in_flight, share_preset
from tai42_skeleton.tools.binding.errors import UnreachedToolError
from tai42_skeleton.tools.stage_frames import record_frame

from ..._coroutine_running import run_within
from ..._fakes.caller_identity import bound_caller_identity
from .conftest import _MANIFEST, _create, _preset
from .test_held_tool_names import _agent

pytestmark = pytest.mark.usefixtures("versioning_pg", "ownership_gate_on", "door_context")

_TOOLBOX = [f"tai42_toolbox.extensions.{name}" for name in ("batch", "chain", "output_schema")]
_SHAPED = {"name": "output_schema", "config": {"schema": {"type": "string"}}}
_ITEMS = {"params": [{"text": "a"}, {"text": "b"}]}


def _in_app(body: Callable[[], Awaitable[None]]) -> None:
    manifest = {
        **_MANIFEST,
        "extensions_modules": [*_MANIFEST["extensions_modules"], *_TOOLBOX],
        "tools": [{**row, "extensions": {"echo": [["chain", _SHAPED]]}} for row in _MANIFEST["tools"]],
        "api_tools": {"include": ["model_call"], "extensions": {"model_call": [[_SHAPED]]}},
    }
    run_within(instance.app.app_context(Manifest.model_validate(manifest)), body)


async def _run(name: str, arguments: dict[str, Any]) -> Any:
    return await instance.app.tools.run_tool(name, arguments)


async def _mine() -> None:
    """Alice's private ``mine``, wrapped and then batched."""
    with bound_caller_identity("alice"):
        await _create("mine", "echo", extensions=[["exta", "batch"]])


async def _shared(name: str, base_tool: str, fixed_kwargs: dict[str, Any]) -> None:
    """Alice's preset ``name``, shared with bob."""
    with bound_caller_identity("alice"):
        await _create(name, base_tool, fixed_kwargs=fixed_kwargs)
        await share_preset(name, ["bob"])


def _next(tool: str, arguments: str) -> dict[str, Any]:
    return {"jq_expression": {"content": arguments}, "next_tool_name": tool}


@pytest.mark.parametrize("principal", ["alice", "bob"])
def test_a_shared_agent_s_batched_wrapped_tool_runs_for_whoever_it_is_shared_with(principal: str) -> None:
    async def body() -> None:
        await _mine()
        await _agent("alice", "helper", ["mine_exta_batch"])
        with bound_caller_identity(principal), record_frame(AGENT_TEMPLATE_KIND, "helper"):
            assert await _run("mine_exta_batch", _ITEMS) == ["a|a", "b|a"]

    _in_app(body)


def test_a_shared_chain_s_batched_next_tool_runs_for_a_sharee_who_may_not_type_its_layers() -> None:
    async def body() -> None:
        await _mine()
        await _shared("chained", "echo_chain", _next("mine_exta_batch", "{params: [{text: .}, {text: .}]}"))
        with bound_caller_identity("bob"):
            assert await _run("chained", {"text": "a"}) == ["a|a", "a|a"]
            for name, arguments in (("mine_exta", {"text": "a"}), ("mine_exta_batch", _ITEMS)):
                with pytest.raises(UnreachedToolError, match=rf"^unknown tool: {name}$"):
                    await _run(name, arguments)

    _in_app(body)


def test_a_preset_over_a_tool_with_a_fixed_output_shape_holds_the_tools_its_arguments_name() -> None:
    async def body() -> None:
        await _preset("alice", "second")
        await _shared("asks", "model_call_output_schema", {"tools": ["second"]})
        held = await preset_in_flight("asks")
        assert held is not None
        assert held.tools == {"model_call", "model_call_output_schema", "second"}
        with bound_caller_identity("alice"):
            with pytest.raises(ConflictError, match="preset 'asks' composes 'second'"):
                await delete_preset(name="second")
            with pytest.raises(BadRequestError, match=r"^composed tool 'gone' at .* is not a registered tool$"):
                await _create("lost", "model_call_output_schema", fixed_kwargs={"tools": ["gone"]})

    _in_app(body)


def test_a_shared_chain_with_a_fixed_output_shape_runs_its_owner_s_private_next_tool_for_a_sharee() -> None:
    async def body() -> None:
        await _preset("alice", "second")
        await _shared("shaped", "echo_chain_output_schema", _next("second", "{}"))
        with bound_caller_identity("bob"):
            assert await _run("shaped", {"text": "a"}) == "second"

    _in_app(body)
