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
import json
from collections.abc import Awaitable
from datetime import UTC, datetime
from types import SimpleNamespace
from typing import Any

import pytest
from starlette.requests import Request
from tai42_contract.app import tai42_app
from tai42_contract.states import StateAttached
from tai42_contract.states.errors import (
    StatesError,
    TemplateValidationError,
)
from tai42_contract.states.models import (
    CompletedOrigin,
    ConsumerLink,
    ConsumerRow,
    StateDeclaration,
    WriteEntry,
    WritesPage,
)

from tai42_skeleton.app import instance
from tai42_skeleton.app.facets.states import StatesFacet
from tai42_skeleton.app.route_registry import load_api_routes
from tai42_skeleton.operations import BadRequestError, NotFoundError, NotSupportedError, ValidationRejectedError
from tai42_skeleton.operations import state_templates as template_ops
from tai42_skeleton.operations import states as ops
from tai42_skeleton.routers import states as router

from .._fakes.bus import FakeBus
from .._fakes.recording_storage import RecordingStorage

tai42_app.bind(instance.build_app())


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
    ("GET", "/api/states/{name}/migrations"),
    ("GET", "/api/states/{name}/attachments"),
    ("GET", "/api/states/{name}/attachments/{template}"),
    ("PUT", "/api/states/{name}/attachments/{template}"),
    ("PATCH", "/api/states/{name}/attachments/{template}"),
    ("DELETE", "/api/states/{name}/attachments/{template}"),
    ("GET", "/api/states/{name}/attachments/{template}/referees"),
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


def _request(method: str, path: str, **path_params: str) -> Request:
    scope = {
        "type": "http",
        "method": method,
        "path": path,
        "headers": [(b"content-type", b"application/json")],
        "query_string": b"",
        "path_params": path_params,
    }

    async def receive() -> dict[str, Any]:
        return {"type": "http.request", "body": b"", "more_body": False}

    return Request(scope, receive)


def test_list_states_operation_refuses_501_when_unbound() -> None:
    # With no states database bound, the read door refuses loudly rather than serving empty.
    with pytest.raises(NotSupportedError) as excinfo:
        asyncio.run(ops.list_states())
    assert excinfo.value.status == 501
    assert excinfo.value.extra.get("code") == "states-not-configured"


def test_route_answers_501_body_with_the_stable_code_when_unbound() -> None:
    async def _call():
        return await router.list_states(_request("GET", "/api/states"))

    resp = asyncio.run(_call())
    assert resp.status_code == 501
    body = json.loads(bytes(resp.body))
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
    out = asyncio.run(ops.check_state_records("alerts", kind="thread", limit=2))
    assert out["checked"] == 2
    assert out["next_cursor"] == "cur"
    assert out["items"][0]["reasons"] == [{"path": "$", "message": "x"}]
    assert out["held"] == [_HELD_WIRE]


def test_validate_body_extractor_passes_a_non_object_through(monkeypatch: pytest.MonkeyPatch) -> None:
    # The edge reader does NOT refuse a non-object document: it hands it to the op, which
    # answers 422 (the schema check's verdict) rather than a 400 at the edge.
    extracted = asyncio.run(
        router._extract_validate_body(_request_with_body("POST", "/api/states/alerts/records/validate", {"n": 1}))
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
                    origin=CompletedOrigin(consumer="plugin_consumer", op_id="op-2", door="tool"),
                    paths=[["a"], ["b", 0]],
                ),
                WriteEntry(
                    seq=1.0,
                    at=datetime(2026, 1, 1, tzinfo=UTC),
                    origin=CompletedOrigin(door="api", actor="u-1"),
                    paths=[["a"]],
                ),
            ],
            next_cursor="17",
        )

    async def list_templates_catalog(self):
        return [
            {"kind": "state-template", "name": "tagmod", "schema": {}, "attached_to": 2, "shipped_default": True},
            {"kind": "state-template", "name": "loose", "schema": {}, "attached_to": 0, "shipped_default": False},
        ]

    async def attach(self, state, template, body, *, origin):
        raise TemplateValidationError(_VALIDATOR_REFUSAL)

    async def update_attachment_declarations(self, state, template, declarations, *, options=None):
        raise TemplateValidationError(_VALIDATOR_REFUSAL)

    async def put_template(self, doc, *, replace, jq=None, migration, origin):
        raise TemplateValidationError(_VALIDATOR_REFUSAL)

    async def list_declarations(self):
        raise _UnmappedStatesError("a brand-new store error class the map does not know")

    async def consumers(self, name):
        return [
            ConsumerRow(kind="hook", name="on-alert", detail="supplies kind person", link=ConsumerLink(token="hooks")),
            ConsumerRow(kind="schedule", unavailable="no scheduling backend"),
            ConsumerRow(kind="agent", name="assistant", detail="uses state_read", link=ConsumerLink(token="agents")),
            ConsumerRow(kind="preset", name="greeter", detail="binds state_merge", link=ConsumerLink(token="presets")),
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
    out = asyncio.run(ops.list_state_writes("alerts", "agent", "a", "person", "p-1", limit=2, cursor="c-0"))
    # The keyset page's limit/cursor reach the facet unchanged.
    assert fake.writes_calls == [{"limit": 2, "cursor": "c-0"}]
    # The page wraps the serialized items (newest first) and the next keyset cursor.
    assert out["next_cursor"] == "17"
    items = out["items"]
    assert [e["seq"] for e in items] == [2.0, 1.0]
    assert items[0]["origin"]["consumer"] == "plugin_consumer"
    assert items[0]["origin"]["door"] == "tool"
    assert items[0]["paths"] == [["a"], ["b", 0]]
    assert items[1]["origin"]["door"] == "api"


class _ServingStates:
    """A facet that serves a real declaration carrying ``updated_at`` (a datetime), for the
    route-level encoder regression: the list and single reads must reach the client through
    the JSON response encoder, so a raw datetime would 500 unless the op dumps ``mode=json``."""

    async def list_declarations(self):
        return [
            StateDeclaration(
                name="alerts",
                schema={"type": "object"},
                subject_kinds=["thread"],
                default_subject_kind="thread",
                updated_at=datetime(2026, 9, 6, 12, 0, tzinfo=UTC),
            )
        ]

    async def served_declaration(self, name):
        return {
            "name": name,
            "description": "",
            "schema": {"type": "object"},
            "effective_schema": {"type": "object"},
            "subject_kinds": ["thread"],
            "default_subject_kind": "thread",
            "attachments": [],
            "regimes": [],
            "updated_at": "2026-09-06T12:00:00Z",
        }


def test_declaration_reads_serve_updated_at_as_an_iso_string_through_the_encoder(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(ops, "states_facet", lambda: _ServingStates())
    # The list route encodes its body through the real JSON encoder — a raw datetime would
    # raise here; ``mode="json"`` renders ``updated_at`` an ISO string the response carries.
    list_resp = _run(router.list_states(_request("GET", "/api/states")))
    assert list_resp.status_code == 200
    listed = json.loads(bytes(list_resp.body))["data"]
    assert listed[0]["updated_at"] == "2026-09-06T12:00:00Z"
    # The single read serves the same ISO timestamp.
    get_resp = _run(router.get_state(_request("GET", "/api/states/alerts", name="alerts")))
    assert get_resp.status_code == 200
    got = json.loads(bytes(get_resp.body))["data"]
    # The single read serves the same ISO ``…Z`` format as the list, never a second shape.
    assert got["updated_at"] == "2026-09-06T12:00:00Z"


def test_module_listing_serves_the_catalog_columns(monkeypatch: pytest.MonkeyPatch) -> None:
    _install_fake_states(monkeypatch)
    out = asyncio.run(template_ops.list_state_templates())
    # Each document carries the catalog columns the module screen reads.
    by_name = {row["name"]: row for row in out}
    assert by_name["tagmod"]["attached_to"] == 2
    assert by_name["tagmod"]["shipped_default"] is True
    assert by_name["loose"]["attached_to"] == 0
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
    """A facet stand-in whose ``list_attachments`` serves one known attachment, so the single read and
    the collection read draw from the same row."""

    async def list_attachments(self, name: str, *, template: str | None = None) -> list[dict[str, Any]]:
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

    async def list_attachments(self, state=None, *, template=None):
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
    resp = _run(router.state_template_referees(_request("GET", path, name="alerts", template="tagmod")))
    assert resp.status_code == 200
    assert json.loads(bytes(resp.body))["data"] == {"action": "detach", "holders": [holder.model_dump()]}

    absent = "/api/states/alerts/attachments/nope/referees"
    resp = _run(router.state_template_referees(_request("GET", absent, name="alerts", template="nope")))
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


def _request_with_body(method: str, path: str, body: dict[str, Any], **path_params: str) -> Request:
    raw = json.dumps(body).encode()
    scope = {
        "type": "http",
        "method": method,
        "path": path,
        "headers": [(b"content-type", b"application/json")],
        "query_string": b"",
        "path_params": path_params,
    }

    async def receive() -> dict[str, Any]:
        return {"type": "http.request", "body": raw, "more_body": False}

    return Request(scope, receive)


def test_extract_attach_declarations_carries_options_only_when_present() -> None:
    with_opts = asyncio.run(
        router._extract_attach_declarations(
            _request_with_body(
                "PATCH", "/api/states/alerts/attachments/m", {"declarations": {"n": 1}, "options": {"x": 2}}
            )
        )
    )
    assert with_opts == {"declarations": {"n": 1}, "options": {"x": 2}}
    without = asyncio.run(
        router._extract_attach_declarations(
            _request_with_body("PATCH", "/api/states/alerts/attachments/m", {"declarations": {"n": 1}})
        )
    )
    assert without == {"declarations": {"n": 1}}


def test_extract_template_install_reads_the_document_and_its_jq_file() -> None:
    path = "/api/state-templates/summary"
    with_jq = asyncio.run(
        router._extract_template_install(
            _request_with_body("PUT", path, {"document": {"schema": {}}, "jq": "def a: 1;"})
        )
    )
    assert with_jq == {"document": {"schema": {}}, "jq": "def a: 1;", "replace": False, "migration": None}
    without = asyncio.run(
        router._extract_template_install(_request_with_body("PUT", path, {"document": {"schema": {}}}))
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
        asyncio.run(router._extract_template_install(_request_with_body("PUT", "/api/state-templates/summary", body)))


def test_unmapped_store_error_reraises_not_500(monkeypatch: pytest.MonkeyPatch) -> None:
    _install_fake_states(monkeypatch)
    # An unmapped StatesError propagates as itself — the door refuses to mask a new store
    # fault behind a silent generic error.
    with pytest.raises(_UnmappedStatesError):
        asyncio.run(ops.list_states())


def test_consumers_union_serializes_every_family_including_unavailable(monkeypatch: pytest.MonkeyPatch) -> None:
    _install_fake_states(monkeypatch)
    rows = asyncio.run(ops.state_consumers("alerts"))
    kinds = [r["kind"] for r in rows]
    assert kinds == ["hook", "schedule", "agent", "preset"]
    # The muted, cannot-list row survives serialization (surfaced, never swallowed).
    schedule_row = next(r for r in rows if r["kind"] == "schedule")
    assert schedule_row["unavailable"] == "no scheduling backend"
    assert schedule_row["name"] is None
    hook_row = next(r for r in rows if r["kind"] == "hook")
    assert hook_row["link"]["token"] == "hooks"
    preset_row = next(r for r in rows if r["kind"] == "preset")
    assert preset_row["detail"] == "binds state_merge"
    assert preset_row["link"]["token"] == "presets"


# --------------------------------------------------------------------------- #
# put_state_template with a template_jq section — the operation door drives the   #
# service's render + sibling-prelude compile. A stub service would skip that path, #
# so these run the REAL service over an in-memory store with a resource manager    #
# that serves stored program bodies by id.                                         #
# --------------------------------------------------------------------------- #
_TEMPLATE_JQ_STORED = {"stored-any-due": "(.ledger // []) | length > 0"}


_STORED_BINARY_ID = "stored-image.png"


class _ProgramResourceManager:
    """Renders a program body: inline ``content`` verbatim, a stored ``id`` from the
    map, a loud not-text refusal for the stored binary object, and a loud not-found for
    an unmapped id (the real manager's behavior). It has no storage provider, so no jq library is stored."""

    has_provider = False

    async def render_templated_text(self, text, locale=None):
        if text.id is not None:
            from tai42_contract.template import TemplateNotFoundError, TemplateNotTextError

            if text.id == _STORED_BINARY_ID:
                raise TemplateNotTextError(
                    f"references stored id {text.id!r}, which could not be fetched: "
                    f"Template {text.id!r} is not a text template"
                )
            if text.id not in _TEMPLATE_JQ_STORED:
                raise TemplateNotFoundError(
                    f"references stored id {text.id!r}, which could not be fetched: Template {text.id!r} not found."
                )
            return _TEMPLATE_JQ_STORED[text.id]
        return text.content


def _real_states_door(monkeypatch: pytest.MonkeyPatch):
    """Wire ``states_facet`` to a real :class:`StatesService` over the in-memory store, with
    a resource manager bound for the render at the save door, and return the service."""
    from tai42_skeleton.states import service as service_mod
    from tai42_skeleton.states.service import StatesService

    from ..states.fake_service_store import FakeStatesStore

    class _App:
        storage = type("_S", (), {"resource_manager": _ProgramResourceManager()})()

    monkeypatch.setattr(service_mod, "states_store_configured", lambda: True)
    stored = RecordingStorage(dict.fromkeys((*_TEMPLATE_JQ_STORED, _STORED_BINARY_ID), (b".", None)))
    monkeypatch.setattr(instance.app._storage_registry, "_provider", stored)
    svc = StatesService(store=FakeStatesStore())  # type: ignore[arg-type]
    facet = StatesFacet(SimpleNamespace(_states_service=svc))  # type: ignore[arg-type]
    monkeypatch.setattr(template_ops, "states_facet", lambda: facet)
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
