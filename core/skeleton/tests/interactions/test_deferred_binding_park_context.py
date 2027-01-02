"""A parked run's deferred updates go to the record its binding was settled on where the run started.

A door binding may leave its subject to the ambient context: an omitted ``subject_expr`` takes the
state's default-kind candidate, a bare key string takes the ambient target. The run's start settles it
under the context of its door; the run's real terminal applies the deferred updates to that record on
every end path with no live receiver — the detached resume an answer fires, and the give-up of an
abandoned park — so the update lands once on the park's subject and the reply is delivered.
"""

from __future__ import annotations

from contextlib import asynccontextmanager
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from typing import Any

import pytest
from tai42_contract.app import tai42_app
from tai42_contract.interactions import (
    PARK_COMPLETION_SUCCEEDED,
    AnswerFormat,
    DeferredBinding,
    InteractionRequest,
    InteractionResponse,
)
from tai42_contract.states import (
    StateAttach,
    StateBinding,
    StateContext,
    StateSubject,
    StateUpdate,
    SubjectCandidates,
)
from tai42_contract.template import TemplatedText
from tai42_contract.tools import DeliveryAddress
from tai42_kit.interactions.park_drivers import ParkGiveUpFailure

from tai42_skeleton.app import instance as app_instance
from tai42_skeleton.authz.execution_identity import reset_execution_identity, set_execution_identity
from tai42_skeleton.authz.identity import CallerIdentity
from tai42_skeleton.interactions import continuation as continuation_module
from tai42_skeleton.interactions import continuation_dispatch as continuation_dispatch_module
from tai42_skeleton.interactions import continuation_frame, giveup_delivery
from tai42_skeleton.interactions.run_completion import run_completion_id
from tai42_skeleton.states.context import current_state_context, state_context
from tai42_skeleton.tools.state_binding import apply_binding_injections, run_attaches

from .._interactions_store import configure_interactions_store
from ..tools._fake_states_facet import FakeStates, fake_app
from ._continuation_support import await_continuation_tasks, make_wired, owe_continuation
from ._neutral_driver import neutral_driver, park_seams
from .test_park_deferred_binding import _seed_ticket, _terminal_stub

_PARK_CONTEXT = StateContext(
    door="api:conversations-messages",
    candidates=SubjectCandidates(target_kind="agent", target_name="a", by_kind={}),
    thread="t1",
)
_PARK_SUBJECT = StateSubject(target_kind="agent", target_name="a", kind="thread", key="t1")
_LAST_UPDATE = StateUpdate(jq=TemplatedText(content='[{op: "set", path: ["last"], value: .ok}]'))
_ADDRESS = DeliveryAddress(tool="door_address", context=None)

# The subject forms that read the ambient context: omitted, and a bare key string.
_AMBIENT_SUBJECTS = pytest.mark.parametrize(
    "subject_expr", [None, TemplatedText(content='"t1"')], ids=["omitted-subject", "bare-key-subject"]
)


class _AmbientStates(FakeStates):
    """The binding runtime's states facet whose ambient context is the one in scope at the call."""

    def context(self) -> StateContext | None:
        return current_state_context()


class _Tools:
    """A ``run_tool`` fake recording each dispatch; the run's delivery address answers ``None``."""

    def __init__(self) -> None:
        self.calls: list[dict[str, Any]] = []

    async def run_tool(self, key: str, arguments: dict[str, Any], *, offload_sync: bool = False, continues_chain=None):
        self.calls.append({"key": key, "arguments": dict(arguments)})
        return None


@pytest.fixture(autouse=True)
def _interactions_store_configured(monkeypatch: pytest.MonkeyPatch) -> None:
    configure_interactions_store(monkeypatch)


pytestmark = pytest.mark.usefixtures("park_drivers_isolated")


@pytest.fixture
def wired(monkeypatch: pytest.MonkeyPatch, fake_redis: Any, fake_client_ctx: Any) -> SimpleNamespace:
    return make_wired(monkeypatch, fake_redis, fake_client_ctx)


@pytest.fixture
def tools(monkeypatch: pytest.MonkeyPatch) -> _Tools:
    fake = _Tools()
    monkeypatch.setattr(tai42_app, "_impl", SimpleNamespace(tools=fake, interactions=park_seams()))
    return fake


@pytest.fixture
def states(monkeypatch: pytest.MonkeyPatch) -> _AmbientStates:
    fake = _AmbientStates(record={})
    monkeypatch.setattr(app_instance, "_app", fake_app(fake))
    return fake


@pytest.fixture(autouse=True)
def _bind_identity(monkeypatch: pytest.MonkeyPatch) -> None:
    @asynccontextmanager
    async def _bind(identity: str, *, bound_fingerprint: str, door: str, owner: str | None):
        token = set_execution_identity(CallerIdentity(user_id=identity))
        try:
            yield
        finally:
            reset_execution_identity(token)

    monkeypatch.setattr(continuation_frame, "bind_execution_identity", _bind)


async def _parked_request(subject_expr: TemplatedText | None) -> InteractionRequest:
    now = datetime.now(UTC)
    binding = StateBinding(states=[StateAttach(state="status", subject_expr=subject_expr, updates=[_LAST_UPDATE])])
    run_input: dict[str, Any] = {"user_message": "hi"}
    with state_context(_PARK_CONTEXT):
        attaches = await apply_binding_injections(
            fake_app(_AmbientStates(record={})), run_attaches(binding, owner="alice"), run_input
        )
    return InteractionRequest(
        interaction_id="iid-p",
        group_id="gp",
        question="?",
        answer_format=AnswerFormat.TEXT,
        reply_to="reply:iid-p",
        created_at=now,
        timeout_at=now + timedelta(hours=1),
        mode="async",
        continuation_tool="resume_tool",
        continuation_identity="svc-key",
        expiry_at=now + timedelta(hours=1),
        run_delivery_id="rd-p",
        delivery=_ADDRESS,
        continuation_state_context=_PARK_CONTEXT,
        deferred_binding=DeferredBinding(
            attaches=attaches, run_input=run_input, door_id="door-1", run_delivery_id="rd-p"
        ),
    )


def _assert_applied_once_and_delivered(states: _AmbientStates, tools: _Tools) -> None:
    ((_state, subject, ops, _op_id, _origin),) = states.apply_calls
    assert subject == _PARK_SUBJECT
    assert ops == [{"op": "set", "path": ["last"], "value": 7}]
    (fire,) = [call["arguments"] for call in tools.calls if call["key"] == "door_address"]
    assert fire["status"] == PARK_COMPLETION_SUCCEEDED
    assert fire["result"] == {"ok": 7}
    assert fire["completion_id"] == run_completion_id("rd-p")


@_AMBIENT_SUBJECTS
async def test_a_detached_resume_applies_the_update_to_the_record_of_the_runs_start(
    wired, monkeypatch, tools, states, subject_expr
) -> None:
    monkeypatch.setattr(continuation_module, "_run_continuation", _terminal_stub({"ok": 7}))
    await _seed_ticket(wired, "iid-p")
    response = InteractionResponse(
        interaction_id="iid-p", answer="go", answered_by="u-1", answered_at=datetime.now(UTC)
    )

    continuation_dispatch_module.dispatch_continuation(
        wired.store, await _parked_request(subject_expr), "fp-1", response
    )
    await await_continuation_tasks()

    _assert_applied_once_and_delivered(states, tools)


@_AMBIENT_SUBJECTS
async def test_a_give_up_applies_the_update_to_the_record_of_the_runs_start(wired, tools, states, subject_expr) -> None:
    async def _give_up(interaction_id: str, failure: ParkGiveUpFailure) -> Any:
        return {"ok": 7}

    await neutral_driver(give_up_with=_give_up).park("iid-p")

    await giveup_delivery.deliver_park_giveup(
        wired.store, await owe_continuation(wired, await _parked_request(subject_expr)), at_bound=False
    )

    _assert_applied_once_and_delivered(states, tools)


async def test_a_detached_resume_keeps_the_park_turns_held_writes_where_they_are(wired, monkeypatch, tools, states):
    # Only a live resume from another turn moves the held writes; a detached resume runs under the
    # park's own turn, so the park turn's record of the run's answer settles them.
    from tai42_skeleton.interactions import park_turn_writes
    from tai42_skeleton.states.outbox import outcome as outcome_module

    moved: list[tuple[str, str]] = []

    async def _rekey(from_turn: str, to_turn: str) -> int:
        moved.append((from_turn, to_turn))
        return 0

    monkeypatch.setattr(outcome_module, "rekey_outcome_writes", _rekey)
    monkeypatch.setattr(park_turn_writes, "rekey_outcome_writes", _rekey)
    monkeypatch.setattr(continuation_module, "_run_continuation", _terminal_stub({"ok": 7}))
    await _seed_ticket(wired, "iid-p")
    request = (await _parked_request(None)).model_copy(
        update={"continuation_state_context": _PARK_CONTEXT.model_copy(update={"turn_id": "t-park"})}
    )
    response = InteractionResponse(
        interaction_id="iid-p", answer="go", answered_by="u-1", answered_at=datetime.now(UTC)
    )

    continuation_dispatch_module.dispatch_continuation(wired.store, request, "fp-1", response)
    await await_continuation_tasks()

    _assert_applied_once_and_delivered(states, tools)
    assert moved == []
