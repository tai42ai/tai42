"""A settled end's update set is written once, by the delivery whose key lands, whatever else is under way.

Each test runs over the store on the in-memory Postgres and on a real database. There a save's dispatch is held back
until the test settles it, so a set is applied again while its save still waits.
"""

from __future__ import annotations

import asyncio
import uuid
from collections.abc import AsyncIterator, Awaitable, Callable
from contextlib import nullcontext
from dataclasses import dataclass
from typing import Any

import pytest
from tai42_contract.ownership import HeldNameGoneError
from tai42_contract.states import AttachBody, StateBinding, StateTemplateDocument, StateUpdate
from tai42_contract.states.errors import ValueValidationError
from tai42_contract.states.models import (
    StateBatchWrite,
    StateContext,
    StateDeclaration,
    StateSubject,
    SubjectCandidates,
    WriteOrigin,
)
from tai42_contract.template import TemplatedText
from tai42_kit.time_testing import WAIT_TIMEOUT_S, park_until, poll_until, wait_reached
from tai42_kit.utils.data.jq_errors import JqEvaluationError

from tai42_skeleton.sessions.input_binding import BoundInput, InputBinding, InputBindingError
from tai42_skeleton.sessions.input_shaping import ShapedInput
from tai42_skeleton.states.outbox import enqueue as enqueue_mod
from tai42_skeleton.states.outbox import outcome as outcome_mod
from tai42_skeleton.states.outbox.apply import apply_row
from tai42_skeleton.states.service.service import StatesService
from tai42_skeleton.tools.state_binding import apply_binding_updates, close_update_set

from ..._fakes.caller_identity import deployment_caller
from ..._fakes.settled_attaches import settled
from ..._held_door import held_door
from .._update_sets import (
    close_then_reopen,
    closing,
    fail_next_insert,
    fail_next_transaction_at_its_end,
    updates_of,
)
from ..conftest import FakeStatesPg
from ..fake_service_store import binding_app
from .conftest import _TURN_DOOR, OutboxBed, execute, new_turn, on_turn

pytestmark = pytest.mark.usefixtures("states_fake_app_bound", "door_context")

_SUBJECT = StateSubject(target_kind="agent", target_name="a", kind="thread", key="t1")

#: Writes ``first`` for the end ``"a"`` and ``second`` for the end ``"b"``, no operation for the other.
_BY_END = [
    StateUpdate(
        jq=TemplatedText(content=f'if . == "{end}" then [{{op: "set", path: ["{name}"], value: true}}] else [] end')
    )
    for end, name in (("a", "first"), ("b", "second"))
]
_HELD = StateUpdate(template_jq="mark", adapter=TemplatedText(content='{label: "asked"}'), on="outcome")


@dataclass(frozen=True)
class _Store:
    """A declared state over one of the two databases, and what a test reads of it."""

    svc: StatesService
    state: str
    memory: FakeStatesPg | None = None
    bed: OutboxBed | None = None

    async def settle(self) -> None:
        """Apply every save held back."""
        for row_id, _records, _calls in self.bed.held if self.bed is not None else ():
            await apply_row(self.svc, row_id)

    async def record(self) -> dict[str, Any] | None:
        await self.settle()
        record = await self.svc.read(self.state, _SUBJECT)
        return None if record is None else record.data

    async def statuses(self) -> list[str]:
        """The status of every outbox row on the state, oldest first."""
        if self.memory is not None:
            return [row["status"] for _id, row in sorted(self.memory.outbox.items())]
        rows = await execute(
            "SELECT status FROM state_outbox WHERE states @> ARRAY[%s]::text[] ORDER BY id", (self.state,)
        )
        return [row[0] for row in rows]

    async def writes(self) -> int:
        """The number of writes the record took."""
        if self.memory is not None:
            return len(self.memory.writes)
        return (await execute("SELECT count(*) FROM state_writes WHERE state = %s", (self.state,)))[0][0]

    async def keys(self, scope: str) -> list[str]:
        """The ledger's keys under ``scope``."""
        if self.memory is not None:
            return [key[-1] for key in self.memory.applied_ops if scope in key[-1]]
        return [
            row[0] for row in await execute("SELECT op_id FROM state_applied_ops WHERE op_id LIKE %s", (f"%{scope}%",))
        ]


@pytest.fixture
async def in_memory(pg_svc: StatesService, states_pg: FakeStatesPg) -> AsyncIterator[_Store]:
    """A state on the in-memory Postgres with the ``marks`` bed's ``mark`` program."""
    with deployment_caller():
        await pg_svc.put_declaration(
            StateDeclaration(
                name="notes", schema={"type": "object"}, subject_kinds=["thread"], default_subject_kind="thread"
            )
        )
    with deployment_caller():
        await pg_svc.put_template(
            StateTemplateDocument.model_validate(
                {
                    "name": "marker",
                    "schema": {"type": "object", "properties": {"note": {"type": "string"}}},
                    "template_jq": {
                        "mark": {
                            "purpose": "update",
                            "params": ["label", "status"],
                            "writes": [["note"]],
                            "jq": {
                                "content": '[{op: "set", path: ["note"], value: ($input.label + ":" + $input.status)}]'
                            },
                        }
                    },
                }
            ),
            replace=False,
        )
    await pg_svc.attach("notes", "marker", AttachBody(path=["m"]))
    with held_door(_TURN_DOOR):
        yield _Store(pg_svc, "notes", memory=states_pg)


@pytest.fixture
async def on_postgres(marks: OutboxBed) -> _Store:
    return _Store(marks.svc, marks.state, bed=marks)


@pytest.fixture(params=["in_memory", pytest.param("on_postgres", marks=pytest.mark.integration)])
def store(request: pytest.FixtureRequest) -> _Store:
    return request.getfixturevalue(request.param)


@pytest.fixture
async def scope(request: pytest.FixtureRequest) -> AsyncIterator[str]:
    """A run's scope no other test applies under; its ledger rows go with the test."""
    scope = f"run-{uuid.uuid4().hex[:12]}"
    yield scope
    if request.node.get_closest_marker("integration") is not None:
        await execute("DELETE FROM state_applied_ops WHERE op_id LIKE %s", (f"%{scope}%",))


async def _apply(store: _Store, binding: StateBinding, scope: str | None, end: str = "done") -> None:
    await apply_binding_updates(binding_app(store.svc), settled(binding), {}, end, "door-1", idempotency_scope=scope)


def _overtake_next_check(store: _Store, monkeypatch: pytest.MonkeyPatch, other: Callable[[], Awaitable[None]]) -> None:
    """Run ``other`` whole once the next delivery has asked for its set's key, before it evaluates."""
    check = store.svc.write_set_recorded

    async def _overtaken(set_key: str) -> bool:
        monkeypatch.setattr(store.svc, "write_set_recorded", check)
        recorded = await check(set_key)
        await other()
        return recorded

    monkeypatch.setattr(store.svc, "write_set_recorded", _overtaken)


async def _apply_side_by_side(monkeypatch: pytest.MonkeyPatch, *deliveries: Awaitable[None]) -> None:
    """Run ``deliveries`` at once, none beginning its save before every one has evaluated its set."""
    insert = enqueue_mod.insert_pending_save
    evaluated = asyncio.Barrier(len(deliveries))

    async def _together(*args: Any, **kwargs: Any) -> Any:
        await asyncio.wait_for(evaluated.wait(), WAIT_TIMEOUT_S)
        return await insert(*args, **kwargs)

    monkeypatch.setattr(enqueue_mod, "insert_pending_save", _together)
    async with asyncio.timeout(WAIT_TIMEOUT_S):
        await asyncio.gather(*deliveries)
    monkeypatch.setattr(enqueue_mod, "insert_pending_save", insert)


async def test_a_set_is_recorded_with_its_save_and_a_repeat_writes_nothing(store: _Store, scope: str) -> None:
    await _apply(store, closing(store.state), scope)
    assert len(await store.keys(scope)) == 1

    await _apply(store, closing(store.state), scope)

    assert (await store.record(), await store.writes()) == ({"closed": True}, 1)


async def test_an_update_that_wrote_nothing_writes_nothing_when_the_set_is_applied_again(
    store: _Store, scope: str
) -> None:
    await _apply(store, close_then_reopen(store.state), scope)
    await store.settle()

    await _apply(store, close_then_reopen(store.state), scope)

    assert (await store.record(), await store.writes()) == ({"closed": True}, 1)


async def test_a_delivery_overtaken_before_it_evaluates_writes_nothing(
    store: _Store, scope: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    async def _first() -> None:
        await _apply(store, close_then_reopen(store.state), scope)
        await store.settle()

    _overtake_next_check(store, monkeypatch, _first)
    await _apply(store, close_then_reopen(store.state), scope)

    assert (await store.record(), await store.writes()) == ({"closed": True}, 1)


async def test_of_two_ends_evaluated_side_by_side_one_whole_set_is_written(
    store: _Store, scope: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    binding = updates_of(store.state, *_BY_END)

    await _apply_side_by_side(
        monkeypatch, _apply(store, binding, scope, end="a"), _apply(store, binding, scope, end="b")
    )

    if store.bed is not None:
        assert await store.statuses() == ["pending"]
    assert await store.record() in ({"first": True}, {"second": True})
    assert (await store.writes(), len(await store.keys(scope))) == (1, 1)


async def test_an_overtaken_delivery_whose_program_refuses_the_written_record_goes_on(
    store: _Store, scope: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    async def _first() -> None:
        await _apply(store, closing(store.state), scope)
        await store.settle()

    _overtake_next_check(store, monkeypatch, _first)
    await _apply(store, closing(store.state), scope)

    assert (await store.record(), await store.writes()) == ({"closed": True}, 1)


async def test_a_program_that_refuses_the_record_raises_where_no_set_is_recorded(store: _Store, scope: str) -> None:
    await _apply(store, closing(store.state), f"{scope}-other")
    await store.settle()

    with pytest.raises(JqEvaluationError, match="closed already"):
        await _apply(store, closing(store.state), scope)

    assert [key for key in await store.keys(scope) if "-other" not in key] == []


async def test_a_set_applied_inside_a_unit_is_written_once_though_the_unit_is_discarded(
    store: _Store, scope: str
) -> None:
    async with store.svc.open_unit() as unit:
        await _apply(store, closing(store.state), scope)
        await _apply(store, closing(store.state), scope)
        await unit.discard()
    assert (await store.record(), await store.writes()) == ({"closed": True}, 1)

    await _apply(store, closing(store.state), scope)

    assert (await store.record(), await store.writes()) == ({"closed": True}, 1)


async def test_a_set_applied_inside_a_unit_reads_the_committed_record_and_both_writes_land(
    store: _Store, scope: str
) -> None:
    binding = updates_of(
        store.state,
        StateUpdate(jq=TemplatedText(content='[{op: "set", path: ["seen"], value: ($record | has("caller"))}]')),
    )
    async with store.svc.open_unit() as unit:
        await unit.stage(
            [
                StateBatchWrite(
                    state=store.state,
                    subject=_SUBJECT,
                    ops=[{"op": "set", "path": ["caller"], "value": True}],
                    origin=WriteOrigin(consumer="c"),
                )
            ]
        )
        await _apply(store, binding, scope)
        await unit.commit()

    assert await store.record() == {"caller": True, "seen": False}


async def test_a_set_held_for_the_reply_is_held_once(store: _Store, scope: str) -> None:
    with on_turn(new_turn()):
        await _apply(store, updates_of(store.state, _HELD), scope)
        await _apply(store, updates_of(store.state, _HELD), scope)

    assert (await store.statuses(), len(await store.keys(scope))) == (["awaiting_outcome"], 1)


@pytest.mark.integration
@pytest.mark.parametrize("in_a_unit", [False, True], ids=["no unit", "in a unit"])
@pytest.mark.parametrize("live", [False, True], ids=["another run's set", "the turn's live binding"])
async def test_the_same_update_held_by_a_run_s_set_and_by_another_apply_of_the_turn_lands_for_each(
    on_postgres: _Store, scope: str, live: bool, in_a_unit: bool
) -> None:
    store, turn, binding = on_postgres, new_turn(), updates_of(on_postgres.state, _HELD)
    with on_turn(turn):
        async with store.svc.open_unit() if in_a_unit else nullcontext() as unit:
            await _apply(store, binding, scope)
            await _apply(store, binding, None if live else f"{scope}-other")
            if unit is not None:
                await unit.commit()

    await outcome_mod.release_outcome_writes(turn, "delivered")

    assert await store.record() == {"m": {"note": "asked:delivered", "n": 2}}


async def test_a_delivery_whose_key_is_taken_holds_nothing_for_the_reply(
    store: _Store, scope: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    binding = updates_of(store.state, *_BY_END, _HELD)
    with on_turn(new_turn()):
        await _apply_side_by_side(
            monkeypatch, _apply(store, binding, scope, end="a"), _apply(store, binding, scope, end="b")
        )

    assert (await store.statuses()).count("awaiting_outcome") == 1
    await store.settle()
    assert (await store.writes(), len(await store.keys(scope))) == (1, 1)


@pytest.mark.parametrize("engaged", [True, False], ids=["no updates", "no attach engaged"])
async def test_a_set_with_no_update_to_make_asks_the_store_nothing(
    store: _Store, scope: str, monkeypatch: pytest.MonkeyPatch, engaged: bool
) -> None:
    attaches = settled(updates_of(store.state)) if engaged else []

    with monkeypatch.context() as unreachable:
        unreachable.setattr(store.svc, "_store", None)
        await apply_binding_updates(binding_app(store.svc), attaches, {}, "done", "door-1", idempotency_scope=scope)

    assert (await store.statuses(), await store.keys(scope)) == ([], [])


async def test_a_refused_save_leaves_no_key_and_the_set_is_written_next(
    store: _Store, scope: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    fail_next_insert(store.svc, monkeypatch)
    with pytest.raises(ConnectionError, match="refused"):
        await _apply(store, closing(store.state), scope)
    assert (await store.statuses(), await store.keys(scope)) == ([], [])

    await _apply(store, closing(store.state), scope)

    assert (await store.record(), len(await store.keys(scope))) == ({"closed": True}, 1)


def _delete_the_state_before_the_save(store: _Store, monkeypatch: pytest.MonkeyPatch) -> None:
    """Delete the state once the next set is evaluated, before its save is written."""
    insert = enqueue_mod.insert_pending_save

    async def _state_gone(*args: Any, **kwargs: Any) -> Any:
        await store.svc._store.remove_declarations([store.state])
        return await insert(*args, **kwargs)

    monkeypatch.setattr(enqueue_mod, "insert_pending_save", _state_gone)


@pytest.mark.parametrize("live", [True, False], ids=["live", "at-the-run-s-end"])
async def test_a_set_whose_state_was_deleted_before_its_save_fails_with_the_state_s_name(
    store: _Store, scope: str, monkeypatch: pytest.MonkeyPatch, live: bool
) -> None:
    _delete_the_state_before_the_save(store, monkeypatch)

    with pytest.raises(HeldNameGoneError) as refused:
        await _apply(store, closing(store.state), None if live else scope)

    assert str(refused.value) == f"state {store.state} does not exist (deleted)"
    assert (await store.statuses(), await store.keys(scope)) == ([], [])


async def test_a_session_turn_s_binding_whose_state_was_deleted_before_its_save_fails_with_the_state_s_name(
    store: _Store, monkeypatch: pytest.MonkeyPatch
) -> None:
    _delete_the_state_before_the_save(store, monkeypatch)
    candidates = SubjectCandidates(target_kind="agent", target_name="a")
    context = StateContext(door="hook", candidates=candidates, thread=None)
    binding = InputBinding(attaches=settled(closing(store.state)), state_context=context)

    with pytest.raises(InputBindingError) as failed:
        await BoundInput(binding, ShapedInput(text="hi")).apply_updates(
            binding_app(store.svc), "done", input_id=f"in-{uuid.uuid4().hex[:12]}", answers_reply=False
        )

    gone = f"state {store.state} does not exist (deleted)"
    assert str(failed.value) == f"state binding update failed: {gone}"
    assert await store.statuses() == []


async def test_a_transaction_lost_before_its_commit_leaves_neither_save_nor_key(
    store: _Store, scope: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    fail_next_transaction_at_its_end(store.svc, monkeypatch)
    with pytest.raises(ConnectionError, match="lost before the commit"):
        await _apply(store, closing(store.state), scope)
    assert (await store.statuses(), await store.keys(scope)) == ([], [])

    await _apply(store, closing(store.state), scope)

    assert (await store.record(), len(await store.keys(scope))) == ({"closed": True}, 1)


async def test_a_set_the_schema_refuses_is_evaluated_again(store: _Store, scope: str) -> None:
    refused = updates_of(store.state, StateUpdate(jq=TemplatedText(content='[{op: "set", path: ["m"], value: 3}]')))
    with pytest.raises(ValueValidationError):
        await _apply(store, refused, scope)

    await _apply(store, closing(store.state), scope)

    assert (await store.record(), len(await store.keys(scope))) == ({"closed": True}, 1)


async def test_a_closed_set_is_written_by_no_delivery(store: _Store, scope: str) -> None:
    await close_update_set(binding_app(store.svc), scope)

    await _apply(store, closing(store.state), scope)

    assert (await store.record(), await store.statuses(), len(await store.keys(scope))) == (None, [], 1)


async def test_a_set_closed_while_a_delivery_is_under_way_is_not_written(
    store: _Store, scope: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    _overtake_next_check(store, monkeypatch, lambda: close_update_set(binding_app(store.svc), scope))
    await _apply(store, closing(store.state), scope)

    assert (await store.record(), await store.statuses(), len(await store.keys(scope))) == (None, [], 1)


async def test_closing_a_written_set_leaves_it_as_it_is(store: _Store, scope: str) -> None:
    await _apply(store, closing(store.state), scope)

    await close_update_set(binding_app(store.svc), scope)

    assert (await store.record(), await store.writes(), len(await store.keys(scope))) == ({"closed": True}, 1, 1)


async def test_a_set_closed_inside_a_unit_stays_closed_though_the_unit_is_discarded(store: _Store, scope: str) -> None:
    async with store.svc.open_unit() as unit:
        await close_update_set(binding_app(store.svc), scope)
        await unit.discard()

    await _apply(store, closing(store.state), scope)

    assert (await store.record(), len(await store.keys(scope))) == (None, 1)


async def _until_blocked_on_the_ledger() -> None:
    """Wait until a ledger insert waits for another transaction."""

    async def _blocked() -> bool:
        return bool(
            await execute(
                "SELECT 1 FROM pg_stat_activity WHERE wait_event_type = 'Lock' AND query LIKE %s",
                ("INSERT INTO state_applied_ops%",),
            )
        )

    await poll_until(_blocked)


@pytest.mark.integration
@pytest.mark.parametrize("committed", [True, False])
async def test_a_delivery_waits_for_the_transaction_that_holds_its_key(
    on_postgres: _Store, scope: str, committed: bool
) -> None:
    store = on_postgres
    begun = asyncio.Event()
    end = asyncio.Event()

    async def _holder() -> None:
        async with store.svc._store.begin() as conn:
            await store.svc._store.record_write_set(f"tai42:park-binding-set:{scope}", conn=conn)
            begun.set()
            await park_until(end)
            if not committed:
                raise ConnectionError("the holder's transaction is lost")

    holder = asyncio.create_task(_holder())
    await wait_reached(begun, "the holder's hold of the key")
    waiting = asyncio.create_task(_apply(store, closing(store.state), scope))
    await _until_blocked_on_the_ledger()
    end.set()
    async with asyncio.timeout(WAIT_TIMEOUT_S):
        outcome, _ = await asyncio.gather(holder, waiting, return_exceptions=True)
        await waiting

    assert isinstance(outcome, ConnectionError) is not committed
    assert await store.record() == (None if committed else {"closed": True})


@pytest.mark.integration
@pytest.mark.parametrize("committed", [True, False])
async def test_a_closing_waits_for_the_delivery_that_holds_the_key(
    on_postgres: _Store, scope: str, monkeypatch: pytest.MonkeyPatch, committed: bool
) -> None:
    store = on_postgres
    recorded, end = asyncio.Event(), asyncio.Event()
    insert = store.svc._store.outbox_insert

    async def _held(**kwargs: Any) -> int:
        recorded.set()
        await park_until(end)
        if not committed:
            raise ConnectionError("the save is refused")
        return await insert(**kwargs)

    monkeypatch.setattr(store.svc._store, "outbox_insert", _held)
    delivery = asyncio.create_task(_apply(store, closing(store.state), scope))
    await wait_reached(recorded, "the delivery's hold of the key")
    closes = asyncio.create_task(close_update_set(binding_app(store.svc), scope))
    await _until_blocked_on_the_ledger()
    end.set()
    async with asyncio.timeout(WAIT_TIMEOUT_S):
        _, closed = await asyncio.gather(delivery, closes, return_exceptions=True)

    assert closed is None
    assert await store.record() == ({"closed": True} if committed else None)
    assert len(await store.keys(scope)) == 1
