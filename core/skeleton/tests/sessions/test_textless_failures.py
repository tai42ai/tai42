"""A session step whose failure gives no text: what the step records, or answers, names the failure's type."""

from __future__ import annotations

from collections.abc import AsyncIterator, Callable
from contextlib import asynccontextmanager
from types import SimpleNamespace
from typing import Any, cast

import pytest
from tai42_contract.connectors import ConnectionRefusedByResolverError
from tai42_contract.sandbox import SandboxRefusedError
from tai42_contract.states import StateContext
from tai42_kit.sessions.credentials import CREDENTIAL_UNRESOLVED, CredentialUnresolvedError

from tai42_skeleton.operations.errors import OperationError
from tai42_skeleton.operations.limits.person import PersonNotFoundError
from tai42_skeleton.sessions import input_binding, kind_reads, way_hosts
from tai42_skeleton.sessions.act_refusals import ActRefusedError
from tai42_skeleton.sessions.actor import (
    build_sources,
    compute,
    endings,
    engine,
    failure,
    forking,
    turns,
    workspace_build,
)
from tai42_skeleton.sessions.actor.bridge import ActingTurn, SessionBridge
from tai42_skeleton.sessions.actor.compute import StepFailedError
from tai42_skeleton.sessions.actor.engine_step import EngineStep
from tai42_skeleton.sessions.actor.held import HeldSession, Hold, TurnBind
from tai42_skeleton.sessions.actor.holder import Holder
from tai42_skeleton.sessions.input_binding import InputBindingError
from tai42_skeleton.sessions.template_reach import BuildSources

from .._textless_errors import textless, textless_errors
from .conftest import held_session, no_asker, running_turn


def _raising(error: BaseException) -> Callable[..., Any]:
    def raising(*args: Any, **kwargs: Any) -> Any:
        raise error

    return raising


def _raising_awaited(error: BaseException) -> Callable[..., Any]:
    async def raising(*args: Any, **kwargs: Any) -> Any:
        raise error

    return raising


async def _nothing(*args: Any, **kwargs: Any) -> None:
    return None


class _Held:
    """A held session whose fenced writes take whatever is asked of them."""

    def __init__(self, monkeypatch: pytest.MonkeyPatch, *, kind: Any = None, record: Any = None) -> None:
        async def reread(held: HeldSession, write: Any = None) -> Any:
            return held.record

        @asynccontextmanager
        async def fenced(held: HeldSession) -> AsyncIterator[Any]:
            yield SimpleNamespace(take=_nothing, done=_nothing, set=_nothing, now=_nothing)

        monkeypatch.setattr(HeldSession, "reread", reread)
        monkeypatch.setattr(HeldSession, "fenced", fenced)
        self.held = held_session(Hold("t-1"), kind=kind, record=record, sandbox=SimpleNamespace())
        self.holder = Holder(self.held)


@textless_errors
async def test_a_kind_s_environment_that_raises(error: Exception, monkeypatch: pytest.MonkeyPatch) -> None:
    sandboxes = SimpleNamespace(require_sandbox=lambda: None)
    monkeypatch.setattr(compute, "tai42_app", SimpleNamespace(sandboxes=sandboxes))
    held = held_session(Hold("t-1"), kind=SimpleNamespace(environment=_raising(error)))
    with pytest.raises(StepFailedError) as failed:
        await compute.bring_compute_up(held, failure_code="open_failed")
    assert (failed.value.code, failed.value.message) == ("open_failed", type(error).__name__)


@pytest.mark.parametrize(
    ("error", "code"),
    [(RuntimeError(), "open_failed"), (SandboxRefusedError(), None)],
    ids=["a failure", "a refusal"],
)
@pytest.mark.parametrize("act", ["prepare_environment", "create_session"])
async def test_a_sandbox_act_that_raises(
    error: Exception, code: str | None, act: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    acts: dict[str, Any] = {"prepare_environment": _nothing, "create_session": _nothing, act: _raising_awaited(error)}
    sandboxes = SimpleNamespace(require_sandbox=lambda: SimpleNamespace(**acts))
    monkeypatch.setattr(compute, "tai42_app", SimpleNamespace(sandboxes=sandboxes))
    monkeypatch.setattr(compute, "read_engine_hosts", lambda kind: [])
    monkeypatch.setattr(compute, "SandboxSessionSpec", lambda **spec: spec)

    async def hosts(kind: Any, owner: str) -> list[str]:
        return []

    monkeypatch.setattr(compute, "session_way_hosts", hosts)
    kind = SimpleNamespace(environment=lambda template: SimpleNamespace(home_path="/home"))
    held = held_session(
        Hold("t-1"),
        kind=kind,
        record=SimpleNamespace(
            owner="p-1",
            network="none",
            cpu=None,
            memory_mb=None,
            disk_class=None,
        ),
    )
    with pytest.raises(StepFailedError) as failed:
        await compute.bring_compute_up(held, failure_code="open_failed")
    refused = {"prepare_environment": "prepare_refused", "create_session": "create_refused"}[act]
    assert (failed.value.code, failed.value.message) == (code or refused, type(error).__name__)


@textless_errors
async def test_a_read_of_the_create_s_hosts_that_raises(error: Exception, monkeypatch: pytest.MonkeyPatch) -> None:
    sandbox = SimpleNamespace(prepare_environment=_nothing)
    sandboxes = SimpleNamespace(require_sandbox=lambda: sandbox)
    monkeypatch.setattr(compute, "tai42_app", SimpleNamespace(sandboxes=sandboxes))
    monkeypatch.setattr(compute, "read_engine_hosts", _raising(error))
    held = held_session(Hold("t-1"), kind=SimpleNamespace(environment=lambda template: None))
    with pytest.raises(StepFailedError) as failed:
        await compute.bring_compute_up(held, failure_code="wake_failed")
    assert (failed.value.code, failed.value.message) == ("wake_failed", type(error).__name__)


@textless_errors
async def test_a_kind_s_build_that_raises(error: Exception, monkeypatch: pytest.MonkeyPatch) -> None:
    @asynccontextmanager
    async def scope(held: Any) -> AsyncIterator[None]:
        yield

    async def sources(template: Any) -> BuildSources:
        return BuildSources(owner="p-1", files=[])

    monkeypatch.setattr(workspace_build, "build_identity_scope", scope)
    monkeypatch.setattr(workspace_build, "refuse_unreached_build_sources", sources)
    monkeypatch.setattr(workspace_build, "_documents_built", _nothing)
    record = SimpleNamespace(built_version=None, agent_version=1, started_builds=[])
    world = _Held(monkeypatch, kind=SimpleNamespace(build=_raising_awaited(error)), record=record)
    with pytest.raises(StepFailedError) as failed:
        await workspace_build.build_workspace(world.holder, failure_code="open_failed", built_from=cast(Any, record))
    assert (failed.value.code, failed.value.message) == ("open_failed", type(error).__name__)


@textless_errors
async def test_a_fork_s_copy_that_raises(error: Exception) -> None:
    sandbox = SimpleNamespace(get_file=_raising_awaited(error))
    source, forked = (held_session(Hold("t-1"), sandbox=sandbox) for _ in range(2))
    with pytest.raises(StepFailedError) as failed:
        await forking._copy_workspace(source, forked)
    assert (failed.value.code, failed.value.message) == ("fork_failed", type(error).__name__)


async def test_a_fork_whose_opener_s_limits_are_refused(monkeypatch: pytest.MonkeyPatch) -> None:
    error = textless(PersonNotFoundError)
    monkeypatch.setattr(forking, "effective_limits", _raising_awaited(error))
    with pytest.raises(StepFailedError) as failed:
        await forking._refuse_network(held_session(Hold("t-1"), record=SimpleNamespace(owner="p-1")))
    assert (failed.value.code, failed.value.message) == ("fork_refused", type(error).__name__)


@textless_errors
async def test_a_read_of_the_way_hosts_that_raises(error: Exception, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(way_hosts, "_read_way_hosts", _raising_awaited(error))
    with pytest.raises(way_hosts.WayHostsUnreadError) as unread:
        await way_hosts.session_way_hosts(cast(Any, SimpleNamespace(signin_connector="acme")), "p-1")
    assert str(unread.value) == type(error).__name__


@pytest.mark.parametrize("refusal", [build_sources.RecordOutOfReachError, build_sources.RecordDisabledError])
async def test_a_build_source_s_refusal(refusal: type[OperationError], monkeypatch: pytest.MonkeyPatch) -> None:
    error = textless(refusal)
    monkeypatch.setattr(build_sources, "reached_build_sources", _raising_awaited(error))
    with pytest.raises(StepFailedError) as failed:
        await build_sources.refuse_unreached_build_sources(cast(Any, None))
    assert (failed.value.code, failed.value.message) == ("build_refused", type(error).__name__)


@textless_errors
async def test_a_kind_s_shutdown_that_raises(error: Exception) -> None:
    held = held_session(Hold("t-1"), kind=SimpleNamespace(shutdown=_raising_awaited(error)), sandbox=SimpleNamespace())
    assert await engine.shutdown_engine(held, cast(Any, None)) == type(error).__name__


async def test_a_credential_s_refusal(monkeypatch: pytest.MonkeyPatch) -> None:
    error = ConnectionRefusedByResolverError()
    monkeypatch.setattr(engine, "_resolve_into", _raising_awaited(error))
    with pytest.raises(CredentialUnresolvedError) as unresolved:
        await engine.resolve_credentials(held_session(Hold("t-1")), cast(Any, None))
    assert str(unresolved.value) == "ConnectionRefusedByResolverError"


async def test_a_refresh_s_refusal_is_the_session_s_error(monkeypatch: pytest.MonkeyPatch) -> None:
    written: list[tuple[int, str, str]] = []

    async def write_error(held: Any, number: int, code: str, message: str) -> None:
        written.append((number, code, message))

    monkeypatch.setattr(engine, "bound_session_identity", _nothing)
    monkeypatch.setattr(engine, "resolve_credentials", _raising_awaited(CredentialUnresolvedError()))
    monkeypatch.setattr(engine, "write_error", write_error)
    await engine.refresh_credentials(held_session(Hold("t-1")), cast(Any, None))
    assert written == [(0, CREDENTIAL_UNRESOLVED, "CredentialUnresolvedError")]


@textless_errors
async def test_a_kind_call_that_raises_outside_a_turn(error: Exception, monkeypatch: pytest.MonkeyPatch) -> None:
    written: list[tuple[str, str]] = []

    async def write_kind_failure(held: Any, write: Any, code: str, message: str, ending: Any) -> bool:
        written.append((code, message))
        return True

    monkeypatch.setattr(failure, "write_kind_failure", write_kind_failure)
    world = _Held(monkeypatch)
    assert await failure.fails_under(world.held, "start_failed", failure.nothing_more)(error) is True
    assert written == [("start_failed", type(error).__name__)]


@textless_errors
@pytest.mark.parametrize("end", ["expire", "close", "sleep", "remove"])
async def test_an_end_that_raises_leaves_its_error(error: Exception, end: str, monkeypatch: pytest.MonkeyPatch) -> None:
    written: list[tuple[str, str]] = []

    async def leave_unapplied(held: Any, command: Any, code: str, message: str) -> None:
        written.append((code, message))

    async def write_error(held: Any, number: int, code: str, message: str) -> None:
        written.append((code, message))

    async def yes(*args: Any) -> bool:
        return True

    monkeypatch.setattr(endings, "leave_unapplied", leave_unapplied)
    monkeypatch.setattr(endings, "write_error", write_error)
    monkeypatch.setattr(endings, "open_work_refusal", lambda record, *, closing: None)
    monkeypatch.setattr(endings, "close_open_work", _nothing)
    monkeypatch.setattr(endings, "is_idle", yes)
    monkeypatch.setattr(endings, "running_handle", yes)
    for step in ("_shutdown_at_end", "shutdown_engine_between_turns"):
        monkeypatch.setattr(endings, step, _raising_awaited(error))
    record = SimpleNamespace(state="expired" if end == "remove" else "idle", removal_at=0)
    world = _Held(monkeypatch, kind=SimpleNamespace(remove=_raising_awaited(error)), record=record)

    async def now() -> int:
        return 1

    @asynccontextmanager
    async def fenced(held: HeldSession) -> AsyncIterator[Any]:
        yield SimpleNamespace(take=_nothing, done=_nothing, set=_nothing, now=now)

    monkeypatch.setattr(HeldSession, "fenced", fenced)
    command = SimpleNamespace(id=1, payload={}, taken_at=None)
    await getattr(endings, f"execute_{end}")(world.holder, command)
    assert written == [(f"{end}_failed", type(error).__name__)]


def _turn_failures(monkeypatch: pytest.MonkeyPatch) -> list[tuple[str, str]]:
    written: list[tuple[str, str]] = []

    async def write_turn_failure(holder: Any, turn: Any, code: str, message: str) -> None:
        written.append((code, message))

    monkeypatch.setattr(turns, "write_turn_failure", write_turn_failure)
    return written


@textless_errors
async def test_a_step_that_raises_before_the_kind_s_turn(error: Exception, monkeypatch: pytest.MonkeyPatch) -> None:
    written = _turn_failures(monkeypatch)
    monkeypatch.setattr(turns, "end_turn", _nothing)
    await turns._end_failed_before_kind(
        Holder(held_session(Hold("t-1"))), running_turn(input_id="in-1", door="api"), error
    )
    assert written == [("turn_failed", type(error).__name__)]


async def test_a_turn_s_binding_update_that_fails(monkeypatch: pytest.MonkeyPatch) -> None:
    written = _turn_failures(monkeypatch)
    monkeypatch.setattr(turns, "end_turn_binding", _raising_awaited(InputBindingError()))
    monkeypatch.setattr(turns, "write_turn_end", _nothing)
    await turns.end_turn(Holder(held_session(Hold("t-1"))), running_turn(input_id="in-1", door="api"), usage=None)
    assert written == [("state_binding_failed", "InputBindingError")]


async def test_a_turn_s_credentials_that_are_refused(monkeypatch: pytest.MonkeyPatch) -> None:
    unapplied: list[tuple[str, str]] = []

    def command_unapplied(command: Any, token: str, code: str, message: str, *, done: bool) -> Any:
        unapplied.append((code, message))
        return _nothing

    monkeypatch.setattr(turns, "resolve_credentials", _raising_awaited(CredentialUnresolvedError()))
    monkeypatch.setattr(turns, "command_unapplied", command_unapplied)
    step = cast(EngineStep, SimpleNamespace(end=_nothing, taken_at_engine_end=False))
    refusal = await turns.credentials_for_turn(
        Holder(held_session(Hold("t-1"))), cast(Any, None), None, step, failure.nothing_more
    )
    assert refusal == "CredentialUnresolvedError"
    assert unapplied == [(CREDENTIAL_UNRESOLVED, "CredentialUnresolvedError")]


async def test_a_bridge_call_whose_turn_cannot_be_bound() -> None:
    async def bind() -> TurnBind:
        raise ActRefusedError

    acting = ActingTurn(session_id="s", number=1, run_id="r", template="t", bind=bind, child_ended=lambda task: None)
    bridge = SessionBridge(acting, asker=no_asker, logged_result=_nothing, write_event=_nothing, write_end=_nothing)
    made = cast(Any, SimpleNamespace(name="notes", call_id="c-1"))
    result = await bridge._dispatch(made, {}, cast(Any, None))
    assert (result.ok, result.error) == (False, "ActRefusedError")


@textless_errors
async def test_an_input_s_binding_that_raises(error: Exception, monkeypatch: pytest.MonkeyPatch) -> None:
    context = StateContext(door="api", candidates=None, thread=None, run=None)
    monkeypatch.setattr(input_binding, "_binding_door", lambda context: "assistant")
    monkeypatch.setattr(input_binding, "door_run", _raising(error))
    monkeypatch.setattr(input_binding, "apply_binding_updates", _raising_awaited(error))
    shaped = input_binding.ShapedInput(text="hi")
    binding = input_binding.StateBinding.model_construct(states=[])
    with pytest.raises(InputBindingError) as injected:
        await input_binding.bind_input(cast(Any, None), binding, context, shaped, owner="alice")
    assert str(injected.value) == f"state binding injection failed: {type(error).__name__}"
    bound = input_binding.BoundInput(input_binding.InputBinding(attaches=[], state_context=context), shaped)
    with pytest.raises(InputBindingError) as updated:
        await bound.apply_updates(cast(Any, None), None, input_id="in-1", answers_reply=True)
    assert str(updated.value) == f"state binding update failed: {type(error).__name__}"


@textless_errors
def test_a_state_lifetime_s_declaration_that_raises(error: Exception) -> None:
    kind = cast(Any, SimpleNamespace(name="neutral", state_lifetime_seconds=_raising(error)))
    with pytest.raises(kind_reads.KindDeclarationError) as refused:
        kind_reads.read_state_lifetime(kind)
    assert str(refused.value) == f"agent kind neutral declares no valid state lifetime: {type(error).__name__}"
