"""The states routes as thin adapters over the ops + facet.

Full record CRUD runs against a live Postgres in the e2e suite; here the unit surface pins
what needs no database: every route is registered at its expected ``(method, path)``, the
``/api/state-templates`` sibling keeps the modules OFF the ``/api/states/{name}`` template
position (a state literally named ``modules`` stays reachable at ``GET /api/states/modules``
while ``GET /api/state-templates`` lists modules), and every door refuses 501
``states-not-configured`` while the store is unbound.
"""

from __future__ import annotations

import asyncio
from collections.abc import Awaitable
from datetime import UTC, datetime
from types import SimpleNamespace
from typing import Any

import pytest
from tai42_contract.app import tai42_app
from tai42_contract.ownership import HeldNameGoneError
from tai42_contract.states import RecordCheckPage, StateAttached
from tai42_contract.states.errors import (
    StatesError,
    TemplateValidationError,
)
from tai42_contract.states.models import (
    CompletedOrigin,
    StateDeclaration,
    WriteEntry,
    WritesPage,
)
from tai42_contract.tools import ReferenceHolder

from tai42_skeleton.app import instance
from tai42_skeleton.app.facets.states import StatesFacet
from tai42_skeleton.app.route_registry import load_api_routes
from tai42_skeleton.operations import BadRequestError, NotFoundError, NotSupportedError, ValidationRejectedError
from tai42_skeleton.operations import state_templates as template_ops
from tai42_skeleton.operations import states as ops
from tai42_skeleton.routers import states as router
from tai42_skeleton.tools import holder_kinds

from .._fakes.access_control_gate import set_access_control
from .._fakes.bus import FakeBus
from .._fakes.memory_storage import InMemoryBytesStorage
from .._fakes.stored_file_ownership import install_held_stored_files
from .._fakes.template_renderer import FakeTemplateRenderer
from .._http_requests import json_request
from .._http_responses import response_data, response_json
from ._json_body_stand_in import json_body_stand_in

pytestmark = pytest.mark.usefixtures("process_app_bound")


def _run[T](awaitable: Awaitable[T]) -> T:
    """Drive a route handler's ``Awaitable[Response]`` to its result on a fresh loop —
    a handler is typed ``Awaitable``, not ``Coroutine``, so it is awaited inside a
    coroutine ``asyncio.run`` can accept."""

    async def _await() -> T:
        return await awaitable

    return asyncio.run(_await())


def _routes_by_name() -> dict[str, tuple[str, str]]:
    """``op name -> (method, path)`` for every registered states route."""
    out: dict[str, tuple[str, str]] = {}
    for meta in load_api_routes():
        if meta.path.startswith("/api/states") or meta.path.startswith("/api/state-"):
            for method in meta.methods:
                out[f"{meta.name}:{method}"] = (method, meta.path)
    return out


_EXPECTED: set[tuple[str, str]] = {
    ("GET", "/api/states"),
    ("GET", "/api/states/{name}"),
    ("PUT", "/api/states/{name}"),
    ("DELETE", "/api/states/{name}"),
    ("GET", "/api/states/{name}/stats"),
    ("POST", "/api/states/{name}/share"),
    ("POST", "/api/states/{name}/unshare"),
    ("GET", "/api/states/{name}/migrations"),
    ("GET", "/api/states/{name}/attachments"),
    ("GET", "/api/states/{name}/attachments/{template}"),
    ("PUT", "/api/states/{name}/attachments/{template}"),
    ("PATCH", "/api/states/{name}/attachments/{template}"),
    ("DELETE", "/api/states/{name}/attachments/{template}"),
    ("GET", "/api/states/{name}/attachments/{template}/referees"),
    ("POST", "/api/states/{name}/attachments/{template}/check"),
    ("GET", "/api/states/{name}/subjects"),
    ("POST", "/api/states/{name}/records/search"),
    ("POST", "/api/states/{name}/records/validate"),
    ("GET", "/api/states/{name}/records/check"),
    ("GET", "/api/states/{name}/records/{target_kind}/{target_name}/{kind}/{key}"),
    ("PUT", "/api/states/{name}/records/{target_kind}/{target_name}/{kind}/{key}"),
    ("PATCH", "/api/states/{name}/records/{target_kind}/{target_name}/{kind}/{key}"),
    ("POST", "/api/states/{name}/records/{target_kind}/{target_name}/{kind}/{key}/deltas"),
    ("DELETE", "/api/states/{name}/records/{target_kind}/{target_name}/{kind}/{key}"),
    ("POST", "/api/states/{name}/records/{target_kind}/{target_name}/{kind}/{key}/fold"),
    ("GET", "/api/states/{name}/records/{target_kind}/{target_name}/{kind}/{key}/writes"),
    ("GET", "/api/states/{name}/consumers"),
    ("GET", "/api/state-templates"),
    ("GET", "/api/state-templates/{name}"),
    ("PUT", "/api/state-templates/{name}"),
    ("DELETE", "/api/state-templates/{name}"),
    ("POST", "/api/state-templates/{name}/share"),
    ("POST", "/api/state-templates/{name}/unshare"),
    ("POST", "/api/state-retention/prune"),
}


def test_every_states_route_is_registered() -> None:
    registered = {pair for meta in load_api_routes() for pair in ((m, meta.path) for m in meta.methods)}
    missing = sorted(_EXPECTED - registered)
    assert not missing, f"states routes not registered: {missing}"


def test_modules_sibling_keeps_the_state_name_reachable() -> None:
    # NOTHING literal sits on the /api/states/{name} template position: a state named
    # ``modules`` resolves to the state read, while modules live at the sibling collection.
    by_path: dict[tuple[str, str], str] = {}
    for meta in load_api_routes():
        for method in meta.methods:
            by_path[(method, meta.path)] = meta.name
    assert by_path[("GET", "/api/states/{name}")] == "get_state"
    assert by_path[("GET", "/api/state-templates")] == "list_state_templates"
    # No route sits literally at /api/states/modules — a state so named hits the template.
    assert ("GET", "/api/states/modules") not in by_path


def test_list_states_operation_refuses_501_when_unbound() -> None:
    # With no states database bound, the read door refuses loudly rather than serving empty.
    with pytest.raises(NotSupportedError) as excinfo:
        asyncio.run(ops.list_states())
    assert excinfo.value.status == 501
    assert excinfo.value.extra.get("code") == "states-not-configured"


def test_route_answers_501_body_with_the_stable_code_when_unbound() -> None:
    async def _call():
        return await router.list_states(json_request("GET", "/api/states"))

    resp = asyncio.run(_call())
    assert resp.status_code == 501
    body = response_json(resp)
    assert body["code"] == "states-not-configured"


def test_validate_record_operation_refuses_501_when_unbound() -> None:
    with pytest.raises(NotSupportedError) as excinfo:
        asyncio.run(ops.validate_state_record("alerts", {"n": 1}))
    assert excinfo.value.status == 501
    assert excinfo.value.extra.get("code") == "states-not-configured"


def test_check_records_operation_refuses_501_when_unbound() -> None:
    with pytest.raises(NotSupportedError) as excinfo:
        asyncio.run(ops.check_state_records("alerts"))
    assert excinfo.value.status == 501
    assert excinfo.value.extra.get("code") == "states-not-configured"


class _ValidatorStates:
    """A facet stand-in for the record-validator doors: ``validate_record`` answers a misfit (or
    raises on a non-object), ``check_records`` answers a page."""

    def __init__(self) -> None:
        from tai42_contract.states import RecordCheckItem, RecordCheckPage, RecordValidation, ValidationReason

        self._misfit = RecordValidation(fits=False, reasons=[ValidationReason(path="$.n", message="bad")])
        subject = _held().subjects[0]
        self._page = RecordCheckPage(
            checked=2,
            items=[RecordCheckItem(subject=subject, updated_at=1.0, reasons=[ValidationReason(path="$", message="x")])],
            next_cursor="cur",
            held=[_held()],
        )

    async def validate_record(self, state, data):
        from tai42_contract.states.errors import ValueValidationError

        if not isinstance(data, dict):
            raise ValueValidationError("a record document must be a JSON object")
        return self._misfit

    async def check_records(self, state, *, kind=None, limit=None, cursor=None):
        return self._page


def test_validate_record_door_returns_the_misfit_body(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(ops, "states_facet", lambda: _ValidatorStates())
    out = asyncio.run(ops.validate_state_record("alerts", {"n": "bad"}))
    assert out == {"fits": False, "reasons": [{"path": "$.n", "message": "bad"}]}


def test_validate_record_door_maps_a_non_object_to_422(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(ops, "states_facet", lambda: _ValidatorStates())
    with pytest.raises(ValidationRejectedError) as excinfo:
        asyncio.run(ops.validate_state_record("alerts", ["not", "an", "object"]))
    assert excinfo.value.status == 422


def test_check_records_door_dumps_the_page(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(ops, "states_facet", lambda: _ValidatorStates())
    out = asyncio.run(ops.check_state_records("alerts", kind="thread", page_size=2))
    assert out["checked"] == 2
    assert out["next_cursor"] == "cur"
    assert out["items"][0]["reasons"] == [{"path": "$", "message": "x"}]
    assert out["held"] == [_HELD_WIRE]


def test_validate_body_extractor_passes_a_non_object_through(monkeypatch: pytest.MonkeyPatch) -> None:
    # The edge reader does NOT refuse a non-object document: it hands it to the op, which
    # answers 422 (the schema check's verdict) rather than a 400 at the edge.
    extracted = asyncio.run(
        router._extract_validate_body(json_request("POST", "/api/states/alerts/records/validate", body={"n": 1}))
    )
    assert extracted == {"data": {"n": 1}}


# --------------------------------------------------------------------------- #
# The error -> status chokepoint (states_door + _ERROR_MAP) and the flat      #
# operation surface, exercised through a fake facet so no database is needed.  #
# --------------------------------------------------------------------------- #
# The message a consumer-registered attach validator raises with; the door must relay it verbatim.
_VALIDATOR_REFUSAL = (
    "template 'planner' input program 'standing' reads a bare `.data`, but its input is the "
    "attached subtree at the attachment path `[planner]` — read the member off `.` directly"
)


class _FakeStates:
    """A stand-in for ``instance.app.states`` covering only the methods a test drives; each
    installs the outcome (a raise or a value) the door is asserted to map."""

    def __init__(self) -> None:
        self.writes_calls: list[dict[str, Any]] = []

    async def writes(self, state, subject, *, limit, cursor):
        self.writes_calls.append({"limit": limit, "cursor": cursor})
        return WritesPage(
            items=[
                WriteEntry(
                    seq=2.0,
                    at=datetime(2026, 1, 2, tzinfo=UTC),
                    origin=CompletedOrigin(consumer="plugin_consumer", op_id="op-2", door="mcp"),
                    paths=[["a"], ["b", 0]],
                ),
                WriteEntry(
                    seq=1.0,
                    at=datetime(2026, 1, 1, tzinfo=UTC),
                    origin=CompletedOrigin(door="api:tools", actor="u-1"),
                    paths=[["a"]],
                ),
            ],
            next_cursor="17",
        )

    async def list_templates_catalog(self):
        return [
            {
                "name": "tagmod",
                "attached_to_own": 2,
                "attached_to_others": 1,
                "delete_refusal": "held",
                "shipped_default": True,
                "owner": "a",
            },
            {
                "name": "loose",
                "attached_to_own": 0,
                "attached_to_others": 0,
                "delete_refusal": None,
                "shipped_default": False,
                "owner": "a",
            },
        ]

    async def attach(self, state, template, body, *, origin):
        raise TemplateValidationError(_VALIDATOR_REFUSAL)

    async def update_attachment_declarations(self, state, template, declarations, *, options=None):
        raise TemplateValidationError(_VALIDATOR_REFUSAL)

    async def put_template(self, doc, *, replace, jq=None, migration, origin):
        raise TemplateValidationError(_VALIDATOR_REFUSAL)

    async def served_declarations(self):
        raise _UnmappedStatesError("a brand-new store error class the map does not know")

    async def consumers(self, name):
        return [
            holder_kinds.CONVERSATION_CONFIG.holder(
                name="echo",
                locator={"target_kind": "tool"},
                summary=f"conversation config tool/echo binds state {name!r}",
            ),
            ReferenceHolder(kind="relay", tag="relays", name="main", summary=f"relay 'main' binds state {name!r}"),
        ]


class _UnmappedStatesError(StatesError):
    """A StatesError absent from ``_ERROR_MAP`` — the door must re-raise it, never mask a
    new store fault as a silent 500."""


def _install_fake_states(monkeypatch: pytest.MonkeyPatch) -> _FakeStates:
    fake = _FakeStates()
    monkeypatch.setattr(ops, "states_facet", lambda: fake)
    monkeypatch.setattr(template_ops, "states_facet", lambda: fake)
    monkeypatch.setattr(instance.app, "_bus", FakeBus())
    return fake


def test_malformed_record_path_segment_is_422(monkeypatch: pytest.MonkeyPatch) -> None:
    # A bad target_kind (not a ConversationTargetKind) fails the subject parse at the edge,
    # before the facet is reached — a 422 rejected input, never a 500.
    _install_fake_states(monkeypatch)
    with pytest.raises(ValidationRejectedError) as excinfo:
        asyncio.run(ops.read_state_record("alerts", "not-a-target-kind", "acme", "person", "p-1"))
    assert excinfo.value.status == 422


def test_writes_listing_pages_through_the_fake(monkeypatch: pytest.MonkeyPatch) -> None:
    fake = _install_fake_states(monkeypatch)
    out = asyncio.run(ops.list_state_writes("alerts", "agent", "a", "person", "p-1", page_size=2, cursor="c-0"))
    # The keyset page's size and cursor reach the facet unchanged.
    assert fake.writes_calls == [{"limit": 2, "cursor": "c-0"}]
    # The page wraps the serialized items (newest first) and the next keyset cursor.
    assert out["next_cursor"] == "17"
    items = out["items"]
    assert [e["seq"] for e in items] == [2.0, 1.0]
    assert items[0]["origin"]["consumer"] == "plugin_consumer"
    assert items[0]["origin"]["door"] == "mcp"
    assert items[0]["paths"] == [["a"], ["b", 0]]
    assert items[1]["origin"]["door"] == "api:tools"


def test_module_listing_serves_the_catalog_columns(monkeypatch: pytest.MonkeyPatch) -> None:
    _install_fake_states(monkeypatch)
    set_access_control(monkeypatch, enable=False)
    out = asyncio.run(template_ops.list_state_templates())
    # Each document carries the catalog columns the module screen reads.
    by_name = {row["name"]: row for row in out}
    assert (by_name["tagmod"]["attached_to_own"], by_name["tagmod"]["attached_to_others"]) == (2, 1)
    assert by_name["tagmod"]["delete_refusal"] == "held"
    assert by_name["tagmod"]["shipped_default"] is True
    assert (by_name["loose"]["attached_to_own"], by_name["loose"]["attached_to_others"]) == (0, 0)
    assert by_name["loose"]["delete_refusal"] is None
    assert by_name["loose"]["shipped_default"] is False


@pytest.mark.parametrize(
    "door",
    [
        lambda: ops.attach_state_template("alerts", "planner", {"path": ["sub"]}),
        lambda: ops.update_state_attachment("alerts", "planner", {"intents": []}),
        lambda: template_ops.put_state_template("planner", {"kind": "state-template", "schema": {}}, replace=True),
    ],
    ids=["attach", "update_attachment_declarations", "put_template"],
)
def test_attach_validator_refusal_is_422_on_every_door(monkeypatch: pytest.MonkeyPatch, door) -> None:
    # Every door that runs the registered attach validators (attach / update_attachment_declarations /
    # put_template) funnels through ``states_door``; a consumer validator's contract
    # ``TemplateValidationError`` maps to a 422 with the validator's message verbatim, never a 500.
    _install_fake_states(monkeypatch)
    with pytest.raises(ValidationRejectedError) as excinfo:
        asyncio.run(door())
    assert excinfo.value.status == 422
    assert str(excinfo.value) == _VALIDATOR_REFUSAL


_ATTACHMENT_ROW: dict[str, Any] = {
    "state": "alerts",
    "template": "tagmod",
    "path": ["sub"],
    "parameters": {"cap": 5},
    "declarations": {"intents": []},
}


class _AttachmentReads:
    """A facet stand-in whose ``served_attachments`` serves one known attachment, so the single read and
    the collection read draw from the same row."""

    async def served_attachments(self, name: str, *, template: str | None = None) -> list[dict[str, Any]]:
        if template is None:
            return [_ATTACHMENT_ROW]
        return [_ATTACHMENT_ROW] if template == _ATTACHMENT_ROW["template"] else []


def test_get_attachment_serves_the_envelope_and_agrees_with_the_list(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(ops, "states_facet", _AttachmentReads)
    single = asyncio.run(ops.get_state_attachment("alerts", "tagmod"))
    listed = asyncio.run(ops.list_state_attachments("alerts"))
    # The single GET returns the same envelope row the list serves — same shape, same values.
    assert single == _ATTACHMENT_ROW
    assert single == listed[0]


def test_get_attachment_absent_is_404(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(ops, "states_facet", _AttachmentReads)
    with pytest.raises(NotFoundError) as excinfo:
        asyncio.run(ops.get_state_attachment("alerts", "nope"))
    assert excinfo.value.status == 404


class _AttachedOnce:
    """Reports ``tagmod`` attached on ``alerts`` and nothing else."""

    async def served_attachments(self, state, *, template=None):
        return [_ATTACHMENT_ROW] if (state, template) == ("alerts", "tagmod") else []


@pytest.mark.usefixtures("admin_caller")
def test_the_attachment_referees_route_serves_the_detach_preview(monkeypatch: pytest.MonkeyPatch) -> None:
    from tai42_contract.tools import ReferenceHolder

    holder = ReferenceHolder(kind="hook", tag="hooks", name="on-alert", summary="hook 'on-alert'")

    async def _gather(state: str, template: str) -> list[ReferenceHolder]:
        return [holder] if (state, template) == ("alerts", "tagmod") else []

    monkeypatch.setattr(ops, "states_facet", _AttachedOnce)
    monkeypatch.setattr(ops, "detach_holders", _gather)
    path = "/api/states/alerts/attachments/tagmod/referees"
    resp = _run(router.state_template_referees(json_request("GET", path, name="alerts", template="tagmod")))
    assert resp.status_code == 200
    assert response_data(resp) == {"action": "detach", "holders": [holder.model_dump()]}

    absent = "/api/states/alerts/attachments/nope/referees"
    resp = _run(router.state_template_referees(json_request("GET", absent, name="alerts", template="nope")))
    assert resp.status_code == 404


class _RecordingAttachStates:
    """Records the attach options the door threads through."""

    def __init__(self, held: list | None = None) -> None:
        self.attach_options: dict | None = None
        self.update_options: dict | None = None
        self.held = held or []

    async def attach(self, state, template, body, *, origin):
        self.attach_options = dict(body.options)
        return StateAttached(version=3, held=self.held)

    async def update_attachment_declarations(self, state, template, declarations, *, options=None):
        self.update_options = options
        return self.held


def test_attach_operation_threads_options_into_the_attach_body(monkeypatch: pytest.MonkeyPatch) -> None:
    facet = _RecordingAttachStates()
    monkeypatch.setattr(ops, "states_facet", lambda: facet)
    asyncio.run(ops.attach_state_template("alerts", "m", {"path": ["sub"], "options": {"on_orphan": "close"}}))
    assert facet.attach_options == {"on_orphan": "close"}


def test_update_attachment_operation_threads_options(monkeypatch: pytest.MonkeyPatch) -> None:
    facet = _RecordingAttachStates()
    monkeypatch.setattr(ops, "states_facet", lambda: facet)
    asyncio.run(ops.update_state_attachment("alerts", "m", {"n": 2}, {"on_orphan": "refuse"}))
    assert facet.update_options == {"on_orphan": "refuse"}


def _held() -> Any:
    from tai42_contract.states import HeldPendingSave, StateSubject

    return HeldPendingSave(
        save_id="18",
        held_by="17",
        subjects=[StateSubject(target_kind="agent", target_name="a", kind="thread", key="t1")],
    )


_HELD_WIRE = {
    "save_id": "18",
    "held_by": "17",
    "subjects": [{"target_kind": "agent", "target_name": "a", "kind": "thread", "key": "t1"}],
}


def test_the_attach_and_declarations_doors_answer_the_held_saves(monkeypatch: pytest.MonkeyPatch) -> None:
    facet = _RecordingAttachStates(held=[_held()])
    monkeypatch.setattr(ops, "states_facet", lambda: facet)
    attached = asyncio.run(ops.attach_state_template("alerts", "m", {"path": ["sub"]}))
    updated = asyncio.run(ops.update_state_attachment("alerts", "m", {"n": 2}))
    assert attached["held"] == [_HELD_WIRE]
    assert updated["held"] == [_HELD_WIRE]


def test_the_prune_door_answers_the_counts_and_the_held_saves(monkeypatch: pytest.MonkeyPatch) -> None:
    from tai42_contract.states import PruneResult

    class _Prune:
        async def prune_expired(self) -> PruneResult:
            return PruneResult(pruned={"alerts": 2}, held=[_held()])

    monkeypatch.setattr(ops, "states_facet", lambda: _Prune())
    assert asyncio.run(ops.prune_state_retention()) == {"pruned": {"alerts": 2}, "held": [_HELD_WIRE]}


def test_the_declare_door_answers_the_declaration_and_the_held_saves(monkeypatch: pytest.MonkeyPatch) -> None:
    from tai42_contract.states import StateDeclarationSaved

    class _Declare:
        async def put_declaration(self, decl: StateDeclaration, *, migration, origin) -> StateDeclarationSaved:
            return StateDeclarationSaved(declaration=decl, version=7, held=[_held()])

    monkeypatch.setattr(ops, "states_facet", lambda: _Declare())
    body = {"schema": {"type": "object", "properties": {"n": {"type": "integer"}}}, "subject_kinds": ["thread"]}
    answered = asyncio.run(ops.put_state("alerts", {**body, "default_subject_kind": "thread"}))
    assert answered["name"] == "alerts"
    assert answered["version"] == 7
    assert answered["migrated"] is None
    assert answered["held"] == [_HELD_WIRE]


def test_extract_attach_declarations_carries_options_only_when_present() -> None:
    with_opts = asyncio.run(
        router._extract_attach_declarations(
            json_request(
                "PATCH", "/api/states/alerts/attachments/m", body={"declarations": {"n": 1}, "options": {"x": 2}}
            )
        )
    )
    assert with_opts == {"declarations": {"n": 1}, "options": {"x": 2}}
    without = asyncio.run(
        router._extract_attach_declarations(
            json_request("PATCH", "/api/states/alerts/attachments/m", body={"declarations": {"n": 1}})
        )
    )
    assert without == {"declarations": {"n": 1}}


@pytest.mark.parametrize(("field", "value"), [("path", ["other"]), ("parameters", {"cap": 5})])
def test_the_attachment_update_door_refuses_a_field_it_does_not_change(
    monkeypatch: pytest.MonkeyPatch, field: str, value: Any
) -> None:
    facet = _RecordingAttachStates()
    monkeypatch.setattr(ops, "states_facet", lambda: facet)
    set_access_control(monkeypatch, enable=False)
    request = json_request(
        "PATCH",
        "/api/states/alerts/attachments/m",
        body={"declarations": {"n": 1}, "options": {}, field: value},
        name="alerts",
        template="m",
    )
    answer = _run(router.update_state_attachment(request))
    assert answer.status_code == 400
    assert response_json(answer) == {
        "error": f"body has unknown field(s) ['{field}']; it takes 'declarations', 'options'"
    }
    assert facet.update_options is None


@pytest.mark.parametrize(
    "raw",
    ["NaN", "Infinity", "-Infinity", "1e999", '[1, {"n": NaN}]', "oops", "[" * 200_000],
    ids=["nan", "infinity", "minus-infinity", "past-a-float", "nested", "no-json", "too-deep"],
)
def test_a_template_jq_param_that_is_no_json_value_is_a_400_naming_it(raw: str) -> None:
    with pytest.raises(BadRequestError, match="template_jq param 'limit' must be a JSON value"):
        _run(router._extract_template_jq_params(json_body_stand_in(query_params={"limit": raw})))


def test_a_template_jq_param_is_read_as_the_json_value_it_is() -> None:
    query = {"limit": "1.5", "names": '["NaN", null]'}
    context = _run(router._extract_template_jq_params(json_body_stand_in(query_params=query)))
    assert context == {"params": {"limit": 1.5, "names": ["NaN", None]}}


def test_extract_template_install_reads_the_document_and_its_jq_file() -> None:
    path = "/api/state-templates/summary"
    with_jq = asyncio.run(
        router._extract_template_install(
            json_request("PUT", path, body={"document": {"schema": {}}, "jq": "def a: 1;"})
        )
    )
    assert with_jq == {"document": {"schema": {}}, "jq": "def a: 1;", "replace": False, "migration": None}
    without = asyncio.run(
        router._extract_template_install(json_request("PUT", path, body={"document": {"schema": {}}}))
    )
    assert without == {"document": {"schema": {}}, "jq": None, "replace": False, "migration": None}


@pytest.mark.parametrize(
    ("body", "message"),
    [
        pytest.param({"jq": "def a: 1;"}, "JSON object 'document'", id="no-document"),
        pytest.param({"schema": {}}, r"unknown field\(s\) \['schema'\]; it takes 'document'", id="a-bare-document"),
        pytest.param({"document": {"schema": {}}, "jq": 5}, "'jq' must be a string or null", id="jq-not-text"),
        pytest.param(
            {"document": {"schema": {}}, "migrations": {"program": "."}},
            r"unknown field\(s\) \['migrations'\]",
            id="misspelt-migration",
        ),
    ],
)
def test_extract_template_install_refuses_a_malformed_body(body: dict[str, Any], message: str) -> None:
    with pytest.raises(BadRequestError, match=message):
        asyncio.run(router._extract_template_install(json_request("PUT", "/api/state-templates/summary", body=body)))


def test_unmapped_store_error_reraises_not_500(monkeypatch: pytest.MonkeyPatch) -> None:
    _install_fake_states(monkeypatch)
    # An unmapped StatesError propagates as itself — the door refuses to mask a new store
    # fault behind a silent generic error.
    with pytest.raises(_UnmappedStatesError):
        asyncio.run(ops.list_states())


def test_the_consumers_door_answers_the_holders_as_the_gather_makes_them(monkeypatch: pytest.MonkeyPatch) -> None:
    _install_fake_states(monkeypatch)
    set_access_control(monkeypatch, enable=False)
    rows = asyncio.run(ops.state_consumers("alerts"))
    assert rows == [
        {
            "kind": "conversation config",
            "tag": "conversations",
            "name": "echo",
            "locator": {"target_kind": "tool"},
            "summary": "conversation config tool/echo binds state 'alerts'",
            "owned_kind": None,
        },
        {
            "kind": "relay",
            "tag": "relays",
            "name": "main",
            "locator": {},
            "summary": "relay 'main' binds state 'alerts'",
            "owned_kind": None,
        },
    ]


# --------------------------------------------------------------------------- #
# put_state_template with a template_jq section — the operation door drives the   #
# service's render + sibling-prelude compile. A stub service would skip that path, #
# so these run the REAL service over an in-memory store with a resource manager    #
# that serves stored program bodies by id.                                         #
# --------------------------------------------------------------------------- #
_TEMPLATE_JQ_STORED = {"stored-any-due": "(.ledger // []) | length > 0"}


_STORED_BINARY_ID = "stored-image.png"


class _ProgramResourceManager(FakeTemplateRenderer):
    """Renders a program body from ``_TEMPLATE_JQ_STORED``, with a loud not-text refusal for
    the stored binary object; it holds no jq library."""

    has_provider = False

    def __init__(self) -> None:
        super().__init__(_TEMPLATE_JQ_STORED)

    async def render_templated_text(self, text, locales=()):
        if text.id == _STORED_BINARY_ID:
            from tai42_contract.template import TemplateNotTextError

            raise TemplateNotTextError(
                f"references stored id {text.id!r}, which could not be fetched: "
                f"Template {text.id!r} is not a text template"
            )
        return await super().render_templated_text(text, locales)


def _real_states_door(monkeypatch: pytest.MonkeyPatch):
    """Wire ``states_facet`` to a real :class:`StatesService` over the in-memory store, with
    a resource manager bound for the render at the save door, and return the service."""
    from tai42_skeleton.states import service as service_mod
    from tai42_skeleton.states.service import StatesService

    from ..states.fake_service_store import FakeStatesStore

    class _App:
        storage = type("_S", (), {"resource_manager": _ProgramResourceManager()})()

    monkeypatch.setattr(service_mod, "states_store_configured", lambda: True)
    stored = InMemoryBytesStorage(dict.fromkeys((*_TEMPLATE_JQ_STORED, _STORED_BINARY_ID), b"."))
    install_held_stored_files(monkeypatch, stored)
    svc = StatesService(store=FakeStatesStore())  # type: ignore[arg-type]
    facet = StatesFacet(SimpleNamespace(_states_service=svc))  # type: ignore[arg-type]
    monkeypatch.setattr(template_ops, "states_facet", lambda: facet)
    monkeypatch.setattr(instance.app._serving_core, "_states_service", svc)
    monkeypatch.setattr(instance.app, "_bus", FakeBus())
    return _App()


_LEDGER_SCHEMA = {"type": "object", "properties": {"ledger": {"type": "array", "items": {"type": "object"}}}}


def test_put_state_template_with_template_jq_section_succeeds(monkeypatch: pytest.MonkeyPatch) -> None:
    app = _real_states_door(monkeypatch)
    with tai42_app.bound(app):
        inline = asyncio.run(
            template_ops.put_state_template(
                "summary",
                {
                    "schema": _LEDGER_SCHEMA,
                    "template_jq": {"any_due": {"purpose": "input", "jq": {"content": "(.ledger // []) | length > 0"}}},
                },
            )
        )
        assert inline["name"] == "summary"
        assert inline["template_jq"]["any_due"]["jq"] == {"content": "(.ledger // []) | length > 0"}
        byid = asyncio.run(
            template_ops.put_state_template(
                "summary-byid",
                {
                    "schema": _LEDGER_SCHEMA,
                    "template_jq": {"any_due": {"purpose": "input", "jq": {"id": "stored-any-due"}}},
                },
            )
        )
        assert byid["template_jq"]["any_due"]["jq"] == {"id": "stored-any-due"}


def test_put_state_template_whose_program_reads_the_binding_envelope_is_422(monkeypatch: pytest.MonkeyPatch) -> None:
    app = _real_states_door(monkeypatch)
    with tai42_app.bound(app), pytest.raises(ValidationRejectedError) as excinfo:
        asyncio.run(
            template_ops.put_state_template(
                "summary-envelope",
                {
                    "schema": _LEDGER_SCHEMA,
                    "template_jq": {"peek": {"purpose": "input", "jq": {"content": "$__in.d.ledger"}}},
                },
            )
        )
    assert excinfo.value.status == 422
    assert "template_jq 'peek' is refused: " in str(excinfo.value)
    assert "$__in is reserved" in str(excinfo.value)


def test_put_state_template_by_id_body_that_cannot_be_fetched_fails_loudly(monkeypatch: pytest.MonkeyPatch) -> None:
    app = _real_states_door(monkeypatch)
    with tai42_app.bound(app), pytest.raises(ValidationRejectedError) as excinfo:
        asyncio.run(
            template_ops.put_state_template(
                "summary-missing",
                {
                    "schema": _LEDGER_SCHEMA,
                    "template_jq": {"any_due": {"purpose": "input", "jq": {"id": "absent-id"}}},
                },
            )
        )
    assert excinfo.value.status == 422
    assert excinfo.value.message == "stored id 'absent-id' at template_jq.any_due.jq is not a stored template"


def test_put_state_template_by_id_body_that_is_not_text_fails_loudly(monkeypatch: pytest.MonkeyPatch) -> None:
    app = _real_states_door(monkeypatch)
    with tai42_app.bound(app), pytest.raises(ValidationRejectedError) as excinfo:
        asyncio.run(
            template_ops.put_state_template(
                "summary-binary",
                {
                    "schema": _LEDGER_SCHEMA,
                    "template_jq": {"any_due": {"purpose": "input", "jq": {"id": _STORED_BINARY_ID}}},
                },
            )
        )
    assert excinfo.value.status == 422
    assert "could not be fetched" in str(excinfo.value)
    assert "is not a text template" in str(excinfo.value)


def test_a_stored_schema_that_is_no_json_is_a_422_naming_the_template_and_the_file(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    app = _real_states_door(monkeypatch)
    request = json_request(
        "PUT",
        "/api/state-templates/summary",
        body={"document": {"schema": {"id": "stored-any-due"}}},
        name="summary",
    )
    with tai42_app.bound(app):
        answer = _run(router.put_state_template(request))
    assert answer.status_code == 422
    assert response_json(answer)["error"].startswith(
        "template 'summary' schema: its stored id 'stored-any-due' did not render to valid JSON"
    )


def test_a_name_a_record_holds_that_is_gone_is_a_404_saying_so(monkeypatch: pytest.MonkeyPatch) -> None:
    class _Gone:
        async def stats(self, state: str) -> dict[str, Any]:
            raise HeldNameGoneError("state template m does not exist (deleted)")

    monkeypatch.setattr(ops, "states_facet", _Gone)
    answer = _run(router.state_stats(json_request("GET", "/api/states/alerts/stats", name="alerts")))
    assert answer.status_code == 404
    assert response_json(answer) == {"error": "state template m does not exist (deleted)"}


def test_put_state_template_keeps_an_explicit_null_parameter_default(monkeypatch: pytest.MonkeyPatch) -> None:
    # The upload door saves a parameter whose default is an explicit ``null`` and serves it back
    # with ``"default": null``, distinct from a parameter that has no default (no ``default`` key).
    app = _real_states_door(monkeypatch)
    parameters = {
        "p": {"schema": {"type": ["object", "null"]}, "default": None},
        "cap": {"schema": {"type": "object"}},
    }
    schema = {"type": "object", "properties": {"count": {"$parameter": "cap"}}}
    with tai42_app.bound(app):
        saved = asyncio.run(template_ops.put_state_template("nullable", {"parameters": parameters, "schema": schema}))
        assert saved["parameters"] == parameters
        assert asyncio.run(template_ops.get_state_template("nullable"))["document"]["parameters"] == parameters


class _CursorRefusingStates:
    """A facet whose paged reads decode the cursor with the states' own decoder, as the service does."""

    async def list_subjects(self, state, *, kind=None, limit=None, cursor: str):
        from tai42_skeleton.states.store.cursors import _split_cursor

        _split_cursor(cursor)
        raise AssertionError("a malformed cursor never reaches the store")


def test_a_malformed_states_cursor_is_refused_as_every_paged_door_does(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(ops, "states_facet", lambda: _CursorRefusingStates())
    with pytest.raises(BadRequestError) as refused:
        asyncio.run(ops.list_state_subjects("alerts", cursor="not-a-cursor"))
    assert refused.value.status == 400
    assert str(refused.value) == "'cursor' is malformed; use only a next_cursor a prior page returned"


class _PageLimitStates:
    """A facet whose four paged reads record the ``limit`` each door hands them."""

    def __init__(self) -> None:
        self.limits: list[Any] = []

    async def list_subjects(self, state, *, kind=None, limit, cursor=None):
        self.limits.append(limit)
        return {"items": [], "next_cursor": None}

    async def search(self, state, filters, *, limit, cursor=None):
        self.limits.append(limit)
        return {"items": [], "next_cursor": None}

    async def check_records(self, state, *, kind=None, limit, cursor=None):
        self.limits.append(limit)
        return RecordCheckPage(checked=0, items=[], next_cursor=None, held=[])

    async def writes(self, state, subject, *, limit, cursor=None):
        self.limits.append(limit)
        return WritesPage(items=[], next_cursor=None)


_PAGED_STATES_READS = {
    "list_state_subjects": lambda **page: ops.list_state_subjects("alerts", **page),
    "search_state_records": lambda **page: ops.search_state_records("alerts", {}, **page),
    "check_state_records": lambda **page: ops.check_state_records("alerts", **page),
    "list_state_writes": lambda **page: ops.list_state_writes("alerts", "agent", "a", "person", "p-1", **page),
}


@pytest.mark.parametrize("read", _PAGED_STATES_READS.values(), ids=_PAGED_STATES_READS.keys())
@pytest.mark.parametrize(("page", "limit"), [({}, 200), ({"page_size": 7}, 7), ({"page_size": 1000}, 500)])
def test_a_paged_states_door_hands_the_facet_its_page_size_capped_never_refused(
    monkeypatch: pytest.MonkeyPatch, read, page: dict[str, int], limit: int
) -> None:
    facet = _PageLimitStates()
    monkeypatch.setattr(ops, "states_facet", lambda: facet)
    asyncio.run(read(**page))
    assert facet.limits == [limit]


@pytest.mark.parametrize("read", _PAGED_STATES_READS.values(), ids=_PAGED_STATES_READS.keys())
def test_a_page_size_below_one_is_refused_at_a_paged_states_door_as_every_paged_door_does(
    monkeypatch: pytest.MonkeyPatch, read
) -> None:
    facet = _PageLimitStates()
    monkeypatch.setattr(ops, "states_facet", lambda: facet)
    with pytest.raises(BadRequestError) as refused:
        asyncio.run(read(page_size=0))
    assert refused.value.status == 400
    assert str(refused.value) == "page_size must be >= 1, got page_size=0"
    assert facet.limits == []


def test_the_states_search_door_reads_its_page_size_from_the_body() -> None:
    context = _run(router._extract_search(json_body_stand_in({"filters": {"n": 1}, "page_size": 7, "cursor": "c-1"})))
    assert context == {"filters": {"n": 1}, "page_size": 7, "cursor": "c-1"}


def test_a_states_search_body_without_a_page_size_leaves_the_operation_its_default() -> None:
    context = _run(router._extract_search(json_body_stand_in({"filters": {"n": 1}})))
    assert context == {"filters": {"n": 1}, "cursor": None}


@pytest.mark.parametrize("page_size", ["7", True, 7.5])
def test_a_page_size_that_is_not_an_integer_is_refused_at_the_states_search_door(page_size: object) -> None:
    with pytest.raises(BadRequestError, match=r"^'page_size' must be an integer$"):
        _run(router._extract_search(json_body_stand_in({"filters": {}, "page_size": page_size})))
