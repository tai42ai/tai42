"""The neutral ``probe-state`` the subject-resolution tests read: declared through a real states service over the
store and served by the real states facet, and the ambient context a hook door deposits."""

from __future__ import annotations

from types import SimpleNamespace

import pytest
from tai42_contract.states import StateContext, SubjectCandidates
from tai42_contract.states.models import StateDeclaration

from tai42_skeleton.app.facets.states import StatesFacet
from tai42_skeleton.states import service as service_mod
from tai42_skeleton.states.service import StatesService
from tai42_skeleton.states.store import PostgresStatesStore

HOOK_CONTEXT = StateContext(
    door="hook",
    candidates=SubjectCandidates(target_kind="agent", target_name="relay", by_kind={"thread": "t-1"}),
    thread=None,
)


async def declare_probe_state(monkeypatch: pytest.MonkeyPatch) -> StatesFacet:
    """Declare ``probe-state`` (subject kinds ``thread``/``session``, default ``thread``) and return the facet
    serving it."""
    monkeypatch.setattr(service_mod, "states_store_configured", lambda: True)
    svc = StatesService(store=PostgresStatesStore())
    await svc.put_declaration(
        StateDeclaration(
            name="probe-state",
            schema={"type": "object", "properties": {"n": {}}},
            subject_kinds=["thread", "session"],
            default_subject_kind="thread",
        )
    )
    return StatesFacet(SimpleNamespace(_states_service=svc))  # type: ignore[arg-type]
