"""The door-layer binding applied at the shared run_tool/dispatch_scope CHOKEPOINT.

Proves, over the real ``run_tool`` seam with a registered preset and a faked ``states``
facet (store off, so the runs-index is a no-op):

* a DOOR binding deposited on the ambient ``ToolInvocation`` SURVIVES the dispatch_scope
  re-deposit (read-then-set carry-forward) — the running tool sees it;
* the merged binding's injection writes the run input BEFORE the dispatch and its update
  applies through the store AFTER it;
* a door binding + the preset's OWN binding for the SAME state MERGE (door subject wins,
  templates union, injections/updates concatenated door-first);
* a dispatch with NO binding is byte-for-byte the prior dispatch — the states facet is
  never touched.
"""

from __future__ import annotations

import asyncio
from typing import Any

import pytest
from tai42_contract.interactions import ResumeBuffered, SuspendedInteraction
from tai42_contract.states import (
    ApplyResult,
    StateAttach,
    StateBinding,
    StateInjection,
    StateRecord,
    StateSubject,
    StateUpdate,
    TemplateJqApplyResult,
    TemplateJqResult,
    UnitCommitResult,
)
from tai42_contract.template import TemplatedText
from tai42_contract.tools import (
    TOOL_META_PAUSES,
    ToolInvocation,
    current_tool_invocation,
    reset_current_tool_invocation,
    set_current_tool_invocation,
)
from tai42_kit.interactions.park_marker import read_resume_buffered_marker
from tests._fakes.run_kind import declares_no_run_kind

from tai42_skeleton.app.instance import app
from tai42_skeleton.manifest import Manifest
from tai42_skeleton.tools.binding.surface import remove_surface_tool
from tai42_skeleton.tools.dispatch_scope import dispatch_scope

pytestmark = pytest.mark.usefixtures("preset_use_admitted", "door_context", "as_the_platform")


class _FakeStates:
    """Records the binding runtime's calls; PATCHED onto the real facet instance (only the
    methods the dispatch path uses) so app startup's own facet wiring stays intact."""

    def __init__(self, record: dict[str, Any] | None = None) -> None:
        self._record = record or {}
        self.evals: list[str] = []
        self.applies: list[tuple[str, Any]] = []

    def patch_onto(self, facet: Any, monkeypatch: pytest.MonkeyPatch) -> None:
        # The facet is the process app's single, long-lived ``_states_facet`` instance, so the
        # fakes go on through monkeypatch and are lifted at teardown — a raw assignment would
        # leave them on the shared facet and answer an unrelated later test's states door.
        monkeypatch.setattr(facet, "context", self.context)
        monkeypatch.setattr(facet, "resolve_subject", self.resolve_subject)
        monkeypatch.setattr(facet, "read", self.read)
        monkeypatch.setattr(facet, "eval_template_jq", self.eval_template_jq)
        monkeypatch.setattr(facet, "apply_template_jq", self.apply_template_jq)
        monkeypatch.setattr(facet, "apply", self.apply)
        monkeypatch.setattr(facet, "enqueue_batch", self.enqueue_batch)

    def context(self):
        return None

    async def resolve_subject(self, state, ref) -> StateSubject:
        # The bindings here yield full subject objects, which the platform resolver validates as is.
        return StateSubject.model_validate(ref)

    async def read(self, state, subject):
        return StateRecord(state=state, subject=subject, data=self._record, seq=1.0, canonical_subject=subject)

    async def eval_template_jq(self, state, subject, name, params) -> TemplateJqResult:
        self.evals.append(name)
        return TemplateJqResult(name=name, value={"from": name})

    async def apply_template_jq(self, state, subject, name, input_, *, op_id, origin) -> TemplateJqApplyResult:
        self.applies.append((name, input_))
        return TemplateJqApplyResult(name=name, applied=True, data={}, seq=1.0, skipped=[])

    async def apply(self, state, subject, ops, *, op_id, origin) -> ApplyResult:
        self.applies.append(("__custom__", ops))
        return ApplyResult(applied=True, data={}, seq=1.0, skipped=[])

    async def enqueue_batch(self, writes) -> UnitCommitResult:
        # The ONE seam the door enqueues its write set through — dispatch each item to
        # ``apply`` / ``apply_template_jq`` so the recorded ``applies`` reflect the batch.
        results: list[ApplyResult] = []
        for item in writes:
            if item.ops is not None:
                results.append(
                    await self.apply(item.state, item.subject, item.ops, op_id=item.op_id, origin=item.origin)
                )
                continue
            outcome = await self.apply_template_jq(
                item.state, item.subject, item.template_jq, item.input, op_id=item.op_id, origin=item.origin
            )
            results.append(
                ApplyResult(applied=outcome.applied, data=outcome.data, seq=outcome.seq, skipped=outcome.skipped)
            )
        return UnitCommitResult(results=results)


_SUBJECT_EXPR = TemplatedText(content='{target_kind: "agent", target_name: "a", kind: "thread", key: (.x | tostring)}')


def _attach(**kw: Any) -> StateAttach:
    kw.setdefault("state", "status")
    kw.setdefault("subject_expr", _SUBJECT_EXPR)
    return StateAttach(**kw)


@pytest.fixture(autouse=True)
def _clean_server():
    async def _clear() -> None:
        provider = app._fast_mcp.local_provider
        for tool in list(await provider.list_tools()):
            remove_surface_tool(app._fast_mcp, tool.name)

    asyncio.run(_clear())
    yield
    asyncio.run(_clear())


async def _register_preset(name: str, binding: StateBinding | None, seen: dict[str, Any]) -> None:
    @app.tools.tool(force=True)
    async def base(x: int, injected: dict | None = None, p: dict | None = None) -> dict:
        """Probe base tool: records the injected input and the ambient binding it sees."""
        seen["injected"] = injected
        seen["p"] = p
        inv = current_tool_invocation()
        seen["binding"] = inv.state_binding if inv is not None else None
        return {"ok": x}

    await app.preset_manager.register(name, "base", {}, [], "a preset", state_binding=binding, version=1)


def test_door_and_preset_binding_merge_inject_before_and_update_after(monkeypatch: pytest.MonkeyPatch) -> None:
    seen: dict[str, Any] = {}
    fake = _FakeStates(record={"n": 1})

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
            token = set_current_tool_invocation(ToolInvocation(tool_name="p1", state_binding=door_binding))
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
    fake = _FakeStates()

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
    fake = _FakeStates(record={"n": 7})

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
            token = set_current_tool_invocation(ToolInvocation(tool_name="plain", state_binding=binding))
            try:
                result = await app.tools.run_tool("plain", {"x": 3})
            finally:
                reset_current_tool_invocation(token)
            assert result == {"ok": 3}
            assert seen["injected"] == {"n": 7}  # injection landed on a non-preset dispatch
            assert ("__custom__", [{"op": "set", "path": ["last"], "value": 3}]) in fake.applies

    asyncio.run(run())


def test_nested_preset_dispatch_does_not_apply_its_own_binding(monkeypatch: pytest.MonkeyPatch) -> None:
    # A preset's own binding fires only when it is the OUTERMOST dispatch. Dispatched as a
    # sub-tool (nested), it applies nothing — no double apply.
    seen: dict[str, Any] = {}
    fake = _FakeStates(record={})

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


def test_in_process_park_result_applies_no_updates_but_injects_and_records_parked(monkeypatch) -> None:
    # HIGH: an async-park ``SuspendedInteraction`` returned up through the in-process
    # ``run_tool`` door is NOT a clean output. The binding's UPDATES must not apply (a park
    # writes nothing to state), while its INJECTIONS — which ran BEFORE the dispatch — stand,
    # and the run row records ``parked``. This mirrors the MCP edge's ``observe_park`` so both
    # doors share one invariant: updates run ONLY on a real output.
    seen: dict[str, Any] = {}
    fake = _FakeStates(record={"n": 4})
    terminals: list[dict[str, Any]] = []

    class _SpyRuns:
        async def insert_start(
            self,
            run_id,
            *,
            kind,
            door,
            principal,
            key,
            tool_name,
            preset_name,
            preset_version,
            trace_id,
            interaction_id,
            started_at,
        ):
            pass

        async def update_outcome(
            self,
            run_id,
            outcome,
            ended_at,
            *,
            trace_id=None,
            interaction_id=None,
            resumed_interactions=None,
            attempts=None,
            connections=None,
            usage=None,
        ):
            terminals.append({"outcome": outcome, "interaction_id": interaction_id})

    import tai42_skeleton.runs.chokepoint as chokepoint

    monkeypatch.setattr(chokepoint, "component_store_configured", lambda _c: True)
    monkeypatch.setattr(chokepoint, "get_run_index_store", lambda: _SpyRuns())
    monkeypatch.setattr(chokepoint, "_safe_trace_id", lambda: None)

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
            assert terminals == [{"outcome": "parked", "interaction_id": "i-inproc"}]

    asyncio.run(run())


def _spy_run_terminals(monkeypatch: pytest.MonkeyPatch) -> list[dict[str, Any]]:
    """Open the runs index onto a spy that records each terminal write's outcome and interaction id."""
    import tai42_skeleton.runs.chokepoint as chokepoint

    terminals: list[dict[str, Any]] = []

    class _SpyRuns:
        async def insert_start(
            self,
            run_id,
            *,
            kind,
            door,
            principal,
            key,
            tool_name,
            preset_name,
            preset_version,
            trace_id,
            interaction_id,
            started_at,
        ):
            pass

        async def update_outcome(
            self,
            run_id,
            outcome,
            ended_at,
            *,
            trace_id=None,
            interaction_id=None,
            resumed_interactions=None,
            attempts=None,
            connections=None,
            usage=None,
        ):
            terminals.append({"outcome": outcome, "interaction_id": interaction_id})

    monkeypatch.setattr(chokepoint, "component_store_configured", lambda _c: True)
    monkeypatch.setattr(chokepoint, "get_run_index_store", lambda: _SpyRuns())
    monkeypatch.setattr(chokepoint, "_safe_trace_id", lambda: None)
    return terminals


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
    monkeypatch: pytest.MonkeyPatch, preset_manager_restored: Any
) -> None:
    # A ``ResumeBuffered`` (a resume that left sibling asks open) is a park signal, not a clean
    # output: the binding's updates do not apply, its injections stand, and the run row records
    # ``parked`` with no interaction id of its own.
    seen: dict[str, Any] = {}
    fake = _FakeStates(record={"n": 4})
    terminals = _spy_run_terminals(monkeypatch)

    async def run() -> Any:
        async with app.app_context(Manifest.model_validate({})):
            fake.patch_onto(app._states_facet, monkeypatch)
            await _register_buffering_preset(seen)
            return await app.tools.run_tool("bp", {"x": 5})

    result = asyncio.run(run())
    assert result == ResumeBuffered(remaining_ids=["r1", "r2"])
    assert seen["injected"] == {"n": 4}
    assert fake.applies == []
    assert terminals == [{"outcome": "parked", "interaction_id": None}]


def test_mcp_edge_resume_buffered_result_applies_no_updates_but_injects_and_records_parked(
    monkeypatch: pytest.MonkeyPatch, preset_manager_restored: Any
) -> None:
    # The MCP twin: the call answers the resume-buffered marker (not an error), no update
    # applies, and the run row records ``parked`` with no interaction id of its own.
    from fastmcp import Client

    seen: dict[str, Any] = {}
    fake = _FakeStates(record={"n": 4})
    terminals = _spy_run_terminals(monkeypatch)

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
    assert terminals == [{"outcome": "parked", "interaction_id": None}]


def test_mcp_edge_injects_into_absent_arguments_reaching_the_dispatch(monkeypatch: pytest.MonkeyPatch) -> None:
    # LOW→loss: an MCP ``tools/call`` with NO ``arguments`` (the wire's absent → None) must
    # still deliver the binding's injections TO THE DISPATCH. The edge fires
    # ``context.message`` itself, so the injection target and the dispatched arguments are ONE
    # object — a throwaway ``{}`` would drop the injection.
    from types import SimpleNamespace
    from typing import cast

    from fastmcp.server.middleware import MiddlewareContext
    from fastmcp.tools.base import ToolResult

    from tai42_skeleton.tools.mcp_edge import McpToolEdgeMiddleware

    seen: dict[str, Any] = {}
    fake = _FakeStates(record={"n": 3})

    async def run() -> None:
        async with app.app_context(Manifest.model_validate({})):
            fake.patch_onto(app._states_facet, monkeypatch)
            binding = StateBinding(
                states=[
                    _attach(input_injections=[StateInjection(jq=TemplatedText(content="{n: .n}"), into="injected")])
                ]
            )
            await _register_preset("pm", binding, seen)

            mw = McpToolEdgeMiddleware(app, door="mcp")
            message = SimpleNamespace(name="pm", arguments=None)
            context = SimpleNamespace(message=message, fastmcp_context=None)
            dispatched: dict[str, Any] = {}

            async def call_next(_ctx: object) -> ToolResult:
                # The edge fires ``context.message`` — read the arguments it will dispatch.
                dispatched["arguments"] = message.arguments
                return ToolResult(structured_content={"done": True})

            await mw.on_call_tool(cast(MiddlewareContext[Any], context), call_next)

            # Absent arguments were normalized to ONE real dict, injected into AND dispatched
            # with — the edge fired the injected input, never a discarded throwaway.
            assert dispatched["arguments"] is not None
            assert dispatched["arguments"]["injected"] == {"n": 3}

    asyncio.run(run())


def test_injections_run_even_when_arguments_is_None_one_invariant(monkeypatch: pytest.MonkeyPatch) -> None:
    # A dispatch that carried NO arguments (the MCP wire's ``None``) must not silently SKIP
    # the binding's injections while its updates still fire — injections and updates share ONE
    # guard, both engaged over ``{}`` when the door carried none.
    seen: dict[str, Any] = {}
    fake = _FakeStates(record={"n": 2})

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
            async with dispatch_scope(app, "pn", None, run_kind=declares_no_run_kind) as scope:
                scope.observe({"ok": True})
            # Injection engaged despite ``arguments is None`` (no silent skip)...
            assert "v_in" in fake.evals
            # ...and the update engaged on the clean success — one shared guard.
            assert any(name == "v_up" for name, _ in fake.applies)

    asyncio.run(run())


def test_mcp_edge_binding_update_runs_over_the_tool_output_not_the_toolresult(monkeypatch: pytest.MonkeyPatch) -> None:
    # HIGH: at the MCP ``tools/call`` edge the binding's UPDATE jq must run over the tool's
    # reduced OUTPUT (the ``ToolResult``'s structured content), exactly as the in-process door
    # runs it over the raw return — not over the opaque ``ToolResult`` wrapper, whose top level
    # carries no tool field, so ``.ok`` would resolve to null and the state write would be wrong.
    from types import SimpleNamespace
    from typing import cast

    from fastmcp.server.middleware import MiddlewareContext
    from fastmcp.tools.base import ToolResult

    from tai42_skeleton.tools.mcp_edge import McpToolEdgeMiddleware

    seen: dict[str, Any] = {}
    fake = _FakeStates(record={})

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
            await _register_preset("pe", binding, seen)

            mw = McpToolEdgeMiddleware(app, door="mcp")
            message = SimpleNamespace(name="pe", arguments={"x": 5})
            context = SimpleNamespace(message=message, fastmcp_context=None)

            async def call_next(_ctx: object) -> ToolResult:
                return ToolResult(structured_content={"ok": 5})

            await mw.on_call_tool(cast(MiddlewareContext[Any], context), call_next)

            # The update's ``.ok`` resolved against the tool's output (5), not the ToolResult.
            assert ("__custom__", [{"op": "set", "path": ["last"], "value": 5}]) in fake.applies

    asyncio.run(run())


def test_mcp_edge_refuses_an_unencodable_result() -> None:
    # The MCP ``tools/call`` edge walks the returned ``ToolResult``'s structured content (and
    # every content block) for a lone surrogate BEFORE fastmcp serializes it to the wire, and
    # answers a named ``ToolError`` — never the transport 500 the encode would otherwise throw.
    from types import SimpleNamespace
    from typing import cast

    from fastmcp.exceptions import ToolError
    from fastmcp.server.middleware import MiddlewareContext

    from tai42_skeleton.tools.mcp_edge import McpToolEdgeMiddleware

    async def run() -> None:
        async with app.app_context(Manifest.model_validate({})):
            mw = McpToolEdgeMiddleware(app, door="mcp")
            message = SimpleNamespace(name="emits", arguments={})
            context = SimpleNamespace(message=message, fastmcp_context=None)

            async def call_next(_ctx: object) -> object:
                return SimpleNamespace(structured_content={"token": "\ud83d"}, content=[])

            with pytest.raises(ToolError, match=r"emits.*cannot be JSON-encoded at \$\.token"):
                await mw.on_call_tool(cast(MiddlewareContext[Any], context), call_next)

    asyncio.run(run())


def test_mcp_edge_refuses_a_surrogate_in_a_content_block() -> None:
    # The reduced return can land in a text content block rather than structured content; the
    # edge walks every block's JSON-reduced form too, so the refusal covers it.
    from types import SimpleNamespace
    from typing import cast

    from fastmcp.exceptions import ToolError
    from fastmcp.server.middleware import MiddlewareContext
    from mcp.types import TextContent

    from tai42_skeleton.tools.mcp_edge import McpToolEdgeMiddleware

    async def run() -> None:
        async with app.app_context(Manifest.model_validate({})):
            mw = McpToolEdgeMiddleware(app, door="mcp")
            message = SimpleNamespace(name="emits", arguments={})
            context = SimpleNamespace(message=message, fastmcp_context=None)

            async def call_next(_ctx: object) -> object:
                return SimpleNamespace(structured_content=None, content=[TextContent(type="text", text="\ud83d")])

            with pytest.raises(ToolError, match=r"emits.*cannot be JSON-encoded"):
                await mw.on_call_tool(cast(MiddlewareContext[Any], context), call_next)

    asyncio.run(run())


def test_mcp_edge_passes_an_encodable_result() -> None:
    # A clean result (a real emoji) is not flagged: the edge returns it unchanged.
    from types import SimpleNamespace
    from typing import cast

    from fastmcp.server.middleware import MiddlewareContext
    from fastmcp.tools.base import ToolResult

    from tai42_skeleton.tools.mcp_edge import McpToolEdgeMiddleware

    async def run() -> None:
        async with app.app_context(Manifest.model_validate({})):
            mw = McpToolEdgeMiddleware(app, door="mcp")
            message = SimpleNamespace(name="emits", arguments={})
            context = SimpleNamespace(message=message, fastmcp_context=None)
            sentinel = ToolResult(structured_content={"emoji": "😀"})

            async def call_next(_ctx: object) -> ToolResult:
                return sentinel

            result = await mw.on_call_tool(cast(MiddlewareContext[Any], context), call_next)
            assert result is sentinel

    asyncio.run(run())
