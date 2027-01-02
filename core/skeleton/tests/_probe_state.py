"""The neutral ``probe-state`` the subject-resolution tests read: declared through a real states service over the
store and served by the real states facet, and the ambient context a hook door deposits."""

from __future__ import annotations

import pytest
from tai42_contract.states import StateContext, SubjectCandidates
from tai42_contract.states.models import StateDeclaration

from tai42_skeleton.app.facets.states import StatesFacet
from tai42_skeleton.states.service.service import StatesService
from tai42_skeleton.states.store.store import PostgresStatesStore

from ._fakes.states_gate import set_states_service_gate
from .states.fake_service_store import states_facet_over

HOOK_CONTEXT = StateContext(
    door="hook",
    candidates=SubjectCandidates(target_kind="agent", target_name="relay", by_kind={"thread": "t-1"}),
    thread=None,
)


async def declare_probe_state(monkeypatch: pytest.MonkeyPatch) -> StatesFacet:
    """Declare ``probe-state`` (subject kinds ``thread``/``session``, default ``thread``) and return the facet
    serving it."""
    set_states_service_gate(monkeypatch, configured=True)
    svc = StatesService(store=PostgresStatesStore())
    await svc.put_declaration(
        StateDeclaration(
            name="probe-state",
            schema={"type": "object", "properties": {"n": {}}},
            subject_kinds=["thread", "session"],
            default_subject_kind="thread",
        )
    )
    return states_facet_over(svc)
