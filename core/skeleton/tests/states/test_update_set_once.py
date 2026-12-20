"""A state binding's update set applied again under its run's scope evaluates nothing.

Driven through the doors that apply one at least once (a bare end's delivery, a settled end, a session input's turn)
over the real store on the in-memory Postgres.
"""

from __future__ import annotations

from types import SimpleNamespace
from typing import Any

import pytest
from tai42_contract.app import tai42_app
from tai42_contract.interactions import DeliveryAddress
from tai42_contract.states import (
    AttachBody,
    StateBinding,
    StateContext,
    StateDeclaration,
    StateSubject,
    StateTemplateDocument,
    StateUpdate,
    SubjectCandidates,
)
from tai42_contract.states.errors import ValueValidationError
from tai42_contract.template import TemplatedText

from tai42_skeleton.interactions import InteractionStore
from tai42_skeleton.interactions.delivery_ladder import deliver_run_outcome
from tai42_skeleton.interactions.run_end import answering_run, settle_run_end
from tai42_skeleton.sessions.input_binding import BoundInput, InputBinding
from tai42_skeleton.sessions.input_shaping import ShapedInput
from tai42_skeleton.states.context import state_context
from tai42_skeleton.states.service import StatesService
from tai42_skeleton.tools import state_binding
from tai42_skeleton.tools.state_binding import apply_binding_updates, deferred_binding_scope

from ._update_sets import (
    CLOSE_PROGRAM,
    CLOSING,
    RECORD_SCHEMA,
    close_then_reopen,
    closing,
    fail_next_insert,
    fail_next_transaction_at_its_end,
    updates_of,
)
from .conftest import FakeStatesPg
from .fake_service_store import binding_app

pytestmark = pytest.mark.usefixtures("door_context")

_SUBJECT = StateSubject(target_kind="agent", target_name="a", kind="thread", key="t1")
_TEMPLATE = StateTemplateDocument.model_validate(
    {
        "name": "closer",
        "schema": RECORD_SCHEMA,
        "template_jq": {
            "close": {
                "purpose": "update",
                "writes": [["closed"]],
                "jq": {
                    "content": 'if .closed then error("closed already") '
                    'else [{op: "set", path: ["closed"], value: true}] end'
                },
            },
            "settle": {
                "purpose": "update",
                "params": ["status"],
                "writes": [["closed"]],
                "jq": {"content": '[{op: "set", path: ["closed"], value: ($input.status == "delivered")}]'},
            },
        },
    }
)
_CLOSING_TEMPLATE = updates_of("notes", StateUpdate(template_jq="close"))


@pytest.fixture
async def notes(pg_svc: StatesService, monkeypatch: pytest.MonkeyPatch) -> StatesService:
    """The service with ``notes`` declared, served as the process app's states."""
    await pg_svc.put_declaration(
        StateDeclaration(
            name="notes", schema={"type": "object"}, subject_kinds=["thread"], default_subject_kind="thread"
        )
    )
    await pg_svc.put_template(_TEMPLATE, replace=False)
    await pg_svc.attach("notes", "closer", AttachBody(path=[]))
    monkeypatch.setattr("tai42_skeleton.app.instance.build_app", lambda: binding_app(pg_svc))
    return pg_svc


@pytest.fixture
def evaluations(monkeypatch: pytest.MonkeyPatch) -> list[str]:
    """Every evaluation of the closing program the binding runtime makes."""
    evaluated: list[str] = []
    run_jq_first = state_binding.run_jq_first

    async def _counted(program: str, *args: Any, **kwargs: Any) -> Any:
        if program == CLOSE_PROGRAM:
            evaluated.append(program)
        return await run_jq_first(program, *args, **kwargs)

    monkeypatch.setattr(state_binding, "run_jq_first", _counted)
    return evaluated


async def _record(svc: StatesService) -> dict[str, Any] | None:
    record = await svc.read("notes", _SUBJECT)
    return None if record is None else record.data


async def _apply(svc: StatesService, binding: StateBinding, *, scope: str | None = "run-1") -> None:
    await apply_binding_updates(binding_app(svc), binding, {}, "done", "door-1", idempotency_scope=scope)


class _AddressDownOnce:
    """The tools facet of an address that fails its first fire and takes every later one."""

    def __init__(self) -> None:
        self.told: list[Any] = []
        self._down = True

    async def run_tool(self, key: str, arguments: dict[str, Any]) -> None:
        if self._down:
            self._down = False
            raise ConnectionError("address down")
        self.told.append(arguments["result"])


async def _deliver(binding: StateBinding) -> None:
    await deliver_run_outcome(
        InteractionStore("t"),
        interaction_id="iid-1",
        result="done",
        delivery=DeliveryAddress(tool="deliver_tool", context=None),
        run_delivery_id="rd-1",
        candidates=None,
        deferred_binding=binding,
        run_input={},
        door_id="door-1",
    )


async def _deliver_past_a_failed_fire(binding: StateBinding, monkeypatch: pytest.MonkeyPatch) -> list[Any]:
    """What the address is told once its first fire failed and the end was delivered again."""
    address = _AddressDownOnce()
    monkeypatch.setattr(tai42_app, "_impl", SimpleNamespace(tools=address, storage=tai42_app.storage))
    with pytest.raises(ConnectionError, match="address down"):
        await _deliver(binding)
    await _deliver(binding)
    return address.told


async def test_a_bare_end_is_delivered_after_a_failed_fire_its_updates_evaluated_once(
    notes: StatesService, states_pg: FakeStatesPg, evaluations: list[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    assert await _deliver_past_a_failed_fire(closing("notes"), monkeypatch) == ["done"]
    assert (await _record(notes), len(states_pg.writes), len(evaluations)) == ({"closed": True}, 1, 1)


async def test_a_template_s_program_is_evaluated_once_across_a_redelivery(
    notes: StatesService, states_pg: FakeStatesPg, monkeypatch: pytest.MonkeyPatch
) -> None:
    assert await _deliver_past_a_failed_fire(_CLOSING_TEMPLATE, monkeypatch) == ["done"]
    assert (await _record(notes), len(states_pg.writes)) == ({"closed": True}, 1)


async def test_an_end_settled_again_is_the_same_end_its_updates_evaluated_once(
    notes: StatesService, states_pg: FakeStatesPg, evaluations: list[str]
) -> None:
    async def settled() -> Any:
        with answering_run("rd-1"), deferred_binding_scope(closing("notes"), {}, "door-1"):
            return await settle_run_end("done")

    assert [await settled(), await settled()] == ["done", "done"]
    assert (await _record(notes), len(states_pg.writes), len(evaluations)) == ({"closed": True}, 1, 1)


async def test_an_update_that_wrote_nothing_writes_nothing_when_the_set_is_applied_again(notes: StatesService) -> None:
    await _apply(notes, close_then_reopen("notes"))
    await _apply(notes, close_then_reopen("notes"))

    assert await _record(notes) == {"closed": True}


async def test_a_set_no_attach_engages_for_is_recorded_too(notes: StatesService, states_pg: FakeStatesPg) -> None:
    skipped = StateBinding(
        states=[
            attach.model_copy(update={"scope_expr": TemplatedText(content="false")})
            for attach in closing("notes").states
        ]
    )
    await _apply(notes, skipped)
    assert (states_pg.outbox, len(states_pg.applied_ops)) == ({}, 1)

    await _apply(notes, closing("notes"))
    assert await _record(notes) is None


async def test_a_set_whose_save_is_refused_is_evaluated_again(
    notes: StatesService, evaluations: list[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    fail_next_insert(notes, monkeypatch)
    with pytest.raises(ConnectionError, match="refused"):
        await _apply(notes, closing("notes"))
    assert await _record(notes) is None

    await _apply(notes, closing("notes"))
    await _apply(notes, closing("notes"))

    assert (await _record(notes), len(evaluations)) == ({"closed": True}, 2)


async def test_a_set_staged_in_a_discarded_unit_is_evaluated_again(
    notes: StatesService, evaluations: list[str]
) -> None:
    async with notes.open_unit() as unit:
        await _apply(notes, closing("notes"))
        await unit.discard()
    assert await _record(notes) is None

    await _apply(notes, closing("notes"))
    await _apply(notes, closing("notes"))

    assert (await _record(notes), len(evaluations)) == ({"closed": True}, 2)


async def test_a_set_staged_in_the_unit_in_force_is_not_evaluated_again(
    notes: StatesService, evaluations: list[str]
) -> None:
    async with notes.open_unit() as unit:
        await _apply(notes, closing("notes"))
        await _apply(notes, closing("notes"))
        await unit.commit()
    await _apply(notes, closing("notes"))

    assert (await _record(notes), len(evaluations)) == ({"closed": True}, 1)


async def test_a_set_its_unit_refuses_is_evaluated_again_in_that_unit(
    notes: StatesService, evaluations: list[str]
) -> None:
    refused = updates_of(
        "notes", CLOSING, StateUpdate(jq=TemplatedText(content='[{op: "set", path: ["closed"], value: 3}]'))
    )
    async with notes.open_unit() as unit:
        with pytest.raises(ValueValidationError):
            await _apply(notes, refused)
        await _apply(notes, closing("notes"))
        await unit.commit()
    await _apply(notes, closing("notes"))

    assert (await _record(notes), len(evaluations)) == ({"closed": True}, 2)


async def test_a_set_held_whole_for_the_reply_is_held_once(notes: StatesService, states_pg: FakeStatesPg) -> None:
    held = updates_of("notes", StateUpdate(template_jq="settle", on="outcome"))
    turn = StateContext(
        door="api:tools", candidates=SubjectCandidates(target_kind="agent", target_name="a"), thread=None, turn_id="m1"
    )
    with state_context(turn):
        await _apply(notes, held)
        await _apply(notes, held)

    assert [row["status"] for row in states_pg.outbox.values()] == ["awaiting_outcome"]


async def test_a_save_lost_before_its_commit_leaves_no_key(
    notes: StatesService, states_pg: FakeStatesPg, monkeypatch: pytest.MonkeyPatch
) -> None:
    fail_next_transaction_at_its_end(notes, monkeypatch)
    with pytest.raises(ConnectionError, match="lost before the commit"):
        await _apply(notes, closing("notes"))
    assert (states_pg.outbox, states_pg.applied_ops) == ({}, {})

    await _apply(notes, closing("notes"))
    assert await _record(notes) == {"closed": True}


async def test_an_input_s_updates_applied_again_under_it_are_evaluated_once(
    notes: StatesService, states_pg: FakeStatesPg, evaluations: list[str]
) -> None:
    context = StateContext(
        door="hook", candidates=SubjectCandidates(target_kind="agent", target_name="helper"), thread=None
    )
    bound = BoundInput(InputBinding(state_binding=closing("notes"), state_context=context), ShapedInput(text="hi"))

    for _ in range(2):
        await bound.apply_updates(binding_app(notes), "done", input_id="in-1", answers_reply=True)

    assert (await _record(notes), len(states_pg.writes), len(evaluations)) == ({"closed": True}, 1, 1)


async def test_a_live_apply_has_no_scope_and_is_evaluated_each_time(notes: StatesService) -> None:
    await _apply(notes, close_then_reopen("notes"), scope=None)
    await _apply(notes, close_then_reopen("notes"), scope=None)

    assert await _record(notes) == {"closed": True, "reopened": True}
