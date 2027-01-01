"""The one ``template_jq`` resolver: ``resolve_template_jq`` on the states facet.

A neutral synthetic state ``probe-state`` with templates ``alpha`` (attached at ``["a"]``) and
``beta`` (attached at ``["b"]``) — plus ``gamma``, stored but not attached — read through the real
:class:`StatesService` over the in-memory Postgres and served by the real :class:`StatesFacet`.
Every reference form (unqualified, qualified, ambiguous, wrong purpose, ``declared``) resolves to
the same verdict the evaluation doors (``eval_template_jq`` / ``apply_template_jq``) reach, and
``resolve_template_jq_batch`` answers many references in one call with the same verdicts — the
call the door binding save makes once per attached state.
"""

from __future__ import annotations

from types import SimpleNamespace
from typing import Any

import pytest
from tai42_contract.app import tai42_app
from tai42_contract.states import (
    ResolvedTemplateJq,
    StateAttach,
    StateBinding,
    StateInjection,
    StateUpdate,
    TemplateJqReference,
)
from tai42_contract.states.errors import StateNotFoundError, ValueValidationError
from tai42_contract.states.models import (
    AttachBody,
    StateDeclaration,
    StateSubject,
    StateTemplateDocument,
    WriteOrigin,
)
from tai42_contract.template import TemplatedText

from tai42_skeleton.app.facets.states import StatesFacet
from tai42_skeleton.states.service import StatesService
from tai42_skeleton.states.store import PostgresStatesStore
from tai42_skeleton.tools.binding_save import validate_binding

from .._fakes.states_gate import set_states_service_gate
from .._fakes.template_renderer import FakeTemplateRenderer
from .conftest import FakeStatesPg

pytestmark = pytest.mark.usefixtures("door_context", "acting_deployment")

_SUBJECT = StateSubject(target_kind="agent", target_name="a", kind="thread", key="t1")


def _template(name: str, programs: dict[str, dict[str, Any]], prop: str) -> dict[str, Any]:
    return {
        "kind": "state-template",
        "name": name,
        "schema": {"type": "object", "properties": {prop: {}}},
        "template_jq": programs,
    }


_ADD = {
    "purpose": "update",
    "params": ["v"],
    "writes": [["items"]],
    "jq": {"content": '[{"op": "set", "path": ["items"], "value": $input.v}]'},
}
_ALPHA = _template(
    "alpha",
    {
        "count": {"purpose": "input", "jq": {"content": "(.items // []) | length"}},
        "add": _ADD,
        "shared": {"purpose": "input", "jq": {"content": "1"}},
    },
    "items",
)
_BETA = _template(
    "beta",
    {
        "label": {"purpose": "input", "jq": {"content": '.label // ""'}},
        "shared": {"purpose": "input", "jq": {"content": "2"}},
    },
    "label",
)
_GAMMA = _template(
    "gamma",
    {"only": {"purpose": "input", "params": ["p"], "jq": {"content": "$params.p"}}, "add": _ADD},
    "items",
)


@pytest.fixture
async def facet(states_pg: FakeStatesPg, monkeypatch: pytest.MonkeyPatch):
    set_states_service_gate(monkeypatch, configured=True)
    with tai42_app.bound(SimpleNamespace(storage=SimpleNamespace(resource_manager=FakeTemplateRenderer()))):  # type: ignore[arg-type]
        svc = StatesService(store=PostgresStatesStore())
        await svc.put_declaration(
            StateDeclaration(
                name="probe-state",
                schema={"type": "object", "properties": {"n": {}}},
                subject_kinds=["thread"],
                default_subject_kind="thread",
            )
        )
        for doc in (_ALPHA, _BETA, _GAMMA):
            await svc.put_template(StateTemplateDocument.model_validate(doc), replace=False)
        await svc.attach("probe-state", "alpha", AttachBody(path=["a"]))
        await svc.attach("probe-state", "beta", AttachBody(path=["b"]))
        yield StatesFacet(SimpleNamespace(_states_service=svc))  # type: ignore[arg-type]


async def test_an_unqualified_name_resolves_to_its_one_declaring_template(facet: StatesFacet) -> None:
    resolved = await facet.resolve_template_jq("probe-state", "count", purpose="input")
    assert resolved == ResolvedTemplateJq(template="alpha", program="count", purpose="input", params=[], path=["a"])


async def test_a_qualified_name_resolves_to_that_templates_program(facet: StatesFacet) -> None:
    resolved = await facet.resolve_template_jq("probe-state", "beta.shared", purpose="input")
    assert resolved == ResolvedTemplateJq(template="beta", program="shared", purpose="input", params=[], path=["b"])


async def test_the_resolution_carries_the_programs_params(facet: StatesFacet) -> None:
    resolved = await facet.resolve_template_jq("probe-state", "add", purpose="update")
    assert resolved.params == ["v"]
    assert resolved.purpose == "update"


async def test_an_ambiguous_unqualified_name_is_refused_naming_the_templates(facet: StatesFacet) -> None:
    with pytest.raises(ValueValidationError) as excinfo:
        await facet.resolve_template_jq("probe-state", "shared", purpose="input")
    assert str(excinfo.value) == (
        "template_jq 'shared' is declared by more than one template attached on state 'probe-state' "
        "(alpha, beta); qualify it as <template>.shared"
    )


async def test_a_wrong_purpose_is_refused_naming_both_purposes(facet: StatesFacet) -> None:
    with pytest.raises(ValueValidationError) as excinfo:
        await facet.resolve_template_jq("probe-state", "add", purpose="input")
    assert str(excinfo.value) == "template_jq 'add' on template 'alpha' has purpose 'update', needs 'input'"


@pytest.mark.parametrize(
    ("name", "message"),
    [
        ("missing", "no template_jq 'missing' on any template attached on state 'probe-state'"),
        ("gamma.only", "template 'gamma' is not attached on state 'probe-state'"),
        ("alpha.missing", "template 'alpha' attached on state 'probe-state' declares no template_jq 'missing'"),
    ],
)
async def test_an_unknown_reference_is_not_found(facet: StatesFacet, name: str, message: str) -> None:
    with pytest.raises(StateNotFoundError) as excinfo:
        await facet.resolve_template_jq("probe-state", name, purpose="input")
    assert str(excinfo.value) == message


async def test_an_undeclared_state_is_not_found(facet: StatesFacet) -> None:
    with pytest.raises(StateNotFoundError, match="no state declared as 'ghost'"):
        await facet.resolve_template_jq("ghost", "count", purpose="input")


async def test_a_declared_template_not_attached_resolves_at_its_own_path(facet: StatesFacet) -> None:
    qualified = await facet.resolve_template_jq("probe-state", "gamma.only", purpose="input", declared=["gamma"])
    unqualified = await facet.resolve_template_jq("probe-state", "only", purpose="input", declared=["gamma"])
    expected = ResolvedTemplateJq(template="gamma", program="only", purpose="input", params=["p"], path=["gamma"])
    assert qualified == expected
    assert unqualified == expected


async def test_a_declared_template_joins_the_ambiguity_check(facet: StatesFacet) -> None:
    # ``add`` is unique among the declared templates (gamma) but alpha, attached, declares it too.
    with pytest.raises(ValueValidationError, match=r"\(alpha, gamma\); qualify it as <template>\.add"):
        await facet.resolve_template_jq("probe-state", "add", purpose="update", declared=["gamma"])


async def test_a_declared_template_already_attached_resolves_at_its_attachment(facet: StatesFacet) -> None:
    resolved = await facet.resolve_template_jq("probe-state", "label", purpose="input", declared=["beta"])
    assert resolved.path == ["b"]


async def test_a_declared_template_that_does_not_exist_is_not_found(facet: StatesFacet) -> None:
    with pytest.raises(StateNotFoundError, match="no template 'ghost'"):
        await facet.resolve_template_jq("probe-state", "only", purpose="input", declared=["ghost"])


async def test_the_evaluation_doors_refuse_a_wrong_purpose_with_the_resolver_message(facet: StatesFacet) -> None:
    with pytest.raises(ValueValidationError) as on_eval:
        await facet.eval_template_jq("probe-state", _SUBJECT, "add", {})
    assert str(on_eval.value) == "template_jq 'add' on template 'alpha' has purpose 'update', needs 'input'"
    with pytest.raises(ValueValidationError) as on_apply:
        await facet.apply_template_jq(
            "probe-state", _SUBJECT, "count", {}, op_id=None, origin=WriteOrigin(consumer="probe")
        )
    assert str(on_apply.value) == "template_jq 'count' on template 'alpha' has purpose 'input', needs 'update'"


async def test_the_evaluation_door_runs_the_program_the_resolver_names(facet: StatesFacet) -> None:
    await facet.apply_template_jq(
        "probe-state", _SUBJECT, "add", {"v": [1, 2]}, op_id=None, origin=WriteOrigin(consumer="probe")
    )
    resolved = await facet.resolve_template_jq("probe-state", "count", purpose="input")
    value = await facet.eval_template_jq("probe-state", _SUBJECT, f"{resolved.template}.{resolved.program}", {})
    assert value.value == 2


# A reference per verdict: resolved (unqualified, qualified, update, declared not attached) and
# refused (ambiguous, wrong purpose, no such program, undeclared state, unknown declared template).
_BATCH = [
    TemplateJqReference(state="probe-state", name="count", purpose="input"),
    TemplateJqReference(state="probe-state", name="shared", purpose="input"),
    TemplateJqReference(state="probe-state", name="beta.label", purpose="input"),
    TemplateJqReference(state="probe-state", name="add", purpose="input"),
    TemplateJqReference(state="probe-state", name="add", purpose="update"),
    TemplateJqReference(state="ghost", name="count", purpose="input"),
    TemplateJqReference(state="probe-state", name="nope", purpose="input"),
    TemplateJqReference(state="probe-state", name="only", purpose="input", declared=["gamma"]),
    TemplateJqReference(state="probe-state", name="only", purpose="input", declared=["ghost"]),
]


async def _single_verdict(facet: StatesFacet, ref: TemplateJqReference) -> ResolvedTemplateJq | tuple[type, str]:
    try:
        return await facet.resolve_template_jq(ref.state, ref.name, purpose=ref.purpose, declared=ref.declared)
    except (StateNotFoundError, ValueValidationError) as exc:
        return type(exc), str(exc)


async def test_the_batch_answers_each_reference_with_the_single_methods_verdict(facet: StatesFacet) -> None:
    batch = await facet.resolve_template_jq_batch(_BATCH)
    verdicts = [r if isinstance(r, ResolvedTemplateJq) else (type(r), str(r)) for r in batch]
    assert verdicts == [await _single_verdict(facet, ref) for ref in _BATCH]
    assert verdicts[0] == ResolvedTemplateJq(template="alpha", program="count", purpose="input", params=[], path=["a"])
    assert verdicts[1] == (
        ValueValidationError,
        "template_jq 'shared' is declared by more than one template attached on state 'probe-state' (alpha, beta); "
        "qualify it as <template>.shared",
    )
    assert verdicts[5] == (StateNotFoundError, "no state declared as 'ghost'")
    assert verdicts[7] == ResolvedTemplateJq(
        template="gamma", program="only", purpose="input", params=["p"], path=["gamma"]
    )


async def test_the_batch_reads_every_states_version_in_one_statement(
    facet: StatesFacet, states_pg: FakeStatesPg
) -> None:
    await facet.resolve_template_jq_batch(_BATCH)  # warm the catalog snapshot
    states_pg.executed.clear()
    await facet.resolve_template_jq_batch(_BATCH)
    version_reads = [sql for sql, _params in states_pg.executed if "FROM state_declarations" in sql]
    assert version_reads == ["SELECT name, version FROM state_declarations WHERE name = ANY(%s)"]
    assert [params for sql, params in states_pg.executed if "FROM state_declarations" in sql] == [
        (["ghost", "probe-state"],)
    ]


async def test_an_empty_batch_runs_no_statement(facet: StatesFacet, states_pg: FakeStatesPg) -> None:
    states_pg.executed.clear()
    assert await facet.resolve_template_jq_batch([]) == []
    assert states_pg.executed == []


async def test_the_binding_validation_resolves_an_attached_states_named_references_in_one_statement(
    facet: StatesFacet, states_pg: FakeStatesPg
) -> None:
    # Templates already attached, two named injections, a named update with an adapter, and a custom
    # injection and update (compiled, no statement): the validation asks the writer's use of the state with
    # ONE read of its row, reads the state's catalog version once per template to find its attachment and
    # once to learn whether the state holds a programs template (the custom slots ask), resolves the
    # three named references with ONE version read, and reads the state's version once to ask its owner's
    # use of the templates.
    binding = StateBinding(
        states=[
            StateAttach(
                state="probe-state",
                subject_expr=TemplatedText(content=".id"),
                templates=["alpha", "beta"],
                input_injections=[
                    StateInjection(template_jq="count", into="n"),
                    StateInjection(template_jq="beta.label", into="label"),
                    StateInjection(jq=TemplatedText(content=".items"), into="items"),
                ],
                updates=[
                    StateUpdate(template_jq="add", adapter=TemplatedText(content="{v: .}")),
                    StateUpdate(jq=TemplatedText(content='[{"op": "set", "path": ["label"], "value": "x"}]')),
                ],
            )
        ]
    )
    app = SimpleNamespace(states=facet, storage=SimpleNamespace(resource_manager=FakeTemplateRenderer(), provider=None))
    await validate_binding(app, binding, holder=None)  # type: ignore[arg-type]  # warm the catalog snapshot
    states_pg.executed.clear()
    await validate_binding(app, binding, holder=None)  # type: ignore[arg-type]
    assert [sql.split(" WHERE ")[0] for sql, _params in states_pg.executed] == [
        "SELECT version, subject_kinds, default_subject_kind, ownership FROM state_declarations",
        "SELECT version FROM state_declarations",
        "SELECT version FROM state_declarations",
        "SELECT version FROM state_declarations",
        "SELECT name, version FROM state_declarations",
        "SELECT version FROM state_declarations",
    ]


async def test_a_resolution_hands_the_catalogs_own_values_and_an_evaluation_leaves_them_as_they_are(
    facet: StatesFacet,
) -> None:
    svc = facet._app._states_service
    document = _template(
        "delta",
        {
            "read": {"purpose": "input", "jq": {"content": "[$parameters.limits.top, $declarations.labels[0]]"}},
            "write": {
                "purpose": "update",
                "writes": [["last"]],
                "jq": {"content": '[{"op": "set", "path": ["last"], "value": [$parameters, $declarations, $input]}]'},
            },
        },
        "last",
    )
    document["parameters"] = {"limits": {"schema": {"type": "object"}, "default": {}}}
    document["declarations"] = {"schema": {}}
    await svc.put_template(StateTemplateDocument.model_validate(document), replace=False)
    given = {"parameters": {"limits": {"top": 3}}, "declarations": {"labels": ["x", "y"]}}
    await svc.attach("probe-state", "delta", AttachBody(path=["d"], **given))

    resolved = await svc.resolve_template_jq("probe-state", "read", purpose="input")
    versions = await svc._store.declaration_versions(["probe-state"])
    entry = await svc._catalog.catalog_entry_at("probe-state", versions["probe-state"])
    assert entry is not None
    (held,) = (one for one in entry.attachments if one.template == "delta")
    assert resolved.declarations is held.declarations
    assert resolved.parameters["limits"] is held.parameters["limits"]

    read = await svc.eval_template_jq("probe-state", _SUBJECT, "read", {})
    assert read.value == [3, "x"]
    written = await svc.apply_template_jq(
        "probe-state", _SUBJECT, "write", {"n": 1}, op_id=None, origin=WriteOrigin(consumer="probe")
    )
    assert written.data is not None
    assert written.data["d"]["last"] == [given["parameters"], given["declarations"], {"n": 1}]
    assert {"parameters": held.parameters, "declarations": held.declarations} == given
