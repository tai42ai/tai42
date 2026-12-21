"""The states service's template doors (list / get / put / delete) and the by-id
(``TemplatedText``) authored schema bodies for declarations and templates — driven against
the in-memory ``FakeStatesStore`` with a fake resource manager bound."""

from __future__ import annotations

import pytest
from pydantic import ValidationError
from tai42_contract.states.errors import (
    StateNotFoundError,
    StatesError,
    TemplateExistsError,
    TemplateInUseError,
    TemplateValidationError,
    ValueValidationError,
)
from tai42_contract.states.models import AttachBody, StateDeclaration, StateTemplateDocument
from tai42_contract.template import TemplatedText
from tai42_kit.states.schema_rules import validate_schema
from tai42_kit.utils.render import SchemaBodyError

from tai42_skeleton.operations.states_door import states_door
from tai42_skeleton.states.service import StatesService

from .fake_service_store import _STATE, FakeStatesStore, _template_doc

pytestmark = pytest.mark.usefixtures("check_resources_held")


async def test_list_and_get_template(svc: StatesService) -> None:
    await svc.put_template(_template_doc("m1"), replace=False)
    listed = await svc.list_templates()
    assert [m.name for m in listed] == ["m1"]
    got = await svc.get_template("m1")
    assert got is not None
    assert got.name == "m1"
    assert await svc.get_template("absent") is None


async def test_a_stored_template_body_the_model_refuses_is_a_fault_at_every_read(svc: StatesService) -> None:
    await svc.put_template(_template_doc("m1"), replace=False)
    store: FakeStatesStore = svc._store  # type: ignore[assignment]
    store.templates["m1"]["body"]["stray_key"] = "SECRETVALUE"
    svc._catalog.drop_template("m1")
    reads = (svc.list_templates, svc.list_templates_catalog, lambda: svc.get_template("m1"))
    for read in reads:
        with pytest.raises(ValidationError) as raw:
            await read()
        assert not isinstance(raw.value, StatesError)
        with pytest.raises(ValidationError) as at_door, states_door():
            await read()
        assert not isinstance(at_door.value, StatesError)


async def test_put_template_without_replace_refuses_existing(svc: StatesService) -> None:
    await svc.put_template(_template_doc("m"), replace=False)
    with pytest.raises(TemplateExistsError, match="already exists"):
        await svc.put_template(_template_doc("m"), replace=False)


async def test_put_template_replace_revalidates_live_attachments(svc: StatesService) -> None:
    await svc.put_declaration(_STATE)
    await svc.put_template(_template_doc("m"), replace=False)
    await svc.attach("alerts", "m", AttachBody(path=["sub"]))
    # a replace with a still-compatible body backfills the attach's parameters and succeeds
    await svc.put_template(
        _template_doc(
            "m", schema={"type": "object", "properties": {"y": {"type": "integer"}, "z": {"type": "string"}}}
        ),
        replace=True,
    )
    got = await svc.get_template("m")
    assert got is not None
    assert isinstance(got.schema_, dict)
    assert "z" in got.schema_["properties"]


async def test_put_template_replace_refused_when_a_validator_now_rejects(svc: StatesService) -> None:
    await svc.put_declaration(_STATE)
    await svc.put_template(_template_doc("m"), replace=False)
    await svc.attach("alerts", "m", AttachBody(path=["sub"]))

    async def refusing(state, path, doc, declarations, effective) -> None:
        raise TemplateValidationError("no longer valid on this attach")

    svc.register_attach_validator(refusing)
    with pytest.raises(TemplateInUseError, match="no longer validates"):
        await svc.put_template(_template_doc("m"), replace=True)


# A fragment whose field refers into the fragment's own ``$defs``.
_DEFS_FRAGMENT = {
    "type": "object",
    "properties": {"tag": {"$ref": "#/$defs/t"}},
    "$defs": {"t": {"type": "string"}},
}
# A fragment carrying ``$id`` at its root: valid alone, refused once placed below a state's root.
_ID_FRAGMENT = {"$id": "urn:example:box", "type": "object", "properties": {"tag": {"type": "string"}}}


async def test_put_template_replace_stores_an_effective_schema_the_declare_rules_accept(svc: StatesService) -> None:
    await svc.put_declaration(_STATE)
    await svc.put_template(_template_doc("m"), replace=False)
    await svc.attach("alerts", "m", AttachBody(path=["box"]))
    await svc.put_template(_template_doc("m", schema=_DEFS_FRAGMENT), replace=True)
    effective = await svc.effective_schema_for("alerts")
    validate_schema(effective)
    assert effective["properties"]["box"]["properties"]["tag"] == {"$ref": "#/properties/box/$defs/t"}


async def test_put_template_replace_refuses_a_composition_the_declare_rules_refuse(svc: StatesService) -> None:
    await svc.put_declaration(_STATE)
    await svc.put_template(_template_doc("m"), replace=False)
    await svc.attach("alerts", "m", AttachBody(path=["box"]))
    before = await svc.effective_schema_for("alerts")
    with pytest.raises(
        TemplateInUseError,
        match=r"on state 'alerts' no longer validates: .*'urn:example:box' below the root is not allowed",
    ):
        await svc.put_template(_template_doc("m", schema=_ID_FRAGMENT), replace=True)
    assert await svc.effective_schema_for("alerts") == before


async def test_delete_template_paths(svc: StatesService) -> None:
    with pytest.raises(StateNotFoundError, match="no template"):
        await svc.delete_template("absent")
    await svc.put_declaration(_STATE)
    await svc.put_template(_template_doc("m"), replace=False)
    await svc.attach("alerts", "m", AttachBody(path=["sub"]))
    with pytest.raises(TemplateInUseError, match="attached on state"):
        await svc.delete_template("m")
    await svc.detach("alerts", "m")
    await svc.delete_template("m")
    assert await svc.get_template("m") is None


async def test_put_declaration_resolves_a_by_id_base_schema(svc: StatesService) -> None:
    """A declaration whose base ``schema`` is named by stored id resolves to that schema for
    validation + effective composition, while the stored/served base keeps the by-id union."""
    decl = StateDeclaration(
        name="byid",
        schema=TemplatedText(id="stored-state-schema"),
        subject_kinds=["thread"],
        default_subject_kind="thread",
    )
    await svc.put_declaration(decl)
    served = await svc.served_declaration("byid")
    # The stored/served base is the union (the by-id reference), not the resolved schema.
    assert served["schema"] == {"id": "stored-state-schema"}
    # The effective schema (no attachments) is the RESOLVED base schema.
    assert served["effective_schema"] == {"type": "object", "properties": {"n": {"type": "integer"}}}


async def test_put_declaration_naming_an_id_the_store_lacks_is_refused(svc: StatesService) -> None:
    decl = StateDeclaration(
        name="byid",
        schema=TemplatedText(id="schemas/missing"),
        subject_kinds=["thread"],
        default_subject_kind="thread",
    )
    with pytest.raises(ValueValidationError) as caught:
        await svc.put_declaration(decl)
    assert str(caught.value) == "stored id 'schemas/missing' at schema is not a stored template"
    assert await svc.get_declaration("byid") is None


async def test_put_declaration_by_id_invalid_json_fails_loudly(svc: StatesService) -> None:
    decl = StateDeclaration(
        name="byid",
        schema=TemplatedText(id="not-json-schema"),
        subject_kinds=["thread"],
        default_subject_kind="thread",
    )
    with pytest.raises(SchemaBodyError, match="did not render to valid JSON"):
        await svc.put_declaration(decl)


async def test_put_template_resolves_a_by_id_fragment_schema(svc: StatesService) -> None:
    """A template whose fragment ``schema`` is named by stored id resolves to that fragment for
    structural validation, while the stored/served body keeps the by-id union."""
    doc = StateTemplateDocument.model_validate(
        {"kind": "state-template", "name": "byidtpl", "schema": {"id": "stored-fragment-schema"}}
    )
    await svc.put_template(doc, replace=True)
    got = await svc.get_template("byidtpl")
    assert got is not None
    assert got.schema_ == TemplatedText(id="stored-fragment-schema")


async def test_put_template_naming_ids_the_store_lacks_is_refused_with_every_site(svc: StatesService) -> None:
    doc = StateTemplateDocument.model_validate(
        {
            "kind": "state-template",
            "name": "byidtpl",
            "schema": {"id": "missing-fragment"},
            "declarations": {"schema": {"type": "object"}, "check": {"id": "jq/missing"}},
            "template_jq": {"any_due": {"purpose": "input", "jq": {"id": "jq/due"}}},
            "reconcile": {
                "orphans": {"id": "jq/orphans"},
                "close": {"content": "[]"},
                "input": {"schema": {"type": "object"}, "check": {"id": "jq/admit"}},
            },
        }
    )
    with pytest.raises(TemplateValidationError) as caught:
        await svc.put_template(doc, replace=True)
    assert str(caught.value).splitlines() == [
        "stored id 'missing-fragment' at schema is not a stored template",
        "stored id 'jq/missing' at declarations.check is not a stored template",
        "stored id 'jq/due' at template_jq.any_due.jq is not a stored template",
        "stored id 'jq/orphans' at reconcile.orphans is not a stored template",
        "stored id 'jq/admit' at reconcile.input.check is not a stored template",
    ]
    assert await svc.get_template("byidtpl") is None


async def test_put_template_naming_an_unsafe_id_is_refused_with_the_guard_line(svc: StatesService) -> None:
    doc = StateTemplateDocument.model_validate(
        {
            "kind": "state-template",
            "name": "byidtpl",
            "schema": {"type": "object"},
            "declarations": {"schema": {"type": "object"}, "check": {"id": "../x"}},
        }
    )
    with pytest.raises(TemplateValidationError, match=r"^stored id '\.\./x' at declarations\.check: "):
        await svc.put_template(doc, replace=True)


async def test_put_template_by_id_invalid_json_fails_loudly(svc: StatesService) -> None:
    doc = StateTemplateDocument.model_validate(
        {"kind": "state-template", "name": "byidtpl", "schema": {"id": "not-json-schema"}}
    )
    with pytest.raises(SchemaBodyError, match="did not render to valid JSON"):
        await svc.put_template(doc, replace=True)


# --------------------------------------------------------------------------- #
# put_templates: one write of a set of templates                               #
# --------------------------------------------------------------------------- #
_OLD = {"type": "object", "properties": {"y": {"type": "integer"}}}
_NEW = {"type": "object", "properties": {"y": {"type": "integer"}, "z": {"type": "string"}}}


async def test_put_templates_composes_each_attach_with_every_template_of_the_write(svc: StatesService) -> None:
    await svc.put_declaration(_STATE)
    await svc.put_templates([_template_doc("a", schema=_OLD), _template_doc("b", schema=_OLD)], replace=False)
    await svc.attach("alerts", "a", AttachBody(path=["box_a"]))
    await svc.attach("alerts", "b", AttachBody(path=["box_b"]))

    async def both_or_neither(state, path, doc, declarations, effective) -> None:
        fields = {name: "z" in effective["properties"][name]["properties"] for name in ("box_a", "box_b")}
        if len(set(fields.values())) != 1:
            raise TemplateValidationError(f"the boxes disagree: {fields}")

    svc.register_attach_validator(both_or_neither)

    await svc.put_templates([_template_doc("a", schema=_NEW), _template_doc("b", schema=_NEW)], replace=True)

    effective = await svc.effective_schema_for("alerts")
    assert "z" in effective["properties"]["box_a"]["properties"]
    assert "z" in effective["properties"]["box_b"]["properties"]
    with pytest.raises(TemplateInUseError, match="the boxes disagree"):
        await svc.put_template(_template_doc("a", schema=_OLD), replace=True)


async def test_put_templates_with_one_refused_document_names_it_and_stores_nothing(svc: StatesService) -> None:
    with pytest.raises(TemplateValidationError, match=r"^template 'bad': ") as excinfo:
        await svc.put_templates([_template_doc("good"), _template_doc("bad", schema={"type": "string"})], replace=False)

    assert "template 'good'" not in str(excinfo.value)
    assert await svc.get_template("good") is None
    assert await svc.get_template("bad") is None


async def test_put_templates_refuses_a_name_given_twice(svc: StatesService) -> None:
    with pytest.raises(TemplateValidationError, match="more than once"):
        await svc.put_templates([_template_doc("m"), _template_doc("m")], replace=False)

    assert await svc.get_template("m") is None


async def test_put_template_is_the_write_of_a_set_of_one(svc: StatesService) -> None:
    written = await svc.put_template(_template_doc("m"), replace=False)

    assert written.template.name == "m"
    assert written.migrated is None
    assert [template.name for template in await svc.list_templates()] == ["m"]
