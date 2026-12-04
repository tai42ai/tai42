"""The run-entry drain at the doors of a booted app: each door waits for its subject's pending saves once.

The synchronous run-tool door drains at its ``visit`` and its nested ``run_tool`` dispatch on the same
task adds no query; the MCP edge drains at ``dispatch_scope``; a call naming no subject drains
nothing; a deferred call's own dispatch skips its save's subjects. A held subject answers 409 (or
503 for a save that did not finish) at the run-tool door and a named refusal at the MCP edge. The
drain itself is spied (its behaviour on real rows is proven in ``tests/states/outbox``).
"""

from __future__ import annotations

import asyncio
from typing import Any

import pytest
from fastmcp import Client
from tai42_contract.app import tai42_app
from tai42_contract.errors import UnavailableError
from tai42_contract.interactions import RunResultAnswer
from tai42_contract.states import StateSubject
from tai42_contract.states.errors import StatePendingSaveFailedError, StatePendingSaveTimeoutError
from tai42_contract.states.models import StateContext, SubjectCandidates

from tai42_skeleton.app.instance import app
from tai42_skeleton.manifest import Manifest
from tai42_skeleton.operations import ConflictError
from tai42_skeleton.operations import tools as tools_ops
from tai42_skeleton.states.outbox import drain as drain_mod
from tai42_skeleton.states.outbox.drain import outbox_apply_scope

from .._drain_spy import spy_on_drains, subject_key
from .._fakes.ownership_check import set_ownership_gate

_SUBJECT = StateSubject(target_kind="tool", target_name="probe_door", kind="thread", key="t-1")
_KEY = subject_key("tool", "probe_door", "thread", "t-1")

pytestmark = pytest.mark.usefixtures("as_the_platform")


def _register_probe_tools(inner_calls: list[str]) -> None:
    @app.tools.tool(force=True)
    async def probe_inner() -> str:
        """A tool another tool calls."""
        inner_calls.append("inner")
        return "inner"

    @app.tools.tool(force=True)
    async def probe_door() -> str:
        """A tool that calls another tool on its own task."""
        return await tai42_app.tools.run_tool("probe_inner", {})


@pytest.mark.usefixtures("door_context")
def test_the_run_tool_door_drains_once_and_its_nested_dispatch_adds_none(monkeypatch: pytest.MonkeyPatch) -> None:
    spy = spy_on_drains(monkeypatch)
    inner: list[str] = []

    async def run() -> None:
        async with app.app_context(Manifest.model_validate({})):
            _register_probe_tools(inner)
            result = await tools_ops.run_tool("probe_door", {}, subject=_SUBJECT)
            assert result == RunResultAnswer(result="inner")

    asyncio.run(run())
    assert inner == ["inner"]
    assert spy.keys == [[_KEY]]  # the visit's drain; the two nested dispatches on its task query nothing


@pytest.mark.usefixtures("door_context")
@pytest.mark.parametrize(
    ("error", "door_error", "status"),
    [
        (StatePendingSaveFailedError("subject x has a failed pending save 7", save_id="7"), ConflictError, 409),
        (
            StatePendingSaveTimeoutError("subject x still has pending save 7 after 30.0s", save_id="7"),
            UnavailableError,
            503,
        ),
    ],
)
def test_the_run_tool_door_answers_a_held_or_slow_subject(
    monkeypatch: pytest.MonkeyPatch, error: Exception, door_error: type[Exception], status: int
) -> None:
    async def _refuse(service: Any, keys: Any, deadline: float, *, applying: Any = None) -> None:
        raise error

    monkeypatch.setattr(drain_mod, "_states_on", lambda: True)
    monkeypatch.setattr(drain_mod, "drain_subjects", _refuse)
    monkeypatch.setattr(drain_mod, "live_states_service", lambda: None)
    ran: list[str] = []

    async def run() -> None:
        async with app.app_context(Manifest.model_validate({})):
            _register_probe_tools(ran)
            with pytest.raises(door_error) as raised:
                await tools_ops.run_tool("probe_door", {}, subject=_SUBJECT)
            assert raised.value.status == status  # type: ignore[attr-defined]
            assert raised.value.extra == {"save_id": "7"}  # type: ignore[attr-defined]
            assert str(raised.value) == str(error)

    asyncio.run(run())
    assert ran == []  # the refusal came before anything ran


def test_the_mcp_edge_drains_once_at_dispatch_scope(monkeypatch: pytest.MonkeyPatch) -> None:
    spy = spy_on_drains(monkeypatch)
    inner: list[str] = []

    async def run() -> None:
        async with app.app_context(Manifest.model_validate({})):
            _register_probe_tools(inner)
            async with Client(app._fast_mcp) as client:
                result = await client.call_tool("probe_door", {}, meta={"tai42/subject": _SUBJECT.model_dump()})
            assert result.data == "inner"

    asyncio.run(run())
    assert spy.keys == [[_KEY]]


def test_the_mcp_edge_answers_a_held_subject_with_a_named_refusal(monkeypatch: pytest.MonkeyPatch) -> None:
    message = "subject tool/probe_door/thread/t-1 has a failed pending save 7; an operator must retry or discard it"

    async def _refuse(service: Any, keys: Any, deadline: float, *, applying: Any = None) -> None:
        raise StatePendingSaveFailedError(message, save_id="7")

    monkeypatch.setattr(drain_mod, "_states_on", lambda: True)
    monkeypatch.setattr(drain_mod, "drain_subjects", _refuse)
    monkeypatch.setattr(drain_mod, "live_states_service", lambda: None)

    async def run() -> None:
        async with app.app_context(Manifest.model_validate({})):
            _register_probe_tools([])
            async with Client(app._fast_mcp) as client:
                result = await client.call_tool(
                    "probe_door", {}, meta={"tai42/subject": _SUBJECT.model_dump()}, raise_on_error=False
                )
            assert result.is_error is True
            assert [block.text for block in result.content] == [message]  # type: ignore[union-attr]

    asyncio.run(run())


@pytest.mark.usefixtures("door_context")
def test_a_call_naming_no_subject_drains_nothing(monkeypatch: pytest.MonkeyPatch) -> None:
    spy = spy_on_drains(monkeypatch)

    async def run() -> None:
        async with app.app_context(Manifest.model_validate({})):
            _register_probe_tools([])
            assert await tai42_app.tools.run_tool("probe_door", {}) == "inner"

    asyncio.run(run())
    assert spy.queries == []


def test_a_deferred_calls_own_dispatch_skips_its_saves_subjects(monkeypatch: pytest.MonkeyPatch) -> None:
    from tai42_skeleton.authz import execution
    from tai42_skeleton.tools.deferred import ToolCallKind

    _stub_identity_binds(monkeypatch, execution)
    spy = spy_on_drains(monkeypatch)
    ctx = StateContext(
        door="api:tools",
        candidates=SubjectCandidates(target_kind="tool", target_name="probe_door", by_kind={"thread": "t-1"}),
        thread=None,
    )

    async def run() -> None:
        async with app.app_context(Manifest.model_validate({})):
            _register_probe_tools([])
            payload = {
                "tool": "probe_door",
                "arguments": {},
                "identity": None,
                "state_context": ctx.model_dump(mode="json"),
            }
            with outbox_apply_scope(9, frozenset({_KEY}), "me"):
                await ToolCallKind().apply(payload, idempotency_key="9:0")

    asyncio.run(run())
    assert spy.queries == []


def _stub_identity_binds(monkeypatch: pytest.MonkeyPatch, *modules: Any) -> None:
    """The doors bind an execution identity first, and a record door asks the record's use of the one check.

    Neither is what these tests prove.
    """
    from contextlib import asynccontextmanager

    @asynccontextmanager
    async def _bind(runs_as: str, *, bound_fingerprint: str, door: str, owner: str | None):
        yield None

    async def _use_admitted(*_args: Any, **_kwargs: Any) -> None:
        return None

    for module in modules:
        monkeypatch.setattr(module, "bind_execution_identity", _bind)
        if hasattr(module, "check_act"):
            monkeypatch.setattr(module, "check_act", _use_admitted)


@pytest.mark.parametrize("run_store", ["off", "on"])
def test_a_hook_fire_drains_at_its_visit_and_a_recorded_child_run_re_checks(
    monkeypatch: pytest.MonkeyPatch, run_store: str
) -> None:
    from contextlib import asynccontextmanager

    from tai42_contract.hooks import HookParams, HookSubject
    from tai42_contract.template import TemplatedText

    from tai42_skeleton.hooks.managers import base_hooks_manager
    from tai42_skeleton.hooks.managers.in_memory_hooks_manager import InMemoryHooksManager
    from tai42_skeleton.operations import tool_runs as tool_runs_pkg

    from .._fakes.hook_runs import MarkRecorder
    from .._fakes.tool_runs_redis import FakeRedis

    spy = spy_on_drains(monkeypatch)
    _stub_identity_binds(monkeypatch, base_hooks_manager)
    if run_store == "on":
        fake = FakeRedis()

        @asynccontextmanager
        async def _ctx(client_cls: Any, settings: Any = None, *, fresh: bool = False, **kwargs: Any):
            yield fake

        monkeypatch.setenv("TAI_TOOL_RUNS_REDIS_URL", "redis://localhost:6379/0")
        monkeypatch.setattr(tool_runs_pkg, "client_ctx", _ctx)
    hook = HookParams(
        owner="svc-key",
        name="h",
        topic="t",
        tool="probe_door",
        runs_as="svc-key",
        runs_as_fingerprint="fp",
        subject=HookSubject(
            target_kind="tool", target_name="probe_door", kind="thread", key_expr=TemplatedText(content=".thread")
        ),
    )
    inner: list[str] = []

    async def run() -> None:
        async with app.app_context(Manifest.model_validate({})):
            _register_probe_tools(inner)
            await InMemoryHooksManager._run_hook(
                hook, {"thread": "t-1"}, door="hook", idempotency_key="run-1", mark_acted=MarkRecorder()
            )

    asyncio.run(run())
    assert inner == ["inner"]
    if run_store == "off":
        # The fire runs the tool inline on the hook's own task: its visit's drain covers the dispatch.
        assert spy.keys == [[_KEY]]
    else:
        # A recorded fire runs the tool in a supervised child task, whose dispatch re-checks once.
        assert spy.keys == [[_KEY], [_KEY]]
        assert spy.tasks[0] is not spy.tasks[1]


def test_a_detached_continuation_and_a_form_reaction_drain_at_dispatch_scope(monkeypatch: pytest.MonkeyPatch) -> None:
    from tai42_skeleton.interactions import continuation, reaction

    spy = spy_on_drains(monkeypatch)
    _stub_identity_binds(monkeypatch, continuation)
    ctx = StateContext(
        door="api:tools",
        candidates=SubjectCandidates(target_kind="tool", target_name="probe_door", by_kind={"thread": "t-1"}),
        thread=None,
    )
    seen: list[str] = []

    async def run() -> None:
        async with app.app_context(Manifest.model_validate({})):

            @app.tools.tool(force=True)
            async def probe_resume(interaction_id: str, ask_result: Any, answered_by: str) -> str:
                """The continuation a park resumes."""
                seen.append(f"resume:{ask_result['answer']}")
                return "resumed"

            @app.tools.tool(force=True)
            async def probe_react(interaction_id: str, event: dict, values: dict) -> dict:
                """The reaction handler a form calls."""
                seen.append("react")
                return {}

            async with continuation._continuation_scope("svc-key", "fp", "i-1", ctx, None, (), mark_detached=True):
                await continuation._run_continuation(
                    "probe_resume", "i-1", "yes", answered_by="alice", reply_to_medium_message_id=None, params=None
                )
            await reaction._run_reaction(
                reaction_tool="probe_react",
                identity="svc-key",
                fingerprint="fp",
                state_ctx=ctx,
                asked_by=[],
                interaction_id="i-1",
                event={},
                values={},
                deadline=5.0,
            )

    asyncio.run(run())
    assert seen == ["resume:yes", "react"]
    assert spy.keys == [[_KEY], [_KEY]]  # each at its own outermost dispatch


def test_a_crash_resume_re_drive_drains_again_in_its_new_task(monkeypatch: pytest.MonkeyPatch) -> None:
    from tai42_skeleton.operations.tool_runs import supervisor
    from tai42_skeleton.states.context import state_context
    from tai42_skeleton.states.outbox.drain import run_entry_drain

    spy = spy_on_drains(monkeypatch)
    ctx = StateContext(
        door="api:tools",
        candidates=SubjectCandidates(target_kind="tool", target_name="probe_door", by_kind={"thread": "t-1"}),
        thread=None,
    )

    async def run() -> None:
        async with app.app_context(Manifest.model_validate({})):
            _register_probe_tools([])

            async def _re_drive() -> None:
                with state_context(ctx):
                    await supervisor.run_recorded("probe_door", {}, crash_resume_eligible=True)

            # A read path that itself runs inside an ordered entry on the same subject spawns the
            # re-drive as a plain task: the inherited mark never skips the re-drive's own drain.
            with state_context(ctx):
                async with run_entry_drain():
                    await asyncio.create_task(_re_drive())

    asyncio.run(run())
    assert spy.keys == [[_KEY], [_KEY]]
    assert spy.tasks[0] is not spy.tasks[1]


def test_a_schedule_fire_drains_its_subject_once_at_its_visit(monkeypatch: pytest.MonkeyPatch) -> None:
    from tai42_kit.backend.schedule_fire import fire_schedule_door

    spy = spy_on_drains(monkeypatch)
    inner: list[str] = []

    async def run() -> None:
        async with app.app_context(Manifest.model_validate({})):
            _register_probe_tools(inner)
            await fire_schedule_door(
                "probe_door", {}, subject=_SUBJECT, state_binding=None, contract=None, receives_outcome=True
            )

    asyncio.run(run())
    assert inner == ["inner"]
    assert spy.keys == [[_KEY]]


def test_a_task_s_job_drains_only_a_carried_context_s_subject(monkeypatch: pytest.MonkeyPatch) -> None:
    from tai42_kit.backend.worker_fire import backend_fire, pop_job_signals
    from tai42_kit.utils.schedule_subject import FORWARDED_STATE_CONTEXT_ARG

    from tai42_skeleton.access_control.settings import AccessControlSettings
    from tai42_skeleton.authz import execution as execution_module

    # The job's bind is the deployment's own identity, so the drain alone is what differs.
    monkeypatch.setattr(execution_module, "access_control_settings", lambda: AccessControlSettings(enable=False))
    set_ownership_gate(monkeypatch, enable=False)
    spy = spy_on_drains(monkeypatch)
    context = StateContext(
        door="api",
        candidates=SubjectCandidates(
            target_kind=_SUBJECT.target_kind, target_name=_SUBJECT.target_name, by_kind={_SUBJECT.kind: _SUBJECT.key}
        ),
        thread=None,
    )
    carried = {FORWARDED_STATE_CONTEXT_ARG: context.model_dump(mode="json")}
    inner: list[str] = []

    async def run() -> None:
        async with app.app_context(Manifest.model_validate({})):
            _register_probe_tools(inner)
            await backend_fire("probe_door", {}, pop_job_signals(carried))

    asyncio.run(run())
    assert inner == ["inner"]
    # A carried context drives the job through a visit, which drains the carried subject.
    assert spy.keys == [[_KEY]]


def test_a_task_s_job_carrying_no_context_is_refused_at_its_outermost_dispatch(monkeypatch: pytest.MonkeyPatch) -> None:
    from tai42_contract.doors import MissingDoorContextError
    from tai42_kit.backend.worker_fire import backend_fire, pop_job_signals

    from tai42_skeleton.access_control.settings import AccessControlSettings
    from tai42_skeleton.authz import execution as execution_module

    monkeypatch.setattr(execution_module, "access_control_settings", lambda: AccessControlSettings(enable=False))
    set_ownership_gate(monkeypatch, enable=False)
    spy = spy_on_drains(monkeypatch)
    inner: list[str] = []

    async def run() -> None:
        async with app.app_context(Manifest.model_validate({})):
            _register_probe_tools(inner)
            # The worker's job with no deposit is a code path that bypassed its door.
            with pytest.raises(MissingDoorContextError):
                await backend_fire("probe_door", {}, pop_job_signals({}))

    asyncio.run(run())
    assert inner == []
    assert spy.keys == []
