"""The states facet's ``resolve_subject``: the kit's resolver of a subject reference, served over a declared state.

The facet hands the kit's verdict through, one case per reference form, and reads the state's
declaration only where a form needs it. A neutral synthetic
state ``probe-state`` (subject kinds ``thread``/``session``, default ``thread``)
read through the real :class:`StatesService` over the in-memory Postgres and served by the real
:class:`StatesFacet`; the ambient context is deposited with :func:`state_context` as a door does.
"""

from __future__ import annotations

from typing import Any

import pytest
from tai42_contract.ownership import RecordOutOfReachError
from tai42_contract.states import StateSubject
from tai42_contract.states.errors import SubjectRefusedError

from tai42_skeleton.app.facets.states import StatesFacet
from tai42_skeleton.states.service import state_context

from .._probe_state import HOOK_CONTEXT
from .conftest import FakeStatesPg


def _subject(kind: str, key: str, *, target_kind: str = "agent", target_name: str = "relay") -> StateSubject:
    return StateSubject.model_validate(
        {"target_kind": target_kind, "target_name": target_name, "kind": kind, "key": key}
    )


async def test_a_full_mapping_is_handed_through_as_the_subject(probe_state_facet: StatesFacet) -> None:
    ref = {"target_kind": "tool", "target_name": "probe", "kind": "session", "key": "s-1"}
    resolved = await probe_state_facet.resolve_subject("probe-state", ref)
    assert resolved == _subject("session", "s-1", target_kind="tool", target_name="probe")


async def test_a_key_string_is_handed_through_with_the_declared_default_kind(probe_state_facet: StatesFacet) -> None:
    with state_context(HOOK_CONTEXT):
        resolved = await probe_state_facet.resolve_subject("probe-state", "k-9")
    assert resolved == _subject("thread", "k-9")


async def test_a_refusal_is_handed_through_with_its_text(probe_state_facet: StatesFacet) -> None:
    with pytest.raises(SubjectRefusedError) as excinfo:
        await probe_state_facet.resolve_subject("probe-state", "k")
    assert str(excinfo.value) == (
        "state 'probe-state': subject 'k' names no target and no ambient context is in scope to supply one "
        "— give target_kind and target_name"
    )


@pytest.mark.parametrize("ref", [None, "k"])
async def test_a_form_completed_from_the_declaration_on_an_undeclared_state_is_not_found(
    probe_state_facet: StatesFacet, ref: Any
) -> None:
    with state_context(HOOK_CONTEXT), pytest.raises(RecordOutOfReachError, match="is not yours or does not exist"):
        await probe_state_facet.resolve_subject("ghost", ref)


@pytest.mark.parametrize(
    ("ref", "expected"),
    [
        ({"kind": "thread", "key": "k"}, _subject("thread", "k")),
        (
            {"target_kind": "tool", "target_name": "probe", "kind": "thread", "key": "k"},
            _subject("thread", "k", target_kind="tool", target_name="probe"),
        ),
    ],
)
async def test_a_mapping_on_an_undeclared_state_resolves_and_its_record_door_refuses_it(
    probe_state_facet: StatesFacet, ref: Any, expected: StateSubject
) -> None:
    with state_context(HOOK_CONTEXT):
        resolved = await probe_state_facet.resolve_subject("ghost", ref)
        assert resolved == expected
        with pytest.raises(RecordOutOfReachError, match="is not yours or does not exist"):
            await probe_state_facet.read("ghost", resolved)


@pytest.mark.parametrize(
    "ref",
    [
        {"target_kind": "tool", "target_name": "probe", "kind": "session", "key": "s-1"},
        {"kind": "session", "key": "s-7"},
    ],
)
async def test_a_mapping_resolves_with_no_store_statement(
    probe_state_facet: StatesFacet, states_pg: FakeStatesPg, ref: Any
) -> None:
    states_pg.executed.clear()
    with state_context(HOOK_CONTEXT):
        await probe_state_facet.resolve_subject("probe-state", ref)
    assert states_pg.executed == []


@pytest.mark.parametrize(
    "ref",
    [
        {"target_kind": "agent", "kind": "thread", "key": "k"},
        {"kind": "Bad Kind", "key": "k"},
    ],
)
async def test_a_malformed_mapping_is_refused_with_no_store_statement(
    probe_state_facet: StatesFacet, states_pg: FakeStatesPg, ref: Any
) -> None:
    states_pg.executed.clear()
    with state_context(HOOK_CONTEXT), pytest.raises(SubjectRefusedError):
        await probe_state_facet.resolve_subject("probe-state", ref)
    assert states_pg.executed == []


@pytest.mark.parametrize("ref", [None, "k-9"])
async def test_a_key_string_or_an_omitted_subject_reads_the_declaration_once(
    probe_state_facet: StatesFacet, states_pg: FakeStatesPg, ref: Any
) -> None:
    states_pg.executed.clear()
    with state_context(HOOK_CONTEXT):
        await probe_state_facet.resolve_subject("probe-state", ref)
    assert [sql for sql, _ in states_pg.executed] == [
        "SELECT version, subject_kinds, default_subject_kind, ownership FROM state_declarations WHERE name = %s"
    ]
