"""The states service's ``restore_records`` door: every subject is validated before any
write, so a bad row aborts the batch and nothing lands — against the in-memory fake store."""

from __future__ import annotations

from typing import Any

import pytest
from tai42_contract.states.errors import SubjectRefusedError
from tai42_contract.states.models import StateContext, StateDeclaration, SubjectCandidates, WriteOrigin

from tai42_skeleton.states.service import StatesService, state_context

from .fake_service_store import FakeStatesStore, serve_only_the_known_person

_PERSON_STATE = StateDeclaration(
    name="alerts",
    schema={"type": "object", "properties": {"n": {"type": "integer"}}},
    subject_kinds=["person"],
    default_subject_kind="person",
)


def _person_row(key: str, n: int) -> dict[str, Any]:
    return {"target_kind": "agent", "target_name": "a", "subject_kind": "person", "subject_key": key, "data": {"n": n}}


async def test_restore_records_refuses_a_bad_person_row_and_writes_nothing(
    unbound_svc: StatesService, monkeypatch: pytest.MonkeyPatch
) -> None:
    await unbound_svc.put_declaration(_PERSON_STATE)
    serve_only_the_known_person(monkeypatch)
    store: FakeStatesStore = unbound_svc._store  # type: ignore[assignment]
    rows = [_person_row("known", 1), _person_row("ghost", 2)]
    # the offending row's index AND its subject ride the refusal, and nothing is written
    with pytest.raises(SubjectRefusedError, match="restore row 1"):
        await unbound_svc.restore_records("alerts", rows, origin=WriteOrigin(consumer="backup-restore"), overwrite=True)
    assert store.records == {}


async def test_restore_records_lands_a_clean_batch(unbound_svc: StatesService, monkeypatch: pytest.MonkeyPatch) -> None:
    await unbound_svc.put_declaration(_PERSON_STATE)
    serve_only_the_known_person(monkeypatch)
    store: FakeStatesStore = unbound_svc._store  # type: ignore[assignment]
    ctx = StateContext(
        door="api:tools",
        candidates=SubjectCandidates(target_kind="agent", target_name="a"),
        thread=None,
        actor="operator-1",
    )
    with state_context(ctx):
        await unbound_svc.restore_records(
            "alerts", [_person_row("known", 7)], origin=WriteOrigin(consumer="backup-restore"), overwrite=True
        )
    assert store.records[("alerts", "agent", "a", "person", "known")] == {"n": 7}
    assert store.applied_origins[-1].door == "api:tools"
