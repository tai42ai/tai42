"""The door binding and the builtin state tools resolve a subject through one platform resolver.

Per reference form, with and without an ambient context, a binding's ``subject_expr`` and a state
tool's ``subject`` argument reach the same verdict: the same resolved subject or the same refusal.
Driven against the real :class:`StatesService` over the in-memory Postgres, served by the real
:class:`StatesFacet`, on a neutral synthetic state ``probe-state``.
"""

from __future__ import annotations

import json
from contextlib import nullcontext
from types import SimpleNamespace
from typing import Any
from unittest.mock import Mock

import pytest
from tai42_contract.states import StateAttach, StateBinding, StateSubject
from tai42_contract.states.errors import StateNotFoundError, SubjectRefusedError
from tai42_contract.template import TemplatedText

from tai42_skeleton.app.facets.states import StatesFacet
from tai42_skeleton.app.server import TaiMCP
from tai42_skeleton.states.service import state_context
from tai42_skeleton.tools.builtin import states as builtin_states
from tai42_skeleton.tools.state_binding import RunAttach, _Owners, run_attaches
from tai42_skeleton.tools.state_binding import _resolve_subject as binding_subject

from ..._fakes.template_renderer import FakeTemplateRenderer
from ..._probe_state import HOOK_CONTEXT
from ...states.conftest import FakeStatesPg


class _RecordingStates:
    """The real facet, recording the subject every ``read`` addresses."""

    def __init__(self, facet: StatesFacet) -> None:
        self._facet = facet
        self.read_subjects: list[StateSubject] = []

    def __getattr__(self, name: str) -> Any:
        return getattr(self._facet, name)

    async def read(self, state: str, subject: StateSubject, *, principal: str | None = None) -> Any:
        self.read_subjects.append(subject)
        return await self._facet.read(state, subject, principal=principal)


def _attach(ref: dict[str, Any]) -> RunAttach:
    """The attach of a door's binding whose subject is ``ref``."""
    subject = TemplatedText(content=json.dumps(ref))
    (attach,) = run_attaches(
        StateBinding(states=[StateAttach(state="probe-state", subject_expr=subject)]), owner="alice"
    )
    return attach


async def _verdict(call: Any) -> Any:
    try:
        return await call()
    except (SubjectRefusedError, StateNotFoundError) as exc:
        return (type(exc).__name__, str(exc))


@pytest.mark.parametrize("with_context", [True, False])
@pytest.mark.parametrize(
    "ref",
    [
        {"target_kind": "tool", "target_name": "probe", "kind": "session", "key": "s-1"},
        {"kind": "session", "key": "s-7"},
        {"target_kind": "agent", "kind": "thread", "key": "k"},
        {"target_kind": "agent", "target_name": "relay", "kind": "thread"},
        {"kind": "Bad Kind", "key": "k"},
        {"key": "k"},
    ],
)
async def test_a_binding_and_a_state_tool_give_the_same_verdict_per_reference(
    probe_state_facet: StatesFacet, bind_app: Any, ref: dict[str, Any], with_context: bool
) -> None:
    states = _RecordingStates(probe_state_facet)
    app = Mock(spec=TaiMCP, states=states, storage=SimpleNamespace(resource_manager=FakeTemplateRenderer()))
    bind_app(app)
    attach = _attach(ref)

    async def through_binding() -> Any:
        return await binding_subject(app, _Owners(), attach, {})

    async def through_tool() -> Any:
        await builtin_states.state_read("probe-state", subject=ref)
        return states.read_subjects[-1]

    with state_context(HOOK_CONTEXT) if with_context else nullcontext():
        on_binding = await _verdict(through_binding)
        on_tool = await _verdict(through_tool)
    assert on_binding == on_tool


_FULL = {"target_kind": "tool", "target_name": "probe", "kind": "session", "key": "s-1"}


@pytest.mark.parametrize("ref", [_FULL, {"kind": "session", "key": "s-7"}])
async def test_a_binding_resolves_a_mapping_subject_with_no_store_statement(
    probe_state_facet: StatesFacet,
    states_pg: FakeStatesPg,
    bind_app: Any,
    ref: dict[str, Any],
) -> None:
    app = Mock(spec=TaiMCP, states=probe_state_facet, storage=SimpleNamespace(resource_manager=FakeTemplateRenderer()))
    bind_app(app)
    attach = _attach(ref)
    states_pg.executed.clear()
    with state_context(HOOK_CONTEXT):
        await binding_subject(app, _Owners(), attach, {})
    assert states_pg.executed == []


@pytest.mark.parametrize("ref", [_FULL, {"kind": "session", "key": "s-7"}])
async def test_a_state_tool_addressing_a_mapping_subject_costs_only_its_record_door(
    probe_state_facet: StatesFacet,
    states_pg: FakeStatesPg,
    bind_app: Any,
    ref: dict[str, Any],
) -> None:
    bind_app(SimpleNamespace(states=probe_state_facet))
    with state_context(HOOK_CONTEXT):
        subject = await probe_state_facet.resolve_subject("probe-state", ref)
        await probe_state_facet.read("probe-state", subject)
        states_pg.executed.clear()
        await probe_state_facet.read("probe-state", subject)
        record_door = [sql for sql, _ in states_pg.executed]
        states_pg.executed.clear()
        await builtin_states.state_read("probe-state", subject=ref)
    assert [sql for sql, _ in states_pg.executed] == record_door
