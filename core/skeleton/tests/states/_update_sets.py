"""The state bindings and the failures the once-per-run update set tests share.

Each binding writes one record: ``closing`` refuses a record already closed, ``close_then_reopen`` writes ``reopened``
only where the record was closed before the run.
"""

from __future__ import annotations

from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from typing import Any

import pytest
from tai42_contract.states import StateAttach, StateBinding, StateUpdate
from tai42_contract.template import TemplatedText

from tai42_skeleton.states.service.service import StatesService

CLOSE_PROGRAM = 'if $record.closed then error("closed already") else [{op: "set", path: ["closed"], value: true}] end'
CLOSING = StateUpdate(jq=TemplatedText(content=CLOSE_PROGRAM))
_CLOSE_ANY = StateUpdate(jq=TemplatedText(content='[{op: "set", path: ["closed"], value: true}]'))
_REOPEN = StateUpdate(
    jq=TemplatedText(content='if $record.closed then [{op: "set", path: ["reopened"], value: true}] else [] end')
)
RECORD_SCHEMA = {
    "type": "object",
    "properties": {"closed": {"type": "boolean"}, "reopened": {"type": "boolean"}},
}

# A full subject object, which needs no ambient candidate.
_SUBJECT = '{target_kind: "agent", target_name: "a", kind: "thread", key: "t1"}'


def updates_of(state: str, *updates: StateUpdate) -> StateBinding:
    """A binding of ``updates`` on the thread ``t1`` of ``state``."""
    return StateBinding(
        states=[StateAttach(state=state, subject_expr=TemplatedText(content=_SUBJECT), updates=list(updates))]
    )


def closing(state: str) -> StateBinding:
    """One update, whose program refuses a record already closed."""
    return updates_of(state, CLOSING)


def close_then_reopen(state: str) -> StateBinding:
    """Two updates: the first closes the record, the second writes ``reopened`` only on a record closed before."""
    return updates_of(state, _CLOSE_ANY, _REOPEN)


def fail_next_insert(svc: StatesService, monkeypatch: pytest.MonkeyPatch) -> None:
    """Refuse the next pending save at its insert; the ones after it are written."""
    insert = svc._store.outbox_insert

    async def _refused(**_kwargs: Any) -> int:
        monkeypatch.setattr(svc._store, "outbox_insert", insert)
        raise ConnectionError("the save is refused")

    monkeypatch.setattr(svc._store, "outbox_insert", _refused)


def fail_next_transaction_at_its_end(svc: StatesService, monkeypatch: pytest.MonkeyPatch) -> None:
    """Fail the next transaction the store begins after its last statement, before it commits."""
    begin = svc._store.begin

    @asynccontextmanager
    async def _failing() -> AsyncIterator[Any]:
        monkeypatch.setattr(svc._store, "begin", begin)
        async with begin() as conn:
            yield conn
            raise ConnectionError("lost before the commit")

    monkeypatch.setattr(svc._store, "begin", _failing)
