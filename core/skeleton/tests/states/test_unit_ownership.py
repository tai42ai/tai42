"""What a unit of work asks of the ownership gate as it stages a set of writes, and as it commits them."""

from __future__ import annotations

import json
from typing import Any

import pytest
from tai42_contract.ownership import OwnershipAct, RecordDisabledError, RecordOutOfReachError
from tai42_contract.states.models import StateBatchWrite, StateDeclaration, StateSubject, WriteOrigin
from tai42_contract.states.ownership import StateOwnership

from tai42_skeleton.states.outbox import enqueue as enqueue_mod
from tai42_skeleton.states.service import gate as gate_module
from tai42_skeleton.states.service.service import StatesService

from .._fakes.caller_identity import bound_caller_identity
from .._fakes.live_principals import every_owner_live
from .._fakes.ownership_check import every_role_reads_every_feature
from .conftest import FakeStatesPg

pytestmark = pytest.mark.usefixtures("door_context")

_SCHEMA = {"type": "object", "properties": {"n": {"type": "integer"}}}


@pytest.fixture(autouse=True)
def _one_principal_and_no_library(monkeypatch: pytest.MonkeyPatch, empty_jq_library: None) -> None:
    """The rule on, every role reading the feature and every owner live."""
    every_role_reads_every_feature(monkeypatch)
    every_owner_live(monkeypatch)


@pytest.fixture
async def shared(pg_svc: StatesService, monkeypatch: pytest.MonkeyPatch) -> StatesService:
    """The service with ``a``'s state ``notes``, shared with ``b``; a save's dispatch is held back."""

    async def hold(*_args: Any, **_kwargs: Any) -> None:
        return None

    monkeypatch.setattr(enqueue_mod, "dispatch_pending_save", hold)
    with bound_caller_identity("a"):
        await pg_svc.put_declaration(
            StateDeclaration(name="notes", schema=_SCHEMA, subject_kinds=["thread"], default_subject_kind="thread")
        )
    await _own(pg_svc, "b")
    return pg_svc


async def _own(svc: StatesService, *people: str, enabled: bool = True) -> None:
    ownership = StateOwnership(
        owner="a", visibility="shared" if people else "private", shared_with=list(people), enabled=enabled
    )
    await svc._store.write_declaration_ownership("notes", ownership)


@pytest.fixture
def asked(monkeypatch: pytest.MonkeyPatch) -> list[str | None]:
    """The principal each ask of a state named."""
    seen: list[str | None] = []
    ask = gate_module.ask_state

    async def counting(
        name: str, ownership: StateOwnership, act: OwnershipAct, *, principal: str | None = None
    ) -> None:
        seen.append(principal)
        await ask(name, ownership, act, principal=principal)

    monkeypatch.setattr(gate_module, "ask_state", counting)
    return seen


def _saved(states_pg: FakeStatesPg) -> list[str]:
    """The key of each record a committed unit's pending saves write."""
    return sorted(json.loads(key)[-1] for row in states_pg.outbox.values() for key in row["record_keys"])


def _set(key: str, principal: str | None) -> StateBatchWrite:
    return StateBatchWrite(
        state="notes",
        subject=StateSubject(target_kind="agent", target_name="a", kind="thread", key=key),
        ops=[{"op": "set", "path": ["n"], "value": 1}],
        origin=WriteOrigin(consumer="run"),
        principal=principal,
    )


async def test_a_staged_set_asks_each_of_its_principals_once_and_its_commit_none(
    shared: StatesService, states_pg: FakeStatesPg, asked: list[str | None]
) -> None:
    async with shared.open_unit() as unit:
        await unit.stage([_set("1", "a"), _set("2", "b"), _set("3", "a")])
        assert asked == ["a", "b"]
        await unit.commit()
    assert asked == ["a", "b"]
    assert _saved(states_pg) == ["1", "2", "3"]


async def test_a_set_one_principal_may_not_write_stages_nothing(shared: StatesService, states_pg: FakeStatesPg) -> None:
    async with shared.open_unit() as unit:
        with pytest.raises(RecordOutOfReachError):
            await unit.stage([_set("1", "a"), _set("2", "c")])
        await unit.commit()
    assert _saved(states_pg) == []


async def test_a_write_held_for_the_reply_is_asked_with_the_set_it_is_staged_with(shared: StatesService) -> None:
    with bound_caller_identity("a"):
        async with shared.open_unit() as unit:
            with pytest.raises(RecordOutOfReachError):
                await unit.stage([_set("1", "a")], on_outcome=[_set("2", "c")])


async def test_a_set_staged_for_the_acting_principal_asks_them(shared: StatesService, asked: list[str | None]) -> None:
    async with shared.open_unit() as unit:
        with bound_caller_identity("c"), pytest.raises(RecordOutOfReachError):
            await unit.stage([_set("1", None)])
    assert asked == [None]


async def test_a_state_disabled_after_its_writes_were_staged_takes_them_and_no_more(
    shared: StatesService, states_pg: FakeStatesPg
) -> None:
    async with shared.open_unit() as unit:
        await unit.stage([_set("1", "b")])
        await _own(shared, "b", enabled=False)
        await unit.commit()
    assert _saved(states_pg) == ["1"]
    async with shared.open_unit() as unit:
        with pytest.raises(RecordDisabledError):
            await unit.stage([_set("2", "b")])
