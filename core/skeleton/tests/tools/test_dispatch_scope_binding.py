"""The door-layer binding applied at the shared run_tool/dispatch_scope CHOKEPOINT.

Proves, over the real ``run_tool`` seam with a registered preset and a faked ``states``
facet (store off, so the runs-index is a no-op):

* a DOOR binding deposited on the ambient ``ToolInvocation`` SURVIVES the dispatch_scope
  re-deposit (read-then-set carry-forward) — the running tool sees it;
* the merged binding's injection writes the run input BEFORE the dispatch and its update
  applies through the store AFTER it;
* a door binding + the preset's OWN binding for the SAME state MERGE (door subject wins,
  injections/updates concatenated door-first);
* a dispatch with NO binding is byte-for-byte the prior dispatch — the states facet is
  never touched.
"""

from __future__ import annotations

import asyncio
from typing import Any

import pytest
from fastmcp.exceptions import ToolError
from fastmcp.tools.base import ToolResult
from mcp.types import TextContent
from tai42_contract.interactions import ResumeBuffered, RunEnd, SuspendedInteraction, ToolHandOver
from tai42_contract.states import (
    StateAttach,
    StateBinding,
    StateInjection,
    StateUpdate,
)
from tai42_contract.template import TemplatedText
from tai42_contract.tools import (
    TOOL_META_PAUSES,
    TOOL_META_TURN_TIMEOUT_SECONDS,
    ToolInvocation,
    current_tool_invocation,
    reset_current_tool_invocation,
    set_current_tool_invocation,
)
from tai42_kit.interactions.park_marker import read_resume_buffered_marker
from tai42_kit.utils.run_bound import run_bound
from tests._fakes.undeclared_tool import declares_no_run_kind, declares_no_turn_timeout

from tai42_skeleton.app.instance import app
from tai42_skeleton.interactions.hand_over import hand_over
from tai42_skeleton.manifest import Manifest
from tai42_skeleton.tools.dispatch_scope import dispatch_scope

from .._fakes.jq_owner_views import serve_owner_views
from .._fakes.mcp_call import edge_call
from .._fakes.mcp_surface import clean_server
from .._fakes.run_index_store import RecordingRunIndexStore
from .._fakes.states_facet_writes import RecordingStatesFacet

pytestmark = [
    pytest.mark.usefixtures("preset_use_admitted", "every_preset_has_an_owner", "door_context", "as_the_platform"),
    pytest.mark.usefixtures(clean_server.__name__),
]


_SUBJECT_EXPR = TemplatedText(content='{target_kind: "agent", target_name: "a", kind: "thread", key: (.x | tostring)}')


def _attach(**kw: Any) -> StateAttach:
    kw.setdefault("state", "status")
    kw.setdefault("subject_expr", _SUBJECT_EXPR)
    return StateAttach(**kw)


async def _register_preset(name: str, binding: StateBinding | None, seen: dict[str, Any], **fixed: Any) -> None:
    @app.tools.tool(force=True)
    async def base(x: int, injected: dict | None = None, p: dict | None = None) -> dict:
        """Probe base tool: records the injected input and the ambient binding it sees."""
        seen["injected"] = injected
        seen["p"] = p
        inv = current_tool_invocation()
        seen["binding"] = inv.state_binding if inv is not None else None
        return {"ok": x}

    await app.preset_manager.register(name, "base", fixed, [], "a preset", state_binding=binding, version=1)


def test_door_and_preset_binding_merge_inject_before_and_update_after(monkeypatch: pytest.MonkeyPatch) -> None:
    seen: dict[str, Any] = {}
    fake = RecordingStatesFacet(record={"n": 1}, evaluates=True)

    async def run() -> None:
        async with app.app_context(Manifest.model_validate({})):
            fake.patch_onto(app._states_facet, monkeypatch)
            preset_binding = StateBinding(
                states=[
                    _attach(
                        subject_expr=TemplatedText(content=".missing_key"),  # a DIFFERENT subject the door overrides
                        input_injections=[StateInjection(template_jq="preset_view", into="p")],
                        updates=[StateUpdate(template_jq="preset_mark", adapter=TemplatedText(content="{v: .ok}"))],
                    )
                ]
            )
            await _register_preset("p1", preset_binding, seen)

            door_binding = StateBinding(
                states=[
                    _attach(
                        input_injections=[StateInjection(jq=TemplatedText(content="{n: .n}"), into="injected")],
                        updates=[StateUpdate(jq=TemplatedText(content='[{op: "set", path: ["last"], value: .ok}]'))],
                    )
                ]
            )
            token = set_current_tool_invocation(
                ToolInvocation(tool_name="p1", state_binding=door_binding, binding_owner="alice")
            )
            try:
                result = await app.tools.run_tool("p1", {"x": 5})
            finally:
                reset_current_tool_invocation(token)

            assert result == {"ok": 5}
            # Injection ran BEFORE the dispatch: the custom door injection wrote ``injected``.
            assert seen["injected"] == {"n": 1}
            # The preset's named injection also ran (merge concatenated door-first, preset second).
            assert "preset_view" in fake.evals
            # Carry-forward: the running tool sees the DOOR binding re-deposited on the ambient
            # context (dispatch_scope carries it past its own re-deposit); the MERGED binding is
            # used for the apply, never deposited. Here the door binding's own subject_expr shows.
            assert seen["binding"] is not None
            assert seen["binding"].states[0].subject_expr == _SUBJECT_EXPR
            # Update ran AFTER the dispatch: both the custom (door) and named (preset) updates.
            kinds = {name for name, _ in fake.applies}
            assert "__custom__" in kinds
            assert "preset_mark" in kinds

    asyncio.run(run())


def test_no_binding_dispatch_never_touches_the_states_facet(monkeypatch: pytest.MonkeyPatch) -> None:
    seen: dict[str, Any] = {}
    fake = RecordingStatesFacet(evaluates=True)

    async def run() -> None:
        async with app.app_context(Manifest.model_validate({})):
            fake.patch_onto(app._states_facet, monkeypatch)
            await _register_preset("p2", None, seen)
            result = await app.tools.run_tool("p2", {"x": 9})
            assert result == {"ok": 9}
            assert seen["injected"] is None  # nothing injected
            assert seen["binding"] is None  # no binding on the ambient context
            assert fake.evals == []  # facet untouched
            assert fake.applies == []

    asyncio.run(run())


def test_door_binding_applies_to_a_PLAIN_tool_target(monkeypatch: pytest.MonkeyPatch) -> None:
    # A door binding whose target is a plain tool (NOT a registered preset) still applies
    # at the outermost dispatch — injection before, update after.
    seen: dict[str, Any] = {}
    fake = RecordingStatesFacet(record={"n": 7}, evaluates=True)

    async def run() -> None:
        async with app.app_context(Manifest.model_validate({})):
            fake.patch_onto(app._states_facet, monkeypatch)

            @app.tools.tool(force=True)
            async def plain(x: int, injected: dict | None = None) -> dict:
                seen["injected"] = injected
                return {"ok": x}

            binding = StateBinding(
                states=[
                    _attach(
                        input_injections=[StateInjection(jq=TemplatedText(content="{n: .n}"), into="injected")],
                        updates=[StateUpdate(jq=TemplatedText(content='[{op: "set", path: ["last"], value: .ok}]'))],
                    )
                ]
            )
            token = set_current_tool_invocation(
                ToolInvocation(tool_name="plain", state_binding=binding, binding_owner="alice")
            )
            try:
                result = await app.tools.run_tool("plain", {"x": 3})
            finally:
                reset_current_tool_invocation(token)
            assert result == {"ok": 3}
            assert seen["injected"] == {"n": 7}  # injection landed on a non-preset dispatch
            assert ("__custom__", [{"op": "set", "path": ["last"], "value": 3}]) in fake.applies

    asyncio.run(run())


def test_a_door_s_binding_composes_in_the_view_of_the_owner_it_is_handed_over_with(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    fake = RecordingStatesFacet(record={}, evaluates=True)
    seen: list[str | None] = []

    async def run() -> None:
        async with app.app_context(Manifest.model_validate({})):
            serve_owner_views(dora='def whose: "dora";')
            fake.patch_onto(app._states_facet, monkeypatch)

            @app.tools.tool(force=True)
            async def plain(x: int, injected: str | None = None) -> dict:
                """Keep the injected name."""
                seen.append(injected)
                return {"ok": 1}

            binding = StateBinding(
                states=[
                    _attach(
                        input_injections=[StateInjection(jq=TemplatedText(content="whose"), into="injected")],
                        updates=[StateUpdate(jq=TemplatedText(content='[{op: "set", path: ["last"], value: whose}]'))],
                    )
                ]
            )
            handed = ToolHandOver(
                target_name="plain",
                cancel=[],
                resume=[],
                start=lambda extras: app.tools.run_tool("plain", {"x": 3}, extras=extras),
                extras={},
                state_binding=binding,
                binding_owner="dora",
                receives_outcome=True,
            )
            assert (await hand_over(handed)).result == {"ok": 1}

    asyncio.run(run())
    assert seen == ["dora"]
    assert ("__custom__", [{"op": "set", "path": ["last"], "value": "dora"}]) in fake.applies


def test_nested_preset_dispatch_does_not_apply_its_own_binding(monkeypatch: pytest.MonkeyPatch) -> None:
    # A preset's own binding fires only when it is the OUTERMOST dispatch. Dispatched as a
    # sub-tool (nested), it applies nothing — no double apply.
    seen: dict[str, Any] = {}
    fake = RecordingStatesFacet(record={}, evaluates=True)

    async def run() -> None:
        async with app.app_context(Manifest.model_validate({})):
            fake.patch_onto(app._states_facet, monkeypatch)
            inner_binding = StateBinding(
                states=[
                    _attach(updates=[StateUpdate(template_jq="inner_mark", adapter=TemplatedText(content="{v: .ok}"))])
                ]
            )
            await _register_preset("inner", inner_binding, seen)

            @app.tools.tool(force=True)
            async def outer(x: int) -> dict:
                # A nested dispatch of the preset from inside another tool.
                return await app.tools.run_tool("inner", {"x": x})

            # Dispatched NESTED (via outer): the preset's own binding must NOT apply.
            await app.tools.run_tool("outer", {"x": 1})
            assert fake.applies == []
            # Dispatched OUTERMOST (directly): the preset's own binding DOES apply.
            await app.tools.run_tool("inner", {"x": 2})
            assert any(name == "inner_mark" for name, _ in fake.applies)

    asyncio.run(run())


def test_in_process_park_result_applies_no_updates_but_injects_and_records_parked(
    monkeypatch, runs: RecordingRunIndexStore
) -> None:
    # HIGH: an async-park ``SuspendedInteraction`` returned up through the in-process
    # ``run_tool`` door is NOT a clean output. The binding's UPDATES must not apply (a park
    # writes nothing to state), while its INJECTIONS — which ran BEFORE the dispatch — stand,
    # and the run row records ``parked``. The MCP edge runs the same seam, so both
    # doors share one invariant: updates run ONLY on a real output.
    seen: dict[str, Any] = {}
    fake = RecordingStatesFacet(record={"n": 4}, evaluates=True)

    async def run() -> None:
        async with app.app_context(Manifest.model_validate({})):
            fake.patch_onto(app._states_facet, monkeypatch)

            @app.tools.tool(force=True, meta={TOOL_META_PAUSES: True})
            async def parker(x: int, injected: dict | None = None) -> SuspendedInteraction:
                """Probe tool that async-parks: returns the suspended sentinel in place of an output."""
                seen["injected"] = injected
                return SuspendedInteraction(interaction_id="i-inproc", expiry_at=None)

            binding = StateBinding(
                states=[
                    _attach(
                        input_injections=[StateInjection(jq=TemplatedText(content="{n: .n}"), into="injected")],
                        updates=[StateUpdate(jq=TemplatedText(content='[{op: "set", path: ["last"], value: 1}]'))],
                    )
                ]
            )
            await app.preset_manager.register("pp", "parker", {}, [], "d", state_binding=binding, version=1)

            result = await app.tools.run_tool("pp", {"x": 5})
            assert isinstance(result, SuspendedInteraction)
            # Injection ran BEFORE the park — the tool saw the injected input.
            assert seen["injected"] == {"n": 4}
            # NO update applied: a park is not a clean output.
            assert fake.applies == []
            # The run row records the park by the sentinel's interaction id.
            assert [(t["outcome"], t["interaction_id"]) for t in runs.terminals] == [("parked", "i-inproc")]

    asyncio.run(run())


def test_a_run_end_is_recorded_a_success_and_the_updates_read_its_plain_result(
    monkeypatch: pytest.MonkeyPatch, preset_manager_restored: Any, runs: RecordingRunIndexStore
) -> None:
    fake = RecordingStatesFacet(record={"n": 4}, evaluates=True)
    update = StateUpdate(jq=TemplatedText(content='[{op: "set", path: ["last"], value: .ok}]'))

    async def run() -> Any:
        async with app.app_context(Manifest.model_validate({})):
            fake.patch_onto(app._states_facet, monkeypatch)

            @app.tools.tool(force=True)
            async def ending(x: int) -> RunEnd:
                """Probe tool: the end of a run other than the one answered."""
                return RunEnd(run_delivery_id="rd-2", result={"ok": x})

            binding = StateBinding(states=[_attach(updates=[update])])
            await app.preset_manager.register("ep", "ending", {}, [], "d", state_binding=binding, version=1)
            return await app.tools.run_tool("ep", {"x": 5})

    assert asyncio.run(run()) == RunEnd(run_delivery_id="rd-2", result={"ok": 5})
    assert ("__custom__", [{"op": "set", "path": ["last"], "value": 5}]) in fake.applies
    assert [t["outcome"] for t in runs.terminals] == ["success"]


async def _register_buffering_preset(seen: dict[str, Any]) -> None:
    """Register a pausing tool returning a ``ResumeBuffered`` and a preset binding an injection and an update."""

    @app.tools.tool(force=True, meta={TOOL_META_PAUSES: True})
    async def buffering(x: int, injected: dict | None = None) -> ResumeBuffered:
        """Probe tool: a resume that answered one ask and left its siblings open."""
        seen["injected"] = injected
        return ResumeBuffered(remaining_ids=["r1", "r2"])

    binding = StateBinding(
        states=[
            _attach(
                input_injections=[StateInjection(jq=TemplatedText(content="{n: .n}"), into="injected")],
                updates=[StateUpdate(jq=TemplatedText(content='[{op: "set", path: ["last"], value: 1}]'))],
            )
        ]
    )
    await app.preset_manager.register("bp", "buffering", {}, [], "d", state_binding=binding, version=1)


def test_in_process_resume_buffered_result_applies_no_updates_but_injects_and_records_parked(
    monkeypatch: pytest.MonkeyPatch, preset_manager_restored: Any, runs: RecordingRunIndexStore
) -> None:
    # A ``ResumeBuffered`` (a resume that left sibling asks open) is a park signal, not a clean
    # output: the binding's updates do not apply, its injections stand, and the run row records
    # ``parked`` with no interaction id of its own.
    seen: dict[str, Any] = {}
    fake = RecordingStatesFacet(record={"n": 4}, evaluates=True)

    async def run() -> Any:
        async with app.app_context(Manifest.model_validate({})):
            fake.patch_onto(app._states_facet, monkeypatch)
            await _register_buffering_preset(seen)
            return await app.tools.run_tool("bp", {"x": 5})

    result = asyncio.run(run())
    assert result == ResumeBuffered(remaining_ids=["r1", "r2"])
    assert seen["injected"] == {"n": 4}
    assert fake.applies == []
    assert [(t["outcome"], t["interaction_id"]) for t in runs.terminals] == [("parked", None)]


def test_mcp_edge_resume_buffered_result_applies_no_updates_but_injects_and_records_parked(
    monkeypatch: pytest.MonkeyPatch, preset_manager_restored: Any, runs: RecordingRunIndexStore
) -> None:
    # The MCP twin: the call answers the resume-buffered marker (not an error), no update
    # applies, and the run row records ``parked`` with no interaction id of its own.
    from fastmcp import Client

    seen: dict[str, Any] = {}
    fake = RecordingStatesFacet(record={"n": 4}, evaluates=True)

    async def run() -> Any:
        async with app.app_context(Manifest.model_validate({})):
            fake.patch_onto(app._states_facet, monkeypatch)
            await _register_buffering_preset(seen)
            async with Client(app._fast_mcp) as client:
                return await client.call_tool("bp", {"x": 5}, raise_on_error=False)

    result = asyncio.run(run())
    assert result.is_error is False, result.content
    assert read_resume_buffered_marker(result.structured_content) == {"remaining_ids": ["r1", "r2"]}
    assert seen["injected"] == {"n": 4}
    assert fake.applies == []
    assert [(t["outcome"], t["interaction_id"]) for t in runs.terminals] == [("parked", None)]


def test_mcp_edge_injects_into_absent_arguments_reaching_the_dispatch(monkeypatch: pytest.MonkeyPatch) -> None:
    # An MCP ``tools/call`` with NO ``arguments`` (the wire's absent → None) still delivers the
    # binding's injections to the tool: they are written into the arguments the seam dispatches.
    seen: dict[str, Any] = {}
    fake = RecordingStatesFacet(record={"n": 3}, evaluates=True)

    async def run() -> None:
        async with app.app_context(Manifest.model_validate({})):
            fake.patch_onto(app._states_facet, monkeypatch)
            binding = StateBinding(
                states=[
                    _attach(input_injections=[StateInjection(jq=TemplatedText(content="{n: .n}"), into="injected")])
                ]
            )
            await _register_preset("pm", binding, seen, x=1)
            await edge_call("pm", None)
            assert seen["injected"] == {"n": 3}

    asyncio.run(run())


def test_injections_run_even_when_arguments_is_None_one_invariant(monkeypatch: pytest.MonkeyPatch) -> None:
    # A dispatch that carried NO arguments (the MCP wire's ``None``) must not silently SKIP
    # the binding's injections while its updates still fire — injections and updates share ONE
    # guard, both engaged over ``{}`` when the door carried none.
    seen: dict[str, Any] = {}
    fake = RecordingStatesFacet(record={"n": 2}, evaluates=True)

    async def run() -> None:
        async with app.app_context(Manifest.model_validate({})):
            fake.patch_onto(app._states_facet, monkeypatch)
            binding = StateBinding(
                states=[
                    _attach(
                        input_injections=[StateInjection(template_jq="v_in", into="p")],
                        updates=[StateUpdate(template_jq="v_up", adapter=TemplatedText(content="{v: 1}"))],
                    )
                ]
            )
            await _register_preset("pn", binding, seen)
            async with dispatch_scope(
                app, "pn", None, run_kind=declares_no_run_kind, declared_turn_timeout=declares_no_turn_timeout
            ) as scope:
                scope.observe({"ok": True}, {"ok": True})
            # Injection engaged despite ``arguments is None`` (no silent skip)...
            assert "v_in" in fake.evals
            # ...and the update engaged on the clean success — one shared guard.
            assert any(name == "v_up" for name, _ in fake.applies)

    asyncio.run(run())


def test_mcp_edge_binding_update_runs_over_the_tool_output_not_the_toolresult(monkeypatch: pytest.MonkeyPatch) -> None:
    # At the MCP ``tools/call`` edge the binding's UPDATE jq runs over the run's value, exactly as
    # at the in-process door, not over the ``ToolResult`` the client reads.
    fake = RecordingStatesFacet(record={}, evaluates=True)

    async def run() -> None:
        async with app.app_context(Manifest.model_validate({})):
            fake.patch_onto(app._states_facet, monkeypatch)
            binding = StateBinding(
                states=[
                    _attach(
                        updates=[StateUpdate(jq=TemplatedText(content='[{op: "set", path: ["last"], value: .ok}]'))]
                    )
                ]
            )
            await _register_preset("pe", binding, {})
            await edge_call("pe", {"x": 5})
            assert ("__custom__", [{"op": "set", "path": ["last"], "value": 5}]) in fake.applies

    asyncio.run(run())


@pytest.mark.parametrize(
    ("answer", "place"),
    [
        ({"token": "\ud83d"}, r"\$\.token"),
        (ToolResult(content=[TextContent(type="text", text="\ud83d")]), r"\$"),
    ],
    ids=["value", "content-block"],
)
def test_mcp_edge_refuses_an_unencodable_result(answer: Any, place: str) -> None:
    async def emits() -> Any:
        """Answer the case."""
        return answer

    async def run() -> None:
        async with app.app_context(Manifest.model_validate({})):
            app.tools.tool(force=True)(emits)
            with pytest.raises(ToolError, match=rf"emits.*cannot be JSON-encoded at {place}$"):
                await edge_call("emits", {})

    asyncio.run(run())


def test_mcp_edge_passes_an_encodable_result() -> None:
    sentinel = ToolResult(structured_content={"emoji": "😀"})

    async def emits() -> Any:
        """Answer a real emoji."""
        return sentinel

    async def run() -> None:
        async with app.app_context(Manifest.model_validate({})):
            app.tools.tool(force=True)(emits)
            assert await edge_call("emits", {}) is sentinel

    asyncio.run(run())


def test_a_dispatch_runs_under_the_turn_timeout_its_tool_declares() -> None:
    async def run() -> None:
        async with app.app_context(Manifest.model_validate({})):

            @app.tools.tool(force=True, meta={TOOL_META_TURN_TIMEOUT_SECONDS: 45})
            async def bounded_probe() -> float | None:
                """The seconds of the bound the body runs under."""
                bound = run_bound()
                return None if bound is None else bound.seconds

            assert await app.tools.run_tool("bounded_probe", {}) == 45

    asyncio.run(run())
