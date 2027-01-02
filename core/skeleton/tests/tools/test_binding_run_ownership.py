"""Whom a run's binding uses its state as: each part's owner, over the states service's own check.

``alice`` owns the state and the door whose binding names it; ``bob`` runs it and may not use the state himself.
"""

from __future__ import annotations

from collections.abc import Iterator, Sequence
from types import SimpleNamespace
from typing import Any
from unittest.mock import Mock

import pytest
from tai42_contract.ownership import RecordOutOfReachError
from tai42_contract.states import (
    StateAttach,
    StateBinding,
    StateContext,
    StateInjection,
    StateUpdate,
    SubjectCandidates,
)
from tai42_contract.states.models import StateBatchWrite, StateSubject, WriteOrigin
from tai42_contract.states.ownership import StateOwnership
from tai42_contract.template import TemplatedText

from tai42_skeleton.app.facets.states import StatesFacet
from tai42_skeleton.app.server import TaiMCP
from tai42_skeleton.states.context import state_context
from tai42_skeleton.states.service.service import StatesService
from tai42_skeleton.tools.state_binding import apply_binding_injections, apply_binding_updates, run_attaches

from .._fakes.caller_identity import bound_caller_identity
from .._fakes.live_principals import every_owner_live
from .._fakes.ownership_check import every_role_reads_every_feature
from ..states.fake_service_store import fake_store_of
from ._binding_save_fixtures import STATE, InlineStorage, guarded_service

_SUBJECT = StateSubject(target_kind="agent", target_name="helper", kind="thread", key="k-1")
_BY_BOB = StateContext(
    door="hook",
    actor="bob",
    candidates=SubjectCandidates(target_kind="agent", target_name="helper", by_kind={"thread": "k-1"}),
    thread=None,
)
_BINDING = StateBinding(
    states=[
        StateAttach(
            state=STATE.name,
            subject_expr=TemplatedText(content='{kind: "thread", key: .who}'),
            input_injections=[StateInjection(jq=TemplatedText(content=".n"), into="n")],
            updates=[StateUpdate(jq=TemplatedText(content='[{op: "set", path: ["n"], value: 2}]'))],
        )
    ]
)


class _AppliedAtOnce(StatesFacet):
    """The states facet, a run's write set applied where it is queued."""

    async def enqueue_batch(self, items: Sequence[StateBatchWrite], *, on_outcome: Any = ()) -> Any:
        return await self.apply_batch(list(items))


@pytest.fixture
def svc(monkeypatch: pytest.MonkeyPatch, empty_jq_library: None) -> Iterator[StatesService]:
    every_role_reads_every_feature(monkeypatch)
    every_owner_live(monkeypatch)
    with guarded_service(monkeypatch) as service:
        yield service


async def _run(svc: StatesService, owner: str) -> dict[str, Any]:
    """``bob``'s run of a door of ``owner``'s, its end delivered; answers what it was given."""
    app: Any = SimpleNamespace(
        states=_AppliedAtOnce(Mock(spec=TaiMCP, _states_service=svc)),
        storage=InlineStorage(),
    )
    arguments: dict[str, Any] = {"who": "k-1"}
    with bound_caller_identity("bob"), state_context(_BY_BOB):
        settled = await apply_binding_injections(app, run_attaches(_BINDING, owner=owner), arguments)
        await apply_binding_updates(app, settled, arguments, {}, "hook")
    return arguments


async def test_a_run_uses_the_state_as_its_door_s_owner_and_is_traced_as_who_ran_it(svc: StatesService) -> None:
    with bound_caller_identity("alice"), state_context(_BY_BOB.model_copy(update={"actor": "alice"})):
        await svc.put_declaration(STATE)
        fake_store_of(svc).own_state(STATE.name, StateOwnership(owner="alice"))
        await svc.replace(STATE.name, _SUBJECT, {"n": 1}, origin=WriteOrigin(consumer="c"))

    assert await _run(svc, "alice") == {"who": "k-1", "n": 1}
    assert fake_store_of(svc).applied_origins[-1].actor == "bob"
    with bound_caller_identity("alice"):
        record = await svc.read(STATE.name, _SUBJECT)
    assert record is not None
    assert record.data == {"n": 2}

    with pytest.raises(RecordOutOfReachError):
        await _run(svc, "bob")
