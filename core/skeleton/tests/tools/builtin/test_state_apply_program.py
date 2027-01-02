"""The ``state_apply_program`` builtin: a named ``update``-purpose ``template_jq`` program applied to the
calling subject's document.

Driven against the real :class:`StatesService` over the in-memory Postgres, served by the real
:class:`StatesFacet`, on a neutral synthetic state ``probe-state`` with templates ``tally``
(attached at ``["t"]``) and ``mirror`` (attached at ``["m"]``). Each assertion goes through the tool:
the applied result, ``op_id`` idempotency, the write's provenance, and every refusal the
``POST …/template-jq/{program}`` door gives.
"""

from __future__ import annotations

from types import SimpleNamespace
from typing import Any

import pytest
from fastmcp.utilities.types import get_cached_typeadapter
from tai42_contract.ownership import RecordOutOfReachError
from tai42_contract.states import StateContext, SubjectCandidates
from tai42_contract.states.errors import StateNotFoundError, SubjectRefusedError, ValueValidationError
from tai42_contract.states.models import AttachBody, StateDeclaration, StateTemplateDocument
from tai42_contract.template import TemplatedText
from tai42_contract.tools import ToolInvocation, reset_current_tool_invocation, set_current_tool_invocation

from tai42_skeleton.app.facets.states import StatesFacet
from tai42_skeleton.states.context import state_context
from tai42_skeleton.states.service.service import StatesService
from tai42_skeleton.states.store.store import PostgresStatesStore
from tai42_skeleton.template.stored_uses import TextHolder
from tai42_skeleton.tools.builtin import states as builtin_states

from ..._fakes.states_gate import set_states_service_gate
from ...states.conftest import FakeStatesPg
from ...states.fake_service_store import states_facet_over

pytestmark = pytest.mark.usefixtures("acting_deployment", "ownership_gate_off", "empty_jq_library")

_CTX = StateContext(
    door="hook",
    candidates=SubjectCandidates(target_kind="agent", target_name="relay", by_kind={"thread": "t-1"}),
    thread=None,
)

_BUMP = {
    "purpose": "update",
    "params": ["by"],
    "writes": [["count"]],
    "jq": {"content": '[{"op": "set", "path": ["count"], "value": ((.count // 0) + $input.by)}]'},
}
_RESET = {
    "purpose": "update",
    "writes": [["count"]],
    "jq": {"content": '[{"op": "set", "path": ["count"], "value": 0}]'},
}
_PEEK = {"purpose": "input", "jq": {"content": ".count // 0"}}


def _template(name: str, programs: dict[str, dict[str, Any]]) -> StateTemplateDocument:
    return StateTemplateDocument.model_validate(
        {
            "kind": "state-template",
            "name": name,
            "schema": {"type": "object", "properties": {"count": {}}},
            "template_jq": programs,
        }
    )


class _InlineManager:
    """The resource-manager surface the states service renders inline program bodies through."""

    epoch = 1
    generation = 0
    cache_enabled = True

    async def render_templated_text(self, text: TemplatedText, locales: tuple[str, ...] = ()) -> str:
        assert text.content is not None
        return text.content

    async def render_held_text(self, text: TemplatedText, holder: TextHolder) -> str:
        return await self.render_templated_text(text)


@pytest.fixture
async def states(states_pg: FakeStatesPg, monkeypatch: pytest.MonkeyPatch, bind_app: Any) -> StatesFacet:
    set_states_service_gate(monkeypatch, configured=True)
    facet = states_facet_over(StatesService(store=PostgresStatesStore()))
    bind_app(SimpleNamespace(states=facet, storage=SimpleNamespace(resource_manager=_InlineManager())))
    svc = facet._app._states_service
    await svc.put_declaration(
        StateDeclaration(
            name="probe-state",
            schema={"type": "object", "properties": {"note": {}}},
            subject_kinds=["thread", "session"],
            default_subject_kind="thread",
        )
    )
    await svc.put_template(_template("tally", {"bump": _BUMP, "reset": _RESET, "peek": _PEEK}), replace=False)
    await svc.put_template(_template("mirror", {"reset": _RESET}), replace=False)
    await svc.attach("probe-state", "tally", AttachBody(path=["t"]))
    await svc.attach("probe-state", "mirror", AttachBody(path=["m"]))
    return facet


async def test_applies_the_named_program_to_the_ambient_subject(states: StatesFacet) -> None:
    with state_context(_CTX):
        first = await builtin_states.state_apply_program("probe-state", "bump", {"by": 2})
        second = await builtin_states.state_apply_program("probe-state", "bump", {"by": 3})
        record = await builtin_states.state_read("probe-state")
    assert first == {"name": "bump", "applied": True, "data": {"t": {"count": 2}}, "seq": first["seq"], "skipped": []}
    assert second["applied"] is True
    assert second["data"] == {"t": {"count": 5}}
    assert record["data"] == {"t": {"count": 5}}
    assert record["subject"] == {"target_kind": "agent", "target_name": "relay", "kind": "thread", "key": "t-1"}


async def test_an_explicit_subject_addresses_that_subject(states: StatesFacet) -> None:
    with state_context(_CTX):
        await builtin_states.state_apply_program(
            "probe-state", "bump", {"by": 1}, subject={"kind": "session", "key": "s-7"}
        )
        ambient = await builtin_states.state_read("probe-state")
        addressed = await builtin_states.state_read("probe-state", subject={"kind": "session", "key": "s-7"})
    assert ambient is None
    assert addressed["data"] == {"t": {"count": 1}}


async def test_a_qualified_name_applies_that_templates_program(states: StatesFacet) -> None:
    with state_context(_CTX):
        await builtin_states.state_apply_program("probe-state", "bump", {"by": 4})
        result = await builtin_states.state_apply_program("probe-state", "mirror.reset")
    assert result["data"] == {"t": {"count": 4}, "m": {"count": 0}}


async def test_a_replayed_op_id_is_not_applied_again(states: StatesFacet) -> None:
    with state_context(_CTX):
        first = await builtin_states.state_apply_program("probe-state", "bump", {"by": 2}, op_id="op-1")
        replay = await builtin_states.state_apply_program("probe-state", "bump", {"by": 2}, op_id="op-1")
        record = await builtin_states.state_read("probe-state")
    assert first["applied"] is True
    assert replay["applied"] is False
    assert record["data"] == {"t": {"count": 2}}


async def test_the_write_carries_the_tool_and_the_program(states: StatesFacet, states_pg: FakeStatesPg) -> None:
    token = set_current_tool_invocation(ToolInvocation(tool_name="state_apply_program"))
    try:
        with state_context(_CTX):
            await builtin_states.state_apply_program("probe-state", "bump", {"by": 1}, op_id="op-9")
    finally:
        reset_current_tool_invocation(token)
    write = states_pg.writes[-1]
    assert write["consumer"] == "state_apply_program"
    assert write["meta"] == {"template_jq": "bump"}
    assert write["op_id"] == "op-9"
    assert write["door"] == "hook"


async def test_an_unknown_program_is_not_found(states: StatesFacet) -> None:
    with state_context(_CTX), pytest.raises(StateNotFoundError):
        await builtin_states.state_apply_program("probe-state", "ghost")


async def test_an_undeclared_state_is_not_found(states: StatesFacet) -> None:
    with state_context(_CTX), pytest.raises(RecordOutOfReachError):
        await builtin_states.state_apply_program("ghost-state", "bump", {"by": 1})


async def test_an_input_purpose_program_is_refused(states: StatesFacet) -> None:
    with state_context(_CTX), pytest.raises(ValueValidationError) as refused:
        await builtin_states.state_apply_program("probe-state", "peek")
    assert str(refused.value) == "template_jq 'peek' on template 'tally' has purpose 'input', needs 'update'"


async def test_an_ambiguous_unqualified_name_is_refused(states: StatesFacet) -> None:
    with state_context(_CTX), pytest.raises(ValueValidationError, match="mirror"):
        await builtin_states.state_apply_program("probe-state", "reset")


@pytest.mark.parametrize("input_", [{}, {"by": 1, "extra": 2}, None])
async def test_an_input_outside_the_declared_params_is_refused(states: StatesFacet, input_: Any) -> None:
    with state_context(_CTX):
        with pytest.raises(ValueValidationError, match="bump"):
            await builtin_states.state_apply_program("probe-state", "bump", input_)
        record = await builtin_states.state_read("probe-state")
    assert record is None


async def test_no_subject_in_scope_is_refused(states: StatesFacet) -> None:
    with pytest.raises(SubjectRefusedError):
        await builtin_states.state_apply_program("probe-state", "bump", {"by": 1})


def test_input_schema_names_the_programs_arguments() -> None:
    schema = get_cached_typeadapter(builtin_states.state_apply_program).json_schema()
    assert schema["required"] == ["state", "program"]
    assert set(schema["properties"]) == {"state", "program", "input", "subject", "op_id"}
