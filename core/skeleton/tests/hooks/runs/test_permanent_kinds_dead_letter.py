"""A failure no retry can change, raised before the hook acts, holds the run as failed after one attempt."""

from __future__ import annotations

import pytest
from tai42_contract.errors import ERROR_KIND_ATTR, CompletionOwedError, ErrorKind
from tai42_contract.ownership import HeldNameGoneError

from tai42_skeleton.hooks.managers import base_hooks_manager
from tai42_skeleton.operations.errors import ConflictError, NotFoundError, PermissionDeniedError

from ..._fakes.caller_identity import gate_on_with_built_keys
from .conftest import get_run, hook


def _cancelled() -> Exception:
    exc = RuntimeError("the door was told to stop")
    setattr(exc, ERROR_KIND_ATTR, ErrorKind.CANCELLED.value)
    return exc


@pytest.mark.parametrize(
    ("make", "kind"),
    [
        (lambda: ValueError("bad door input"), "bad_input"),
        (lambda: PermissionDeniedError("not allowed"), "unauthorized"),
        (lambda: NotFoundError("no such entry"), "not_found"),
        (lambda: ConflictError("already resolved"), "conflict"),
        (_cancelled, "cancelled"),
        (lambda: CompletionOwedError("landed", "owed", ValueError("x")), "completion_owed"),
    ],
)
async def test_a_terminal_kind_fails_at_once(make, kind, backend, world, hook_runs, clock, monkeypatch) -> None:
    manager = hook_runs.use(backend.manager())
    await manager.register(hook("a"))

    async def _evaluate(contract, payload, parked):
        raise make()

    monkeypatch.setattr(base_hooks_manager, "evaluate_door_contract", _evaluate)

    [run_id] = (await manager.on_event("t", {"n": 1})).run_ids
    await hook_runs.drain()

    run = await get_run(manager, run_id)
    assert run is not None
    assert run.status == "failed"
    assert run.attempts == 1
    assert run.acted == ""
    assert run.last_error_kind == kind
    assert run.failed_at == clock.t
    failed = await manager.list_hook_runs("failed", 10, None)
    assert [item.id for item in failed.items] == [run_id]
    assert world.tools.calls == []


@pytest.mark.parametrize(
    ("registered", "kind", "error"),
    [
        (
            hook("a", runs_as=None, runs_as_fingerprint=None),
            "unauthorized",
            "IdentityBindError: the hook door's identity cannot be bound: it names no key",
        ),
        (hook("a", enabled=False), "conflict", "RecordDisabledError: hook a is disabled"),
    ],
    ids=["unbound", "disabled"],
)
async def test_a_kept_run_of_a_hook_that_cannot_fire_fails_at_once_and_is_reported(
    registered, kind, error, backend, world, hook_runs, notices, monkeypatch
) -> None:
    # A refusing hook beside one that fires has its run kept: its own attempt's bind refuses it.
    gate_on_with_built_keys(monkeypatch)
    manager = hook_runs.use(backend.manager())
    await manager.register(registered)

    [run_id] = (await manager.on_event("t", {"n": 1})).run_ids
    await hook_runs.drain()

    run = await get_run(manager, run_id)
    assert run is not None
    assert (run.status, run.attempts, run.last_error_kind, run.last_error) == ("failed", 1, kind, error)
    assert len(notices) == 1
    assert world.tools.calls == []


async def test_a_hook_at_a_deleted_agent_fails_after_one_attempt_and_is_reported(
    backend, world, hook_runs, notices, monkeypatch
) -> None:
    manager = hook_runs.use(backend.manager())
    await manager.register(
        hook("a").model_copy(update={"target_kind": "agent", "target_name": "helper", "tool_kwargs": {}})
    )

    async def _fire(*_args, **_kwargs):
        raise HeldNameGoneError("agent helper does not exist (deleted)")

    monkeypatch.setattr(base_hooks_manager, "fire_hook_input", _fire)

    [run_id] = (await manager.on_event("t", {"n": 1})).run_ids
    await hook_runs.drain()

    run = await get_run(manager, run_id)
    assert run is not None
    assert (run.status, run.attempts, run.last_error_kind) == ("failed", 1, "not_found")
    assert run.last_error == "HeldNameGoneError: agent helper does not exist (deleted)"
    assert len(notices) == 1
