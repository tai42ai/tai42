"""A hook that declares a ``subject`` fires inside a ``hook``-door state context, so a
state write during the fire is keyed and attributed to the fire's acting principal; a
``key_expr`` that does not yield a non-empty string fails the fire loudly, never a silent skip."""

from __future__ import annotations

import pytest
from tai42_contract.hooks import HookParams, HookSubject
from tai42_contract.states import StateContext
from tai42_contract.template import TemplatedText

from tai42_skeleton.access_control.settings import AccessControlSettings
from tai42_skeleton.authz import execution as execution_module
from tai42_skeleton.authz.identity import CallerIdentity
from tai42_skeleton.hooks.managers.in_memory_hooks_manager import InMemoryHooksManager
from tai42_skeleton.hooks.settings import HooksSettings
from tai42_skeleton.states.context import current_state_context

from .._fakes.hook_runs import MarkRecorder
from .._fakes.ownership_check import set_ownership_gate


def _capture_context(app) -> list[StateContext | None]:
    """Wrap the fake tool runner so each dispatch records the ambient state context seen
    at the moment the tool runs — what the hook fire actually establishes."""
    seen: list[StateContext | None] = []
    original = app.tools.run_tool

    async def recording_run_tool(name, tool_input, *, offload_sync=False, extras=None):
        seen.append(current_state_context())
        return await original(name, tool_input, offload_sync=offload_sync)

    app.tools.run_tool = recording_run_tool
    return seen


def _gate(monkeypatch: pytest.MonkeyPatch, *, enable: bool) -> None:
    """Access control ``enable``; with it on each key is built acting as ``owner-alice``, no store read."""

    async def _build(runs_as: str, *, bound_fingerprint: str) -> CallerIdentity:
        return CallerIdentity(user_id=runs_as, principal="owner-alice", key_fingerprint=bound_fingerprint)

    monkeypatch.setattr(execution_module, "access_control_settings", lambda: AccessControlSettings(enable=enable))

    set_ownership_gate(monkeypatch, enable=enable)
    monkeypatch.setattr(execution_module, "build_execution_identity", _build)


def _hook(subject: HookSubject | None) -> HookParams:
    return HookParams(
        owner="owner-alice",
        name="h",
        topic="t",
        tool="noop",
        runs_as="svc-key",
        runs_as_fingerprint="fp",
        subject=subject,
    )


async def test_declared_subject_establishes_the_hook_door_context(make_app, monkeypatch: pytest.MonkeyPatch) -> None:
    _gate(monkeypatch, enable=True)
    app = make_app()
    seen = _capture_context(app)
    hook = _hook(
        HookSubject(
            target_kind="tool", target_name="assistant", kind="person", key_expr=TemplatedText(content=".actor")
        )
    )
    await InMemoryHooksManager._run_hook(
        hook, {"actor": "p-42"}, door="hook", idempotency_key="run-1", mark_acted=MarkRecorder()
    )
    assert len(seen) == 1
    ctx = seen[0]
    assert ctx is not None
    assert ctx.door == "hook"
    # The acting principal the fire's bind set: the key's owner, never the key itself.
    assert ctx.actor == "owner-alice"
    assert ctx.turn_id is None
    assert ctx.candidates is not None
    assert ctx.candidates.target_kind == "tool"
    assert ctx.candidates.target_name == "assistant"
    assert ctx.candidates.by_kind == {"person": "p-42"}
    # The context is torn down after the fire.
    assert current_state_context() is None


@pytest.mark.parametrize(
    ("enable", "hook", "actor"),
    [
        (False, HookParams(owner="deployment", name="h", topic="t", tool="noop"), "deployment"),
        (True, _hook(None), "owner-alice"),
    ],
)
async def test_no_subject_deposits_the_hook_door_stamped_with_the_acting_principal(
    make_app, monkeypatch: pytest.MonkeyPatch, enable: bool, hook: HookParams, actor: str
) -> None:
    _gate(monkeypatch, enable=enable)
    app = make_app()
    seen = _capture_context(app)
    await InMemoryHooksManager._run_hook(
        hook, {"actor": "p-42"}, door="hook", idempotency_key="run-1", mark_acted=MarkRecorder()
    )
    assert len(seen) == 1
    ctx = seen[0]
    assert ctx is not None
    assert ctx.door == "hook"
    assert ctx.candidates is None
    assert ctx.thread is None
    assert ctx.actor == actor
    assert current_state_context() is None


@pytest.mark.parametrize("payload", [{"actor": ""}, {"actor": None}, {}, {"actor": 7}])
async def test_key_expr_that_is_not_a_nonempty_string_fails_the_fire(make_app, payload) -> None:
    app = make_app()
    seen = _capture_context(app)
    hook = _hook(
        HookSubject(
            target_kind="tool", target_name="assistant", kind="person", key_expr=TemplatedText(content=".actor")
        )
    )
    with pytest.raises(ValueError, match="must yield a non-empty string"):
        await InMemoryHooksManager._run_hook(
            hook, payload, door="hook", idempotency_key="run-1", mark_acted=MarkRecorder()
        )
    # The fire failed before running the tool — never a silent skip.
    assert seen == []


async def test_key_expr_by_id_renders_then_resolves_the_subject_key(make_app) -> None:
    # A by-id key_expr is rendered through the bound resource manager to its jq program
    # IMMEDIATELY before it is evaluated over the event payload.
    app = make_app(by_id={"hook-key": ".actor"})
    seen = _capture_context(app)
    hook = _hook(
        HookSubject(target_kind="tool", target_name="assistant", kind="person", key_expr=TemplatedText(id="hook-key"))
    )
    await InMemoryHooksManager._run_hook(
        hook, {"actor": "p-42"}, door="hook", idempotency_key="run-1", mark_acted=MarkRecorder()
    )
    assert len(seen) == 1
    ctx = seen[0]
    assert ctx is not None
    assert ctx.candidates is not None
    assert ctx.candidates.by_kind == {"person": "p-42"}


def _capture_invocation(app) -> list:
    """Wrap the fake tool runner so each dispatch records the ambient ToolInvocation seen at
    the moment the tool runs — the deposit the hook fire actually establishes."""
    from tai42_contract.tools import current_tool_invocation

    seen: list = []
    original = app.tools.run_tool

    async def recording_run_tool(name, tool_input, *, offload_sync=False, extras=None):
        seen.append(current_tool_invocation())
        return await original(name, tool_input, offload_sync=offload_sync)

    app.tools.run_tool = recording_run_tool
    return seen


async def test_hook_deposits_its_state_binding_on_the_ambient_invocation(make_app) -> None:
    # ``_run_hook`` hands the hook's door binding to ``visit``, which deposits it on ToolInvocation
    # around the started tool alone; so the dispatch that runs the tool sees it applied.
    from tai42_contract.states import StateAttach, StateBinding

    app = make_app()
    seen = _capture_invocation(app)
    binding = StateBinding(states=[StateAttach(state="status", subject_expr=TemplatedText(content=".actor"))])
    hook = HookParams(
        owner="owner-alice",
        name="h",
        topic="t",
        tool="noop",
        runs_as="svc-key",
        runs_as_fingerprint="fp",
        state_binding=binding,
    )
    await InMemoryHooksManager._run_hook(
        hook, {"actor": "p-42"}, door="hook", idempotency_key="run-1", mark_acted=MarkRecorder()
    )
    assert len(seen) == 1
    inv = seen[0]
    assert inv is not None
    assert inv.state_binding == binding


def _manager() -> InMemoryHooksManager:
    return InMemoryHooksManager(HooksSettings())
