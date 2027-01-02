"""A tool name a record in flight holds is used with that record's owner's right, a name none holds with the caller's.

Asked at both doors, the dispatch gate and the listing: a shared preset and a shared agent work for a sharee as
for their owner, a name typed under them is the caller's own, and a chain of them is read link by link.
"""

from __future__ import annotations

from collections.abc import Awaitable, Callable
from typing import Any

import pytest
from tai42_contract.app import tai42_app
from tai42_contract.ownership import RecordOutOfReachError
from tai42_contract.presets import PRESET_KIND, PresetOwnership, PresetSpec
from tai42_contract.retry import RetryLevel
from tai42_contract.sessions import (
    AGENT_TEMPLATE_KIND,
    AgentTemplate,
    AgentTemplateBody,
    AgentTemplateOwnership,
    StoredFolder,
)
from tai42_contract.states import StateContext
from tai42_contract.tools import ComposedToolRef
from tai42_kit.utils.state_context import state_context

from tai42_skeleton.app import instance
from tai42_skeleton.hooks.managers.base_hooks_manager import HOOK_DOOR
from tai42_skeleton.operations import schedules as schedules_ops
from tai42_skeleton.operations import tools as tools_ops
from tai42_skeleton.operations.model_call import prepare
from tai42_skeleton.operations.model_call.tools import model_tools
from tai42_skeleton.operations.presets.ownership import share_preset, unshare_preset
from tai42_skeleton.presets.store import PresetStoreView
from tai42_skeleton.sessions.template_reach import reached_build_sources
from tai42_skeleton.sessions.template_store import agent_template_store
from tai42_skeleton.sessions.tool_reach import deleted_tools, template_tool_reach
from tai42_skeleton.tools import held_names
from tai42_skeleton.tools.binding.errors import UnreachedToolError
from tai42_skeleton.tools.dispatch_gate import own_view, tools_in_reach
from tai42_skeleton.tools.stage_frames import record_frame

from ..._coroutine_running import run_within
from ..._fakes.caller_identity import bound_caller_identity
from ..._fakes.ownership_check import account_disabled
from ..._fakes.stored_file_ownership import MemoryStoredFileOwnership, install_stored_file_ownership
from .conftest import _create, _manifest, _preset, stored_by_a_sibling

pytestmark = pytest.mark.usefixtures("versioning_pg", "ownership_gate_on", "door_context")


def _in_app(body: Callable[[], Awaitable[None]]) -> None:
    run_within(instance.app.app_context(_manifest()), body)


async def _deleted(name: str) -> None:
    """Preset ``name`` gone from the store and from this worker."""
    await instance.app.presets.store.soft_delete(name)
    await instance.app.preset_manager.remove(name)


async def _run(name: str) -> Any:
    return await instance.app.tools.run_tool(name, {})


async def _refused(name: str) -> str:
    with pytest.raises(UnreachedToolError) as caught:
        await _run(name)
    assert (caught.value.status, caught.value.tool_name) == (404, name)
    return str(caught.value)


def test_no_check_of_a_record_in_flight_is_answered_before_they_are_installed(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(held_names, "_in_flight_checks", None)
    with pytest.raises(RuntimeError, match="in_flight_checks is not installed"):
        held_names.in_flight_checks()


def test_a_shared_preset_uses_the_presets_it_holds_with_its_owner_s_right() -> None:
    async def body() -> None:
        await _preset("alice", "inner")
        await _preset("alice", "apart")
        await _preset("alice", "outer", "inner", share_with=["bob"])
        with bound_caller_identity("bob"):
            assert await _refused("inner") == "unknown tool: inner"
            assert await tools_in_reach(instance.app, ["inner", "outer", "echo"]) == {"outer", "echo"}
            with record_frame(PRESET_KIND, "outer"):
                assert await _run("inner") == "inner"
                assert await _refused("apart") == "unknown tool: apart"
                assert await tools_in_reach(instance.app, ["inner", "apart", "echo"]) == {"inner", "echo"}
                assert await own_view(instance.app, ["inner", "outer", "echo"]) == {"outer", "echo"}

    _in_app(body)


def test_a_held_branch_is_a_use_of_its_preset_with_the_holder_s_owner_s_right() -> None:
    async def body() -> None:
        await _preset("alice", "inner")
        await _preset("alice", "outer", "inner_exta", share_with=["bob"])
        with bound_caller_identity("bob"), record_frame(PRESET_KIND, "outer"):
            assert await _run("inner_exta") == "inner|a"

    _in_app(body)


def test_a_disabled_owner_s_shared_preset_uses_their_own_things_and_none_only_shared_with_them(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    async def body() -> None:
        await _preset("carol", "lookup", share_with=["alice", "bob"])
        await _preset("alice", "inner")
        await _preset("alice", "outer", "inner", "lookup", share_with=["bob"])
        account_disabled(monkeypatch, "alice")
        with bound_caller_identity("bob"):
            assert await _run("lookup") == "lookup"
            with record_frame(PRESET_KIND, "outer"):
                assert await _run("inner") == "inner"
                assert await _refused("lookup") == "unknown tool: lookup"
                assert await tools_in_reach(instance.app, ["inner", "lookup", "echo"]) == {"inner", "echo"}

    _in_app(body)


def test_a_name_the_caller_made_under_a_shared_preset_is_the_caller_s_own() -> None:
    async def body() -> None:
        await _preset("alice", "outer", "echo", share_with=["bob"])
        await _preset("bob", "mine")
        with bound_caller_identity("bob"), record_frame(PRESET_KIND, "outer"):
            assert await _run("mine") == "mine"

    _in_app(body)


def test_a_chain_of_shared_presets_is_read_link_by_link() -> None:
    async def body() -> None:
        await _preset("carol", "deep")
        await _preset("carol", "mid", "deep", share_with=["alice"])
        await _preset("alice", "outer", "mid", share_with=["bob"])
        with bound_caller_identity("bob"):
            with record_frame(PRESET_KIND, "outer"), record_frame(PRESET_KIND, "mid"):
                assert await _run("deep") == "deep"
            # Alone, the middle one is the caller's to use, and bob may not.
            with record_frame(PRESET_KIND, "mid"):
                assert await _refused("deep") == "unknown tool: deep"
        with bound_caller_identity("carol"):
            await unshare_preset("mid")
        with (
            bound_caller_identity("bob"),
            record_frame(PRESET_KIND, "outer"),
            record_frame(PRESET_KIND, "mid"),
        ):
            assert await _refused("deep") == "unknown tool: deep"
            assert await tools_in_reach(instance.app, ["deep"]) == set()

    _in_app(body)


def test_a_record_out_of_its_caller_s_reach_since_lends_no_right() -> None:
    async def body() -> None:
        await _preset("alice", "inner")
        await _preset("alice", "outer", "inner", share_with=["bob"])
        with bound_caller_identity("alice"):
            await unshare_preset("outer")
        with bound_caller_identity("bob"), record_frame(PRESET_KIND, "outer"):
            assert await _refused("inner") == "unknown tool: inner"

    _in_app(body)


def test_a_record_deleted_since_is_named_in_the_refusal_of_what_it_held() -> None:
    async def body() -> None:
        await _preset("alice", "inner")
        await _preset("alice", "outer", "inner", share_with=["bob"])
        await _deleted("outer")
        with bound_caller_identity("bob"), record_frame(PRESET_KIND, "outer"):
            assert await _refused("inner") == "preset outer does not exist (deleted)"
            assert await tools_in_reach(instance.app, ["inner"]) == set()

    _in_app(body)


def test_a_held_name_nothing_stands_under_reads_deleted_and_a_typed_one_the_one_answer() -> None:
    async def body() -> None:
        await _preset("alice", "inner")
        await _preset("alice", "outer", "inner", share_with=["bob"])
        await _deleted("inner")
        with bound_caller_identity("bob"):
            assert await _refused("inner") == "unknown tool: inner"
            with record_frame(PRESET_KIND, "outer"):
                assert await _refused("inner") == "tool inner does not exist (deleted)"
                assert await _refused("typed") == "unknown tool: typed"
        # A stored preset this worker binds nothing for stands under the name.
        await stored_by_a_sibling("inner")
        with bound_caller_identity("bob"), record_frame(PRESET_KIND, "outer"):
            assert await _refused("inner") == "unknown tool: inner"

    _in_app(body)


def test_the_name_a_hook_fires_reads_deleted_and_one_its_run_makes_does_not() -> None:
    async def body() -> None:
        await _preset("alice", "outer", "echo")
        with (
            bound_caller_identity("alice"),
            state_context(StateContext(door=HOOK_DOOR.name, candidates=None, thread=None)),
        ):
            assert await _refused("gone") == "tool gone does not exist (deleted)"
            with record_frame(PRESET_KIND, "outer"):
                assert await _refused("gone") == "unknown tool: gone"

    _in_app(body)


def test_a_preset_bound_from_another_record_than_the_stored_one_is_out_of_reach_at_both_doors() -> None:
    async def body() -> None:
        await _preset("alice", "inner", share_with=["bob"])
        body = await instance.app.presets.store.get_active_body("inner")
        await instance.app.presets.store.soft_delete("inner")
        await instance.app.versioning.store.create(
            "preset", "inner", body.model_dump(), ownership=PresetOwnership(owner="bob").model_dump(mode="json")
        )
        for principal in ("alice", "bob"):
            with bound_caller_identity(principal):
                assert await _refused("inner") == "unknown tool: inner"
                assert await _refused("inner_exta") == "unknown tool: inner_exta"
                assert await tools_in_reach(instance.app, ["inner", "inner_exta"]) == set()
        await instance.app.preset_manager.reload("inner")
        with bound_caller_identity("bob"):
            assert await _run("inner") == "inner"

    _in_app(body)


def test_a_listing_reads_the_presets_records_once_whoever_is_asked(monkeypatch: pytest.MonkeyPatch) -> None:
    reads: list[None] = []
    stored = PresetStoreView.list_presets

    async def counted(view: PresetStoreView) -> Any:
        reads.append(None)
        return await stored(view)

    async def body() -> None:
        await _preset("alice", "inner")
        await _preset("bob", "mine")
        await _preset("alice", "outer", "inner", share_with=["bob"])
        monkeypatch.setattr(PresetStoreView, "list_presets", counted)
        with bound_caller_identity("bob"), record_frame(PRESET_KIND, "outer"):
            assert await tools_in_reach(instance.app, ["inner", "mine", "outer"]) == {"inner", "mine", "outer"}
        assert len(reads) == 1

    _in_app(body)


def _over(base: str) -> list[PresetSpec]:
    return [PresetSpec(name="over", base_tool=base, description="Over it.")]


async def _call_refused(name: str) -> str:
    """The one refusal of a model call naming ``name``, as its tool and as the base of one of its presets."""
    words = set()
    for tools, presets in (([name], []), ([], _over(name))):
        with pytest.raises(UnreachedToolError) as caught:
            await model_tools(tools, presets, RetryLevel.NEVER_REACHED)
        assert (caught.value.status, caught.value.tool_name) == (404, name)
        words.add(str(caught.value))
    (one,) = words
    return one


def test_a_model_call_uses_a_held_name_with_its_owner_s_right_and_is_refused_one_out_of_reach() -> None:
    async def body() -> None:
        await _preset("alice", "inner")
        await _preset("alice", "apart")
        await _preset("alice", "outer", "inner", share_with=["bob"])
        with bound_caller_identity("bob"):
            assert await _call_refused("inner") == "unknown tool: inner"
            assert (await model_tools(["echo", "in*"], [], RetryLevel.NEVER_REACHED)).names == ["echo"]
            with record_frame(PRESET_KIND, "outer"):
                assert (await model_tools(["inner"], _over("inner"), RetryLevel.NEVER_REACHED)).names == [
                    "inner",
                    "over",
                ]
                assert await _call_refused("apart") == "unknown tool: apart"

    _in_app(body)


def test_a_model_call_naming_a_deleted_tool_reads_deleted_where_a_record_holds_the_name() -> None:
    async def body() -> None:
        await _preset("alice", "inner")
        await _preset("alice", "outer", "inner", share_with=["bob"])
        await _deleted("inner")
        with bound_caller_identity("bob"):
            assert await _call_refused("inner") == "unknown tool: inner"
            with record_frame(PRESET_KIND, "outer"):
                assert await _call_refused("inner") == "tool inner does not exist (deleted)"
                assert await _call_refused("typed") == "unknown tool: typed"
        await stored_by_a_sibling("inner")
        with bound_caller_identity("bob"), record_frame(PRESET_KIND, "outer"):
            assert await _call_refused("inner") == "unknown tool: inner"
            await _deleted("outer")
            assert await _call_refused("inner") == "preset outer does not exist (deleted)"

    _in_app(body)


def test_a_shared_preset_run_once_by_a_schedule_answers_a_deleted_tool_as_the_run_tool_route_does(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    async def present() -> bool:
        return True

    async def authorized(*_args: Any) -> None:
        return None

    async def model(*_args: Any) -> tuple[str, object]:
        return "openai", object()

    monkeypatch.setattr(schedules_ops, "_scheduling_backend_present", present)
    monkeypatch.setattr(schedules_ops, "authorize_submitted_tool", authorized)
    monkeypatch.setattr(prepare, "chat_model_for_call", model)

    async def body() -> None:
        @tai42_app.tools.tool(force=True, tool_refs=lambda held: [ComposedToolRef(name=name) for name in held.values()])
        async def relay(target: str) -> Any:
            """Run the tool named."""
            return await tai42_app.tools.run_tool(target, {})

        await _preset("alice", "inner")
        with bound_caller_identity("alice"):
            await _create("relays", "relay", fixed_kwargs={"target": "inner"})
            await _create("asks", "model_call", fixed_kwargs={"tools": ["inner"], "input": {"text": "hi"}})
            for name in ("relays", "asks"):
                await share_preset(name, ["bob"])
        with bound_caller_identity("bob"):
            assert await schedules_ops.create_schedule("tool", "relays", {}) == "inner"
        await _deleted("inner")
        with bound_caller_identity("bob"):
            for name in ("relays", "asks"):
                for door in (tools_ops.run_tool(name, {}), schedules_ops.create_schedule("tool", name, {})):
                    with pytest.raises(UnreachedToolError, match=r"^tool inner does not exist \(deleted\)$") as caught:
                        await door
                    assert caught.value.status == 404

    _in_app(body)


async def _agent(owner: str, name: str, tools: list[str]) -> AgentTemplate:
    fields = AgentTemplateBody(kind="neutral", instructions="Answer.", tools=tools)
    ownership = AgentTemplateOwnership(owner=owner, visibility="shared", shared_with="*")
    await agent_template_store().create(name, fields, ownership)
    return AgentTemplate(name=name, version=1, **fields.model_dump())


def test_an_agent_s_named_tools_are_its_owner_s_and_its_pattern_s_the_caller_s() -> None:
    async def body() -> None:
        await _preset("alice", "inner")
        await _preset("alice", "picked_hers")
        await _preset("bob", "picked_his")
        template = await _agent("alice", "helper", ["inner", "picked_*", "echo", "gone"])
        with bound_caller_identity("bob"):
            assert await template_tool_reach(template) == ["echo", "inner", "picked_his", "picked_his_exta"]
            with record_frame(AGENT_TEMPLATE_KIND, "helper"):
                assert await _run("inner") == "inner"
                assert await _refused("picked_hers") == "unknown tool: picked_hers"
                assert await _refused("gone") == "tool gone does not exist (deleted)"

    _in_app(body)


def test_an_agent_s_deleted_tools_are_the_names_nothing_stands_under() -> None:
    async def body() -> None:
        await stored_by_a_sibling("elsewhere")
        assert await deleted_tools(["echo", "gone", "elsewhere", "none_*"]) == ["gone"]
        assert await deleted_tools("all-readable") == []
        assert await deleted_tools(None) == []

    _in_app(body)


def test_a_shared_agent_s_pinned_files_are_its_owner_s_to_use(monkeypatch: pytest.MonkeyPatch) -> None:
    files = install_stored_file_ownership(monkeypatch, MemoryStoredFileOwnership())
    files.own("guides/a.md", "alice")
    files.own("guides/his.md", "bob")

    async def body() -> None:
        template = await _agent("alice", "helper", [])
        hers, his = (
            template.model_copy(update={"skills": [StoredFolder(name="guides", source="guides", files=[name])]})
            for name in ("guides/a.md", "guides/his.md")
        )
        with bound_caller_identity("bob"):
            await reached_build_sources(hers)
            with pytest.raises(RecordOutOfReachError, match=r"guides/his\.md is not yours or does not exist$"):
                await reached_build_sources(his)

    _in_app(body)
